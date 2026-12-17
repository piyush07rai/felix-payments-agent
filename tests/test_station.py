"""Unit tests for Phase 4 Station card diagnosis, bilingual guidance, and approval-locked actions."""

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.card_diagnosis import diagnose_card
from app.config import settings
from app.database import get_connection
from app.main import app
from app.security.approval import approval_store
from app.transit.ingest import load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestStationCardDiagnosis(unittest.TestCase):
    """Verify all 6 deterministic verdicts on real SMRC card_refs and approval-locked actions."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_station.db")
        load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def _pick_card_whose_latest_decline_is(self, code: str, pending: int = None) -> str:
        """Pick a real card_ref whose most recent DECLINED tap matches code (and optional pending flag)."""
        with get_connection(read_only=True) as conn:
            rows = conn.execute(
                """
                SELECT g1.card_ref, g1.decline_code, g1.online_topup_pending
                FROM gate_transactions g1
                WHERE g1.media_type = 'NCMC'
                  AND g1.card_ref IS NOT NULL
                  AND g1.result = 'DECLINED'
                  AND g1.ts = (
                      SELECT MAX(g2.ts)
                      FROM gate_transactions g2
                      WHERE g2.card_ref = g1.card_ref AND g2.result = 'DECLINED'
                  )
                  AND g1.decline_code = ?
                ORDER BY g1.ts DESC;
                """,
                (code,),
            ).fetchall()
            for r in rows:
                if pending is None or r["online_topup_pending"] == pending:
                    return str(r["card_ref"])
        self.fail(f"No card found with latest decline={code} pending={pending}")

    def _pick_card_with_no_recent_decline(self) -> str:
        with get_connection(read_only=True) as conn:
            row = conn.execute(
                """
                SELECT card_ref
                FROM gate_transactions
                WHERE media_type = 'NCMC' AND card_ref IS NOT NULL
                GROUP BY card_ref
                HAVING SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END) = 0
                LIMIT 1;
                """
            ).fetchone()
            self.assertIsNotNone(row)
            return str(row["card_ref"])

    def test_all_six_verdicts_with_real_cards(self):
        cases = [
            (self._pick_card_whose_latest_decline_is("SVC_NOT_CREATED"), "card needs transit service"),
            (self._pick_card_whose_latest_decline_is("INSUFF_OFFLINE_BAL", pending=1), "top-up pending, money is safe"),
            (self._pick_card_whose_latest_decline_is("READ_TIMEOUT"), "gate reader fault, not your card"),
            (self._pick_card_whose_latest_decline_is("INSUFF_OFFLINE_BAL", pending=0), "low balance"),
            (self._pick_card_whose_latest_decline_is("CARD_BLOCKED"), "card blocked by bank"),
            (self._pick_card_with_no_recent_decline(), "no recent decline"),
        ]
        for card_ref, expected_verdict in cases:
            suffix = card_ref[-4:]
            diag = diagnose_card(suffix)
            self.assertTrue(diag["found"], f"Card {card_ref} should be found")
            self.assertFalse(diag["multiple_matches"])
            self.assertEqual(diag["verdict"], expected_verdict, f"Failed for {card_ref}: {diag}")
            self.assertLessEqual(len(diag["taps"]), 5)
            self.assertGreaterEqual(len(diag["taps"]), 1)

    def test_station_endpoint_and_approval_locked_actions(self):
        svc_ref = self._pick_card_whose_latest_decline_is("SVC_NOT_CREATED")
        suffix = svc_ref[-4:]

        resp = self.client.get(f"/api/station/card/{suffix}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["verdict"], "card needs transit service")
        self.assertIn("en", data["commuter_script"])
        self.assertIn("hi", data["commuter_script"])
        self.assertIn("sla_hours", data["escalation_contact"])
        action_types = [a["action_type"] for a in data["allowed_actions"]]
        self.assertIn("create_transit_service", action_types)

        act_resp = self.client.post(
            "/api/station/action",
            json={
                "card_suffix": suffix,
                "action_type": "create_transit_service",
                "station": "Sagar Central",
                "gate_id": "SAG-G1",
                "staff_id": "staff_test_01",
            },
        )
        self.assertEqual(act_resp.status_code, 200)
        act_body = act_resp.json()
        self.assertEqual(act_body["message"], "Queued for approval")
        self.assertEqual(act_body["status"], "PENDING_HUMAN_APPROVAL")
        self.assertTrue(act_body["execution_locked"])

        stored = approval_store.get_proposal(act_body["proposal_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["status"], "PENDING_HUMAN_APPROVAL")
        self.assertEqual(stored["action_type"], "create_transit_service")
