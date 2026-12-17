"""Unit tests for Phase 5 own-cards-only Issuer Bank Scorecard and declines feed."""

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.transit.ingest import load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestIssuerScorecard(unittest.TestCase):
    """Verify own-cards-only scorecard isolation, Godavari first-tap SVC rate, and 404 handling."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_issuer.db")
        load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def test_godavari_scorecard_svc_rate_and_no_other_bank_names(self):
        resp = self.client.get("/api/issuer/Godavari Bank/scorecard")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.assertEqual(data["bank"], "Godavari Bank")
        self.assertGreater(data["first_tap_svc_not_created_rate"], 60.0)
        self.assertIn("benchmark_all_banks", data)

        serialized = json.dumps(data).lower()
        for other_bank in ("kaveri", "narmada", "tapti"):
            self.assertNotIn(other_bank, serialized)

    def test_unknown_bank_returns_404(self):
        resp = self.client.get("/api/issuer/Unknown Bank/scorecard")
        self.assertEqual(resp.status_code, 404)

    def test_issuer_declines_feed_uses_card_tokens(self):
        resp = self.client.get("/api/issuer/Godavari Bank/declines?since=2026-08-01T00:00:00")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["bank"], "Godavari Bank")
        self.assertGreater(body["count"], 0)
        first = body["declines"][0]
        self.assertTrue(str(first["card_token"]).startswith("{{CARD_REF_"))
        self.assertTrue(len(first["plain_reason"]) > 0)
