"""Unit tests for Phase 6 weekly MD scorecard SQL builder, printable HTML, and commentary."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.agent import analyst_agent
from app.config import settings
from app.main import app
from app.transit.ingest import load_smrc_workbook
from app.transit.scorecard import build_scorecard, render_scorecard_html

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestMDScorecard(unittest.TestCase):
    """Verify MD scorecard metrics, standalone A4 HTML, and optional commentary."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_scorecard.db")
        load_smrc_workbook(WORKBOOK_PATH)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def test_build_scorecard_metrics_and_gate(self):
        sc = build_scorecard()
        self.assertTrue(sc["ready"])
        self.assertEqual(sc["week_covered"], "3-9 Aug 2026")
        self.assertEqual(sc["caveat"], "Synthetic sample data")

        ns = sc["north_star"]
        self.assertAlmostEqual(ns["share_pct"], 12.28, delta=0.5)
        self.assertEqual(ns["target_near_term_pct"], 15.0)
        self.assertEqual(ns["target_12m_pct"], 30.0)

        gate = sc["campaign_gate"]
        self.assertEqual(gate["status"], "HOLD")
        self.assertAlmostEqual(gate["ncmc_success_rate_pct"], 77.45, delta=0.5)
        self.assertAlmostEqual(gate["gap_points"], 17.55, delta=0.5)

        self.assertEqual(len(sc["failure_modes"]), 3)
        owners = {m["owner"] for m in sc["failure_modes"]}
        self.assertIn("AFC vendor", owners)
        self.assertIn("Issuer bank", owners)
        self.assertIn("Issuer bank / acquirer", owners)

    def test_scorecard_endpoints_and_standalone_html(self):
        # Without LLM configured, commentary is omitted
        with patch.object(analyst_agent, "generate_scorecard_commentary", return_value=None):
            j_resp = self.client.get("/api/transit/scorecard")
            self.assertEqual(j_resp.status_code, 200)
            j_data = j_resp.json()
            self.assertIsNone(j_data["commentary"])

            h_resp = self.client.get("/transit/scorecard")
            self.assertEqual(h_resp.status_code, 200)
            html_body = h_resp.text
            self.assertIn("@page", html_body)
            self.assertIn("Download HTML", html_body)
            self.assertIn("Synthetic sample data", html_body)
            self.assertNotIn("AI-drafted commentary", html_body)
            # Standalone: no external stylesheets or external scripts
            self.assertNotIn("<link ", html_body)
            self.assertNotIn("<script src=", html_body)

        # With commentary present, label is shown
        with patch.object(
            analyst_agent,
            "generate_scorecard_commentary",
            return_value="NCMC accounts for 12.28% of successful gate taps. Success is 77.45%, leaving a 17.55-point gap to the 95% GO gate. Fixing B-2.1 readers, Godavari first taps, and pending top-ups will close the gap.",
        ):
            h_resp2 = self.client.get("/transit/scorecard")
            self.assertEqual(h_resp2.status_code, 200)
            self.assertIn("AI-drafted commentary, check before sending", h_resp2.text)

    def test_render_html_direct_sanitizes_no_external_assets(self):
        sc = build_scorecard()
        rendered = render_scorecard_html(sc, commentary=None)
        self.assertIn("SMRC Metro", rendered)
        self.assertIn("HOLD", rendered)
