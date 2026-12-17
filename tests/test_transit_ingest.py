"""Verification tests for Phase 1 SMRC transit ingestion and card_ref privacy."""

import tempfile
import unittest
from pathlib import Path

from app.config import settings
from app.database import get_connection
from app.privacy import PrivacyVault
from app.transit.ingest import ALLOWED_MEDIA_TYPES, load_smrc_workbook

WORKBOOK_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "SMRC_Case_Study_Dataset.xlsx"


class TestTransitIngest(unittest.TestCase):
    """Test SMRC workbook cleaning, SQLite loading, and card_ref privacy controls."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_db_path = settings.DATABASE_PATH
        settings.DATABASE_PATH = str(Path(self.tmp_dir.name) / "test_transit.db")

    def tearDown(self):
        settings.DATABASE_PATH = self.orig_db_path
        self.tmp_dir.cleanup()

    def test_load_smrc_workbook_and_cleaning_invariants(self):
        stats = load_smrc_workbook(WORKBOOK_PATH)

        self.assertEqual(stats["duplicates_dropped"], 35)
        self.assertEqual(stats["slash_dates_parsed"], 18)
        self.assertEqual(stats["media_type_normalized"], 45)
        self.assertEqual(stats["vendor_backfilled"], 22)
        self.assertEqual(stats["decline_codes_seeded"], 7)

        with get_connection(read_only=True) as conn:
            total_rows = conn.execute("SELECT COUNT(*) FROM gate_transactions;").fetchone()[0]
            self.assertEqual(total_rows, 5000)

            placeholders = ", ".join("?" for _ in ALLOWED_MEDIA_TYPES)
            invalid_media = conn.execute(
                f"SELECT COUNT(*) FROM gate_transactions WHERE media_type IS NULL OR media_type NOT IN ({placeholders});",
                ALLOWED_MEDIA_TYPES,
            ).fetchone()[0]
            self.assertEqual(invalid_media, 0)

            blank_vendor = conn.execute(
                "SELECT COUNT(*) FROM gate_transactions WHERE gate_vendor IS NULL OR TRIM(gate_vendor) = '';"
            ).fetchone()[0]
            self.assertEqual(blank_vendor, 0)

            declined_rows = conn.execute(
                "SELECT COUNT(*) FROM gate_transactions WHERE result = 'DECLINED';"
            ).fetchone()[0]
            print(f"DECLINED gate_transactions count: {declined_rows}")
            self.assertGreaterEqual(declined_rows, 240)
            self.assertLessEqual(declined_rows, 245)

            ncmc_total, ncmc_declined = conn.execute(
                """
                SELECT
                    COUNT(*),
                    SUM(CASE WHEN result = 'DECLINED' THEN 1 ELSE 0 END)
                FROM gate_transactions
                WHERE media_type = 'NCMC';
                """
            ).fetchone()
            ncmc_decline_rate = (ncmc_declined / ncmc_total) * 100.0
            print(f"NCMC decline rate: {ncmc_decline_rate:.2f}% ({ncmc_declined}/{ncmc_total})")
            self.assertGreaterEqual(ncmc_decline_rate, 21.0)
            self.assertLessEqual(ncmc_decline_rate, 24.0)

            bad_flags = conn.execute(
                """
                SELECT COUNT(*) FROM gate_transactions
                WHERE (first_transit_tap IS NOT NULL AND first_transit_tap NOT IN (0, 1))
                   OR (online_topup_pending IS NOT NULL AND online_topup_pending NOT IN (0, 1));
                """
            ).fetchone()[0]
            self.assertEqual(bad_flags, 0)

            complaints_count = conn.execute("SELECT COUNT(*) FROM complaints;").fetchone()[0]
            self.assertEqual(complaints_count, 90)

            decline_codes_count = conn.execute("SELECT COUNT(*) FROM decline_codes;").fetchone()[0]
            self.assertEqual(decline_codes_count, 7)

    def test_card_ref_privacy_tokenization_and_deny_list(self):
        vault = PrivacyVault(session_id="test_transit_privacy")

        prompt = "Why did card XXXX52D0 fail at Sagar Central?"
        scrubbed = vault.tokenize_text(prompt)
        self.assertNotIn("XXXX52D0", scrubbed)
        self.assertIn("{{CARD_REF_1}}", scrubbed)

        rehydrated = vault.rehydrate_text(f"Card {scrubbed.split()[3]} had INSUFF_OFFLINE_BAL.")
        self.assertIn("XXXX52D0", rehydrated)
        self.assertNotIn("{{CARD_REF_1}}", rehydrated)

        allowed, err = vault.check_deny_list("SELECT card_ref, result FROM gate_transactions;")
        self.assertFalse(allowed)
        self.assertIn("card_ref", err)
