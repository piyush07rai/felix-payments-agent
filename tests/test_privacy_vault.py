"""Unit and integration-style tests for Zero-PII Vault and Microsoft Presidio path."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.privacy import PrivacyVault, get_global_privacy_status


class TestPrivacyVault(unittest.TestCase):
    def test_overlap_safety_txn_custom_not_corrupted_by_phone_regex(self):
        vault = PrivacyVault(session_id="test_overlap")
        raw = "Check txn TXN-1234567890 for failure"
        scrubbed = vault.tokenize_text(raw)
        self.assertIn("{{TXN_REF_1}}", scrubbed)
        self.assertNotIn("{{PHONE_REF_1}}", scrubbed)
        self.assertEqual(vault.rehydrate_text(scrubbed), raw)

    def test_allow_list_preserves_domain_terms_and_tokenizes_transit_card(self):
        vault = PrivacyVault(session_id="test_transit")
        raw = "Why did card XXXX52D0 fail at Sagar Central via Godavari Bank?"
        scrubbed = vault.tokenize_text(raw)
        self.assertEqual(scrubbed, "Why did card {{CARD_REF_1}} fail at Sagar Central via Godavari Bank?")
        self.assertIn("Sagar Central", scrubbed)
        self.assertIn("Godavari Bank", scrubbed)
        self.assertEqual(vault.rehydrate_text(scrubbed), raw)

    def test_indian_pii_detection_pan_aadhaar_upi_phone(self):
        vault = PrivacyVault(session_id="test_indian")
        raw = (
            "Commuter +91 98765 43210 with PAN ABCDE1234F, "
            "Aadhaar 2345 6789 0123, UPI rahul@okicici had NCMC issue."
        )
        scrubbed = vault.tokenize_text(raw)
        self.assertIn("{{PHONE_REF_1}}", scrubbed)
        self.assertIn("{{PAN_REF_1}}", scrubbed)
        self.assertIn("{{AADHAAR_REF_1}}", scrubbed)
        self.assertIn("{{UPI_REF_1}}", scrubbed)
        self.assertNotIn("98765", scrubbed)
        self.assertNotIn("ABCDE1234F", scrubbed)
        self.assertNotIn("2345 6789 0123", scrubbed)
        self.assertNotIn("rahul@okicici", scrubbed)
        self.assertEqual(vault.rehydrate_text(scrubbed), raw)

    def test_luhn_card_email_uuid_and_idempotent_double_scan(self):
        vault = PrivacyVault(session_id="test_std")
        raw = (
            "User john.doe@enterprise.com card 4111 1111 1111 1111 "
            "failed txn bd3aa0d0-2cf7-46f0-a2b6-8a498a8eb49b."
        )
        scrubbed = vault.tokenize_text(raw)
        self.assertIn("{{EMAIL_REF_1}}", scrubbed)
        self.assertIn("{{CARD_REF_1}}", scrubbed)
        self.assertIn("{{TXN_REF_1}}", scrubbed)
        # Re-scanning already tokenized output must not corrupt tokens
        rescrubbed = vault.tokenize_text(scrubbed)
        self.assertEqual(rescrubbed, scrubbed)
        self.assertEqual(vault.rehydrate_text(scrubbed), raw)

    def test_deny_list_blocks_sensitive_columns(self):
        vault = PrivacyVault(session_id="test_deny")
        blocked, err = vault.check_deny_list("SELECT cvv, pin FROM transactions")
        self.assertTrue(blocked)
        self.assertIsNotNone(err)

        ok, err_ok = vault.check_deny_list("SELECT gate_id, decline_code FROM transit_taps")
        self.assertFalse(ok)
        self.assertIsNone(err_ok)

    def test_sql_result_sanitization_and_desanitization(self):
        vault = PrivacyVault(session_id="test_sql")
        scrubbed = vault.tokenize_text("Check card XXXX52D0")
        sql = f"SELECT txn_id, card_ref, phone FROM taps WHERE card_ref = '{scrubbed}'"
        desanitized = vault.desanitize_query(sql)
        self.assertIn("XXXX52D0", desanitized)

        cols, rows = vault.sanitize_sql_result(
            ["txn_id", "card_ref", "phone"],
            [["TXN-99887766", "XXXX52D0", "+91 98765 43210"]],
        )
        self.assertEqual(cols, ["txn_id", "card_ref", "phone"])
        self.assertTrue(rows[0][0].startswith("{{TXN_REF_"))
        self.assertEqual(rows[0][1], "{{CARD_REF_1}}")
        self.assertTrue(rows[0][2].startswith("{{PHONE_REF_"))

    def test_presidio_engine_path_with_mocked_engines(self):
        text = "Rahul Sharma (PAN ABCDE1234F) tapped XXXX52D0 at Sagar Central"

        class FakeAnalyzer:
            def analyze(self, text, entities, language, allow_list):
                return [
                    SimpleNamespace(entity_type="PERSON", start=0, end=12, score=0.85),
                    SimpleNamespace(entity_type="IN_PAN", start=18, end=28, score=0.85),
                    SimpleNamespace(entity_type="TRANSIT_CARD_REF", start=37, end=45, score=0.95),
                    # Domain allow-list guard should filter out Sagar Central even if returned
                    SimpleNamespace(entity_type="PERSON", start=49, end=62, score=0.85),
                ]

        class FakeOperatorConfig:
            def __init__(self, op_name, params):
                self.op_name = op_name
                self.params = params

        class FakeAnonymizer:
            def anonymize(self, text, analyzer_results, operators):
                out = text
                for res in sorted(analyzer_results, key=lambda r: r.start, reverse=True):
                    val = out[res.start : res.end]
                    repl = operators[res.entity_type].params["lambda"](val)
                    out = out[: res.start] + repl + out[res.end :]
                return SimpleNamespace(text=out)

        vault = PrivacyVault(session_id="test_presidio_mock")
        with patch(
            "app.privacy._get_presidio_engines",
            return_value=(FakeAnalyzer(), FakeAnonymizer(), FakeOperatorConfig),
        ):
            scrubbed = vault.tokenize_text(text)

        self.assertEqual(scrubbed, "{{USER_REF_1}} (PAN {{PAN_REF_1}}) tapped {{CARD_REF_1}} at Sagar Central")
        self.assertEqual(vault.rehydrate_text(scrubbed), text)

    def test_global_privacy_status_includes_engine_metadata(self):
        status = get_global_privacy_status()
        self.assertTrue(status["shield_active"])
        self.assertIn("engine", status)
        self.assertIn("presidio_available", status)
        self.assertIn("forbidden_columns", status)


if __name__ == "__main__":
    unittest.main()
