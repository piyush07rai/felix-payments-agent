"""Regression tests verifying dynamic, query-aware behavior across Ops, Station, Assistant, Bank, and MD Scorecard."""

import tempfile
import unittest
from pathlib import Path

from app.agent import analyst_agent
from app.card_diagnosis import build_station_guidance, diagnose_card
from app.commuter_assistant import (
    ASSISTANT_SESSIONS,
    _extract_suffix_from_text,
    classify_station_problem,
    handle_assistant_message,
)
from app.config import settings
from app.issuer_scorecard import (
    get_issuer_declines_feed,
    get_issuer_scorecard,
    list_supported_banks,
)
from app.monitor import firmware_health, gate_health, hourly_trend
from app.transit.ingest import load_smrc_workbook
from app.transit.scorecard import build_scorecard, render_scorecard_html

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestDynamicTransitFeatures(unittest.TestCase):
    """Ensure all 5 transit views/personas are data-driven and query-responsive."""

    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(cls.tmp_dir.name) / "test_dynamic_transit.db")
        load_smrc_workbook(WORKBOOK_PATH)

    @classmethod
    def tearDownClass(cls):
        settings.DATABASE_PATH = cls.orig_db_path
        cls.tmp_dir.cleanup()

    def setUp(self):
        ASSISTANT_SESSIONS.clear()

    def test_assistant_gives_distinct_query_specific_replies(self):
        orig_provider = analyst_agent.provider
        try:
            analyst_agent.provider = "fallback"
            q_hinglish = handle_assistant_message("s_hi_lat", "Mera card gate pe nahi chal raha")
            q_hindi = handle_assistant_message("s_hi", "मेरा कार्ड गेट पर काम नहीं कर रहा")
            q_topup = handle_assistant_message("s_tp", "I topped up but the gate says low balance")
            q_new = handle_assistant_message("s_new", "New card not accepted")
            q_timeout = handle_assistant_message("s_to", "What does READ_TIMEOUT mean?")
            q_block = handle_assistant_message("s_blk", "My card is blocked by bank")

            replies = [
                q_hinglish["reply"],
                q_hindi["reply"],
                q_topup["reply"],
                q_new["reply"],
                q_timeout["reply"],
                q_block["reply"],
            ]
            self.assertEqual(len(set(replies)), len(replies))
            self.assertIn("INSUFF_OFFLINE_BAL", q_topup["reply"])
            self.assertIn("SVC_NOT_CREATED", q_new["reply"])
            self.assertIn("last 4", q_new["reply"].lower())
            self.assertIn("READ_TIMEOUT", q_timeout["reply"])
            self.assertIn("CARD_BLOCKED", q_block["reply"])

            # Card follow-ups in same session must answer each specific question differently
            c_init = handle_assistant_message("s_card", "My card ends in C055")
            c_taps = handle_assistant_message("s_card", "show my last taps")
            c_sla = handle_assistant_message("s_card", "who is the owner and SLA?")
            c_why = handle_assistant_message("s_card", "why did it fail?")
            card_replies = [c_init["reply"], c_taps["reply"], c_sla["reply"], c_why["reply"]]
            self.assertEqual(len(set(card_replies)), 4)
            self.assertIn("Airport Road", c_taps["reply"])
            self.assertIn("48 hours", c_sla["reply"])
        finally:
            analyst_agent.provider = orig_provider

    def test_suffix_extractor_skips_years_and_amounts(self):
        self.assertIsNone(_extract_suffix_from_text("In 2026 I added Rs 1000 rupees"))
        self.assertEqual(_extract_suffix_from_text("My card ends in C055"), "C055")
        self.assertEqual(_extract_suffix_from_text("Check XXXX52D0 please"), "52D0")

    def test_station_dynamic_guidance_and_classifier(self):
        diag = diagnose_card("C055")
        guided = build_station_guidance(diag)
        self.assertTrue(guided["found"])
        self.assertIn("Airport Road", guided["commuter_script"]["en"])
        self.assertIn("Godavari Bank", guided["commuter_script"]["en"])

        orig_provider = analyst_agent.provider
        try:
            analyst_agent.provider = "fallback"
            cls_new = classify_station_problem("Brand new Godavari card beeped red at gate G3")
            self.assertEqual(cls_new["decline_code"], "SVC_NOT_CREATED")
            cls_tp = classify_station_problem("Online recharge pending, gate says low balance")
            self.assertEqual(cls_tp["decline_code"], "INSUFF_OFFLINE_BAL")
        finally:
            analyst_agent.provider = orig_provider

    def test_ops_supports_all_media_and_station_filters(self):
        gh_all = gate_health(media="ALL", station="Sagar Central")
        self.assertTrue(gh_all["ready"])
        self.assertGreater(len(gh_all["gates"]), 0)
        self.assertTrue(all(g["station"] == "Sagar Central" for g in gh_all["gates"]))

        fh_all = firmware_health(media="ALL", station="Sagar Central")
        self.assertTrue(fh_all["ready"])
        ht_all = hourly_trend(media="ALL", station="Sagar Central")
        self.assertTrue(ht_all["ready"])

    def test_bank_dynamic_discovery_and_declines_feed(self):
        banks = list_supported_banks()
        self.assertIn("Godavari Bank", banks)
        for bank in banks:
            sc = get_issuer_scorecard(bank)
            feed = get_issuer_declines_feed(bank)
            self.assertIsNotNone(sc)
            self.assertIsNotNone(feed)
            self.assertGreater(sc["taps"], 0)

    def test_scorecard_dynamic_weeks_and_empty_state_html(self):
        sc = build_scorecard()
        self.assertTrue(sc["ready"])
        self.assertGreaterEqual(len(sc["available_weeks"]), 1)
        first_week = sc["available_weeks"][0]["week_start"]
        sc_week = build_scorecard(week_start=first_week)
        self.assertTrue(sc_week["ready"])
        self.assertEqual(len(sc_week["failure_modes"]), 3)

        empty_html = render_scorecard_html({"ready": False, "week_covered": "No transit data"})
        self.assertIn("No transit data", empty_html)

    def test_transit_agent_fallback_is_query_aware(self):
        orig_provider = analyst_agent.provider
        try:
            analyst_agent.provider = "fallback"
            r_bank = analyst_agent.run_chat("Which banks fail on first tap?", domain="transit")
            r_fw = analyst_agent.run_chat("Which firmware has READ_TIMEOUT?", domain="transit")
            r_st = analyst_agent.run_chat("Compare station decline rates", domain="transit")
            self.assertNotEqual(r_bank["response"], r_fw["response"])
            self.assertNotEqual(r_fw["response"], r_st["response"])
            self.assertIn("Issuer Bank", r_bank["response"])
            self.assertIn("Firmware", r_fw["response"])
            self.assertIn("Station", r_st["response"])
        finally:
            analyst_agent.provider = orig_provider
