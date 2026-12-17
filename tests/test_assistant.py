"""Unit tests for Phase 4 Commuter Assistant tool scoping, low-effort Anthropic override, and fallback."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.agent import analyst_agent
from app.commuter_assistant import (
    ASSISTANT_SESSIONS,
    ASSISTANT_TOOLS,
    ASSISTANT_TOOL_SPECS,
    handle_assistant_message,
    raise_case,
)
from app.config import settings
from app.database import get_connection
from app.main import app
from app.transit.ingest import load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestCommuterAssistant(unittest.TestCase):
    """Verify Commuter Assistant never exposes SQL tools and handles LLM/fallback flows."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_assistant.db")
        load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def setUp(self):
        ASSISTANT_SESSIONS.clear()

    def test_assistant_tools_exclude_sql_tools(self):
        fn_names = [fn.__name__ for fn in ASSISTANT_TOOLS]
        spec_names = [spec["name"] for spec in ASSISTANT_TOOL_SPECS]
        self.assertEqual(set(fn_names), {"get_card_status", "lookup_decline_code", "raise_case"})
        self.assertEqual(set(spec_names), {"get_card_status", "lookup_decline_code", "raise_case"})
        self.assertNotIn("run_sql", fn_names)
        self.assertNotIn("run_transit_sql", fn_names)
        self.assertNotIn("run_sql", spec_names)
        self.assertNotIn("run_transit_sql", spec_names)

    def test_anthropic_assistant_uses_effort_low_and_scoped_tools(self):
        captured = {}
        mock_sdk = MagicMock()

        def fake_create(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="text", text="Please create the transit service at the counter once.")],
            )

        mock_sdk.beta.messages.create.side_effect = fake_create

        orig_provider = analyst_agent.provider
        orig_key = analyst_agent.anthropic_client.api_key
        try:
            analyst_agent.provider = "anthropic"
            analyst_agent.anthropic_client.api_key = "test-anthropic-key"
            with patch("app.commuter_assistant.AnthropicAnalystClient._build_client", return_value=mock_sdk):
                res = handle_assistant_message("sess_anth", "Card C055 is failing at gate")
        finally:
            analyst_agent.provider = orig_provider
            analyst_agent.anthropic_client.api_key = orig_key

        self.assertTrue(res["success"])
        self.assertEqual(res["provider_used"], "anthropic")
        self.assertEqual(captured["output_config"], {"effort": "low"})
        passed_tool_names = [t["name"] for t in captured["tools"]]
        self.assertEqual(set(passed_tool_names), {"get_card_status", "lookup_decline_code", "raise_case"})
        self.assertNotIn("run_sql", passed_tool_names)
        self.assertNotIn("run_transit_sql", passed_tool_names)

    def test_template_fallback_and_raise_case_persistence(self):
        with get_connection(read_only=True) as conn:
            svc_ref = conn.execute(
                """
                SELECT card_ref FROM gate_transactions
                WHERE decline_code = 'SVC_NOT_CREATED' AND card_ref IS NOT NULL
                ORDER BY ts DESC LIMIT 1;
                """
            ).fetchone()[0]
        suffix = svc_ref[-4:]

        orig_provider = analyst_agent.provider
        try:
            analyst_agent.provider = "fallback"
            r1 = self.client.post(
                "/api/assistant/message",
                json={"session_id": "sess_fb", "text": "New card not accepted"},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertIn("last 4", r1.json()["reply"].lower())

            r2 = self.client.post(
                "/api/assistant/message",
                json={"session_id": "sess_fb", "text": f"My card ends in {suffix}"},
            )
            self.assertEqual(r2.status_code, 200)
            self.assertIn("card needs transit service", r2.json()["reply"].lower())
        finally:
            analyst_agent.provider = orig_provider

        case = raise_case(suffix, "Fix did not work at Sagar Central", "SVC_NOT_CREATED")
        self.assertEqual(case["channel"], "Assistant")
        self.assertEqual(case["owner"], "Issuer bank")
        with get_connection(read_only=True) as conn:
            row = conn.execute(
                "SELECT channel, owner FROM complaints WHERE complaint_id = ?;",
                (case["case_id"],),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["channel"], "Assistant")
            self.assertEqual(row["owner"], "Issuer bank")
