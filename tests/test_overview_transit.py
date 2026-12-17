"""Unit tests for Transit Overview analytics, media-type cleaning, and the 6 overview charts."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.database import get_connection
from app.main import app
from app.monitor import overview_transit_analytics
from app.transit.ingest import _normalize_media_type, load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"
INDEX_HTML_PATH = Path(__file__).resolve().parent.parent / "static" / "index.html"
APP_JS_PATH = Path(__file__).resolve().parent.parent / "static" / "app.js"


class TestTransitOverviewAnalytics(unittest.TestCase):
    """Verify data cleaning, 6 overview chart calculations, API payload, and UI hooks."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_overview.db")
        cls.stats = load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def test_media_type_normalization_variants(self):
        for raw in ("RuPay NCMC", "NCMC Card", "ncmc", "RuPay-NCMC", "NCMC (RuPay)", "MCMC"):
            norm, fixed = _normalize_media_type(raw)
            self.assertEqual(norm, "NCMC")
            self.assertTrue(fixed)

        norm_exact, fixed_exact = _normalize_media_type("NCMC")
        self.assertEqual(norm_exact, "NCMC")
        self.assertFalse(fixed_exact)

    def test_overview_transit_analytics_six_charts(self):
        data = overview_transit_analytics()
        self.assertTrue(data["dataset_loaded"])
        self.assertEqual(data["gate_transaction_count"], 5000)

        m = data["metrics"]
        self.assertEqual(m["total_taps"], 5000)
        self.assertEqual(m["overall_decline_count"], 243)
        self.assertEqual(m["ncmc_taps"], 754)
        self.assertEqual(m["ncmc_declines"], 170)
        self.assertAlmostEqual(m["ncmc_decline_rate"], 22.55, places=2)

        charts = data["charts"]
        # 1. Decline rate by media type (only 4 cleaned types)
        by_media = {r["media_type"]: r for r in charts["decline_by_media"]}
        self.assertEqual(set(by_media.keys()), {"NCMC", "QR (App)", "SMRC Card", "Token"})
        self.assertAlmostEqual(by_media["NCMC"]["decline_rate"], 22.55, places=2)
        self.assertAlmostEqual(by_media["QR (App)"]["decline_rate"], 2.36, places=2)
        self.assertAlmostEqual(by_media["SMRC Card"]["decline_rate"], 1.65, places=2)
        self.assertAlmostEqual(by_media["Token"]["decline_rate"], 0.54, places=2)

        # 2. Declines by code (count)
        by_code = {r["decline_code"]: r["count"] for r in charts["declines_by_code"]}
        self.assertEqual(by_code["INSUFF_OFFLINE_BAL"], 87)
        self.assertEqual(by_code["QR_EXPIRED"], 51)
        self.assertEqual(by_code["SVC_NOT_CREATED"], 44)
        self.assertEqual(by_code["READ_TIMEOUT"], 37)
        self.assertEqual(by_code["SMRC_LOW_BAL"], 16)
        self.assertEqual(by_code["TOKEN_INVALID"], 6)
        self.assertEqual(by_code["CARD_BLOCKED"], 2)

        # 3. First-tap SVC_NOT_CREATED rate by issuer bank
        by_bank = {r["issuer_bank"]: r for r in charts["first_tap_svc_by_bank"]}
        self.assertIn("Godavari Bank", by_bank)
        self.assertEqual(by_bank["Godavari Bank"]["svc_not_created"], 42)
        self.assertEqual(by_bank["Godavari Bank"]["taps"], 51)
        self.assertAlmostEqual(by_bank["Godavari Bank"]["rate"], 82.35, places=2)

        # 4. NCMC READ_TIMEOUT rate by gate firmware
        by_fw = {r["gate_firmware"]: r for r in charts["ncmc_read_timeout_by_firmware"]}
        self.assertEqual(by_fw["B-2.1"]["read_timeouts"], 30)
        self.assertEqual(by_fw["B-2.1"]["taps"], 236)
        self.assertAlmostEqual(by_fw["B-2.1"]["rate"], 12.71, places=2)

        # 5. INSUFF_OFFLINE_BAL rate: top-up pending x balance
        cells = {
            (c["topup_pending"], c["balance_bucket"]): c
            for c in charts["insuff_bal_topup_by_balance"]["cells"]
        }
        self.assertEqual(cells[(1, "Balance < Fare")]["insuff_declines"], 51)
        self.assertEqual(cells[(1, "Balance < Fare")]["taps"], 53)
        self.assertAlmostEqual(cells[(1, "Balance < Fare")]["rate"], 96.23, places=2)
        self.assertEqual(cells[(0, "Balance < Fare")]["insuff_declines"], 36)
        self.assertEqual(cells[(0, "Balance < Fare")]["taps"], 41)
        self.assertAlmostEqual(cells[(0, "Balance < Fare")]["rate"], 87.80, places=2)
        self.assertEqual(cells[(1, "Balance >= Fare")]["rate"], 0.0)
        self.assertEqual(cells[(0, "Balance >= Fare")]["rate"], 0.0)

        # 6. Decline rate by hour (all media vs NCMC)
        hourly = charts["hourly_decline_all_vs_ncmc"]
        self.assertGreaterEqual(len(hourly), 18)
        self.assertEqual(sum(h["all_taps"] for h in hourly), 5000)
        self.assertEqual(sum(h["ncmc_taps"] for h in hourly), 754)

        # 7. Complaint types by keyword count + 8. Top matched complaint keywords (sorted DESC)
        comp_kw = charts["complaints_by_keyword"]
        self.assertEqual(sum(c["count"] for c in comp_kw), 90)
        self.assertEqual(comp_kw[0]["count"], max(c["count"] for c in comp_kw))
        by_theme = {c["theme"]: c for c in comp_kw}
        self.assertEqual(by_theme["top_up_not_reflected"]["count"], 24)
        self.assertEqual(by_theme["first_use_not_activated"]["count"], 20)
        self.assertEqual(by_theme["card_not_read"]["count"], 16)
        self.assertEqual(by_theme["qr_or_token"]["count"], 10)
        self.assertEqual(by_theme["staff_awareness"]["count"], 8)
        self.assertEqual(by_theme["refund_or_double_deduction"]["count"], 7)
        self.assertEqual(by_theme["non_gate_feature_request"]["count"], 3)
        self.assertEqual(by_theme["positive_feedback"]["count"], 2)
        self.assertGreater(len(by_theme["top_up_not_reflected"]["top_keywords"]), 0)

        top_kws = charts["top_complaint_keywords"]
        self.assertGreater(len(top_kws), 0)
        self.assertEqual(top_kws[0]["count"], max(k["count"] for k in top_kws))

    def test_overview_endpoint_returns_transit_payload(self):
        resp = self.client.get("/api/analytics/overview")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["dataset_loaded"])
        self.assertEqual(len(body["charts"].keys()), 8)

    def test_defensive_sql_cleaning_groups_dirty_ncmc_variants(self):
        # Insert an uncleaned row directly into SQLite to verify SQL-level defensive cleanup
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO gate_transactions (
                    txn_id, ts, hour, station, gate_id, gate_vendor, gate_firmware,
                    media_type, issuer_bank, first_transit_tap, offline_balance_inr,
                    fare_inr, online_topup_pending, result, decline_code
                ) VALUES (
                    'DIRTY_TEST_1', '2026-08-05T09:15:00', 9, 'Sagar Central', 'G1',
                    'Vendor A', 'A-4.0', 'RuPay NCMC', 'Godavari Bank', 0, 100.0,
                    20.0, 0, 'SUCCESS', NULL
                );
                """
            )
        try:
            data = overview_transit_analytics()
            media_names = {r["media_type"] for r in data["charts"]["decline_by_media"]}
            self.assertEqual(media_names, {"NCMC", "QR (App)", "SMRC Card", "Token"})
            ncmc_row = next(r for r in data["charts"]["decline_by_media"] if r["media_type"] == "NCMC")
            self.assertEqual(ncmc_row["taps"], 755)
        finally:
            with get_connection() as conn:
                conn.execute("DELETE FROM gate_transactions WHERE txn_id = 'DIRTY_TEST_1';")

    def test_frontend_contains_six_transit_charts_and_no_old_overview(self):
        html_text = INDEX_HTML_PATH.read_text(encoding="utf-8")
        js_text = APP_JS_PATH.read_text(encoding="utf-8")

        expected_canvases = [
            "chart-media-decline-rate",
            "chart-declines-by-code",
            "chart-first-tap-svc-bank",
            "chart-ncmc-timeout-firmware",
            "chart-insuff-topup-balance",
            "chart-hourly-all-vs-ncmc",
            "chart-complaints-by-keyword",
            "chart-top-complaint-keywords",
        ]
        for cid in expected_canvases:
            self.assertIn(cid, html_text)
            self.assertIn(cid, js_text)

        for old_id in ("chart-approval-time", "chart-response-codes", "chart-approval-network", "chart-approval-channel"):
            self.assertNotIn(old_id, html_text)
            self.assertNotIn(old_id, js_text)


if __name__ == "__main__":
    unittest.main()
