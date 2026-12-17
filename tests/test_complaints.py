"""Unit tests for Phase 5 complaint classification, routing, and sanity check."""

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.agent import analyst_agent
from app.complaint_router import ALLOWED_THEMES, THEME_OWNER_MAP, classify_complaints, list_complaints
from app.config import settings
from app.main import app
from app.transit.ingest import load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestComplaintRouting(unittest.TestCase):
    """Verify keyword complaint classification, owner routing, and filter endpoints."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_complaints.db")
        load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def test_keyword_classifier_assigns_valid_themes_and_passes_sanity_check(self):
        orig_provider = analyst_agent.provider
        try:
            analyst_agent.provider = "fallback"
            res = classify_complaints(reclassify=True)
        finally:
            analyst_agent.provider = orig_provider

        self.assertTrue(res["success"])
        self.assertEqual(res["method_used"], "keyword")
        self.assertEqual(res["total_complaints"], 90)
        self.assertEqual(res["classified_count"], 90)

        for item in res["sanity_check"]:
            print(
                f"Sanity {item['theme']}: actual={item['actual']} vs expected={item['expected']} "
                f"(drift={item['drift_pct']}%, flagged={item['flagged_over_50pct']})"
            )
            self.assertFalse(item["flagged_over_50pct"], f"Theme {item['theme']} drifted >50%: {item}")

        all_rows = list_complaints()
        self.assertEqual(all_rows["count"], 90)
        for row in all_rows["complaints"]:
            self.assertIn(row["theme"], ALLOWED_THEMES)
            self.assertEqual(row["owner"], THEME_OWNER_MAP[row["theme"]])
            self.assertIsNotNone(row["routed_at"])

    def test_complaints_api_filters(self):
        resp = self.client.post("/api/complaints/classify")
        self.assertEqual(resp.status_code, 200)

        filtered = self.client.get("/api/complaints?bank=Godavari%20Bank")
        self.assertEqual(filtered.status_code, 200)
        body = filtered.json()
        self.assertGreaterEqual(body["count"], 2)
        for row in body["complaints"]:
            self.assertEqual(row["issuer_bank"], "Godavari Bank")
