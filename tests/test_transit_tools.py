"""Unit tests for transit diagnostic tools, domain evaluation, and card_ref vaulting."""

import tempfile
import unittest
from pathlib import Path

from app.config import settings
from app.evaluation import evaluator
from app.privacy import PrivacyVault, reset_active_privacy_vault, set_active_privacy_vault
from app.transit.ingest import load_smrc_workbook
from app.transit.tools import (
    get_card_status,
    get_transit_baseline,
    lookup_decline_code,
    run_transit_sql,
)

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestTransitToolsAndEvaluation(unittest.TestCase):
    """Verify transit tools, SQL table restriction, privacy vaulting, and ground-truth evaluation."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_transit_tools.db")
        load_smrc_workbook(WORKBOOK_PATH)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def test_run_transit_sql_allows_transit_tables_and_blocks_payments_table(self):
        ok = run_transit_sql("SELECT COUNT(*) AS cnt FROM gate_transactions;")
        self.assertTrue(ok["success"])
        self.assertEqual(ok["rows"][0][0], 5000)

        blocked = run_transit_sql("SELECT COUNT(*) FROM transactions;")
        self.assertFalse(blocked["success"])
        self.assertIn("not allowed", blocked["error"].lower())

        blocked_card_ref = run_transit_sql("SELECT card_ref FROM gate_transactions LIMIT 1;")
        self.assertFalse(blocked_card_ref["success"])
        self.assertIn("card_ref", blocked_card_ref["error"].lower())

    def test_lookup_decline_code_and_baseline(self):
        code_res = lookup_decline_code("READ_TIMEOUT")
        self.assertTrue(code_res["found"])
        self.assertEqual(code_res["owner"], "AFC vendor")
        self.assertTrue(len(code_res["plain_reason_hi"]) > 0)

        b_res = get_transit_baseline("decline_rate", "media_type")
        self.assertTrue(b_res["success"])
        self.assertGreater(b_res["fleet_decline_rate"], 4.0)
        ncmc = next(g for g in b_res["groups"] if g["dimension_value"] == "NCMC")
        self.assertGreaterEqual(ncmc["decline_rate"], 21.0)
        self.assertLessEqual(ncmc["decline_rate"], 24.0)

    def test_get_card_status_uses_privacy_tokens(self):
        sample = run_transit_sql(
            "SELECT txn_id, result FROM gate_transactions WHERE media_type = 'NCMC' AND result = 'DECLINED' LIMIT 1;"
        )
        self.assertTrue(sample["success"])

        vault = PrivacyVault(session_id="test_card_status")
        tok = set_active_privacy_vault(vault)
        try:
            # Find a real card_ref via direct connection only in test setup
            from app.database import get_connection
            with get_connection(read_only=True) as conn:
                real_ref = conn.execute(
                    "SELECT card_ref FROM gate_transactions WHERE card_ref IS NOT NULL AND result = 'DECLINED' LIMIT 1;"
                ).fetchone()[0]

            scrubbed_prompt = vault.tokenize_text(f"Check card {real_ref}")
            self.assertNotIn(real_ref, scrubbed_prompt)
            self.assertIn("{{CARD_REF_1}}", scrubbed_prompt)

            res = get_card_status("{{CARD_REF_1}}")
            self.assertTrue(res["success"])
            self.assertEqual(res["card_ref"], "{{CARD_REF_1}}")
            self.assertGreaterEqual(res["tap_count"], 1)
            self.assertLessEqual(res["tap_count"], 5)
            self.assertIsNotNone(res["latest_decline_details"])
        finally:
            reset_active_privacy_vault(tok)

    def test_transit_evaluation_matches_three_ground_truth_findings(self):
        mock_inv = {
            "domain": "transit",
            "runtime": 2.1,
            "steps_executed": 5,
            "tool_activity": [{"tool": "run_transit_sql"}],
            "findings": [
                {
                    "problem": "B-2.1 firmware READ_TIMEOUT spike on NCMC",
                    "evidence": "12.71% READ_TIMEOUT vs 1.4% elsewhere",
                    "likely_cause": "Vendor B firmware B-2.1 reader timeout",
                    "cause_category": "AFC vendor",
                    "responsible_party": "AFC vendor",
                },
                {
                    "problem": "Godavari Bank first-tap SVC_NOT_CREATED failures",
                    "evidence": "82.35% decline rate on first_transit_tap=1",
                    "likely_cause": "Issuer bank offline wallet not created",
                    "cause_category": "Issuer bank",
                    "responsible_party": "Issuer bank",
                },
                {
                    "problem": "Pending top-up INSUFF_OFFLINE_BAL declines",
                    "evidence": "online_topup_pending=1 shows 86.44% INSUFF_OFFLINE_BAL",
                    "likely_cause": "Pending online top-up not yet synced to chip",
                    "cause_category": "Issuer bank / acquirer",
                    "responsible_party": "Issuer bank / acquirer",
                },
            ],
        }
        ev = evaluator.evaluate_investigation(mock_inv, domain="transit")
        self.assertEqual(ev["evaluation_status"], "evaluated")
        self.assertEqual(ev["domain"], "transit")
        self.assertEqual(ev["metrics"]["true_positives"], 3)
        self.assertEqual(ev["metrics"]["detection_rate"], 100.0)
