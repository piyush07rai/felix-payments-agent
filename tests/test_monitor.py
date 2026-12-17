"""Unit tests for Phase 3 pure-SQL monitoring, anomaly detection, and vendor defect tickets."""

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.monitor import detect_anomalies, firmware_health, gate_health, hourly_trend
from app.security.approval import approval_store
from app.transit.ingest import load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestMonitorAndOps(unittest.TestCase):
    """Verify Ops monitoring metrics, anomaly thresholds, and governed vendor tickets."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_monitor.db")
        load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def test_detect_anomalies_flags_b21_read_timeout_high_and_never_station_alone(self):
        anomalies = detect_anomalies()
        self.assertGreater(len(anomalies), 0)

        # Must raise a high-severity READ_TIMEOUT alert for B-2.1 owned by AFC vendor
        b21_alerts = [
            a for a in anomalies
            if a["dimension"] == "gate_firmware"
            and a["cohort_value"] == "B-2.1"
            and a["decline_code"] == "READ_TIMEOUT"
        ]
        self.assertEqual(len(b21_alerts), 1)
        b21 = b21_alerts[0]
        self.assertEqual(b21["severity"], "high")
        self.assertEqual(b21["owner"], "AFC vendor")
        self.assertGreater(b21["cohort_rate"], 12.0)
        self.assertLess(b21["fleet_rate"], 2.0)
        self.assertGreaterEqual(b21["taps"], 30)
        self.assertGreaterEqual(b21["declines"], 5)

        # No alert may be raised for station alone
        station_alerts = [a for a in anomalies if a["dimension"] == "station"]
        self.assertEqual(station_alerts, [])

    def test_gate_firmware_and_hourly_trend_metrics(self):
        gh = gate_health("NCMC")
        self.assertTrue(gh["ready"])
        self.assertEqual(gh["summary"]["media_taps"], 754)
        self.assertGreater(len(gh["gates"]), 0)

        fh = firmware_health("NCMC")
        self.assertTrue(fh["ready"])
        b21_fw = next(f for f in fh["firmware"] if f["gate_firmware"] == "B-2.1")
        self.assertIsNotNone(b21_fw["success_tap_duration_ms"]["median"])
        self.assertIsNotNone(b21_fw["success_tap_duration_ms"]["p10"])
        self.assertIsNotNone(b21_fw["read_timeout_tap_duration_ms"]["median"])
        self.assertIsNotNone(b21_fw["read_timeout_tap_duration_ms"]["p10"])

        ht = hourly_trend("NCMC")
        self.assertTrue(ht["ready"])
        self.assertIn("peak", ht)
        self.assertIn("off_peak", ht)
        self.assertGreater(len(ht["hourly"]), 0)

    def test_ops_api_and_vendor_defect_ticket_approval_store(self):
        anomalies_resp = self.client.get("/api/ops/anomalies")
        self.assertEqual(anomalies_resp.status_code, 200)
        anomalies = anomalies_resp.json()["anomalies"]
        b21 = next(
            a for a in anomalies
            if a["dimension"] == "gate_firmware" and a["cohort_value"] == "B-2.1" and a["decline_code"] == "READ_TIMEOUT"
        )

        ticket_resp = self.client.post(f"/api/ops/anomalies/{b21['id']}/ticket")
        self.assertEqual(ticket_resp.status_code, 200)
        body = ticket_resp.json()
        self.assertTrue(body["success"])
        proposal = body["proposal"]
        self.assertEqual(proposal["action_type"], "vendor_defect_ticket")
        self.assertEqual(proposal["status"], "PENDING_HUMAN_APPROVAL")
        self.assertTrue(proposal["execution_locked"])

        evidence = json.loads(proposal["evidence"])
        self.assertEqual(evidence["card_type"], "NCMC")
        self.assertEqual(evidence["decline_code"], "READ_TIMEOUT")
        self.assertIn("date_range", evidence)
        self.assertIn("tap_duration_distribution_ms", evidence)

        stored = approval_store.get_proposal(proposal["proposal_id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["action_type"], "vendor_defect_ticket")
