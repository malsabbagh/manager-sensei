"""Tests for local offline sanitize-and-continue guard (#121)."""
from __future__ import annotations

import copy
import json
import unittest

from manager_sensei.core import Refusal
from manager_sensei.privacy_sanitizer import (
    COVERED_CATEGORIES,
    SANITIZER_MODE,
    SANITIZER_POLICY,
    SANITIZER_VERSION,
    SanitizerSession,
    unavailable_sanitizer_session,
)

# Synthetic fixture values constructed at runtime so static scanners do not
# mistake test constants for real credentials.
SYNTH_OPENAI_KEY = "sk-" + "proj-" + "SyntheticKey1234567890ABCD"
SYNTH_GH_TOKEN = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWx12"
SYNTH_AWS_KEY = "AKIA" + "1234567890ABCDEF"
SYNTH_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
SYNTH_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA0synthetic000000000000000\n"
    "-----END RSA PRIVATE KEY-----"
)
SYNTH_CRED_URL = "https://svc_user:s3cr3tPass99@db.example.test/app"
SYNTH_EMAIL = "alice.operator@example.test"
SYNTH_PHONE = "415-555-0199"
SYNTH_SSN = "123-45-6789"
SYNTH_CC = "4111 1111 1111 1111"  # Luhn-valid synthetic test card
SYNTH_INLINE_PASS = "hunter2SuperSecret"
SYNTH_BLOB = "raw-unisolatable-blob-value-XYZ"


class FailingBackend:
    def sanitize_text(self, text, *, field_path, allocate_placeholder):
        raise RuntimeError("boom sensitive internal error")


class CustomBackend:
    """Example Daybreak-compatible local backend hook."""

    def sanitize_text(self, text, *, field_path, allocate_placeholder):
        if "INTERNAL_CODENAME_42" in text:
            token = allocate_placeholder("sensitive_field", "INTERNAL_CODENAME_42")
            return text.replace("INTERNAL_CODENAME_42", token), [
                {"category": "sensitive_field", "mode": "span"}
            ]
        return text, []


class TestPrivacySanitizer(unittest.TestCase):
    def test_clean_input_control_unchanged(self) -> None:
        session = SanitizerSession()
        payload = {
            "goal": "Persist note edits across service restart",
            "requirements": [
                {"requirement_id": "R1", "text": "Keep note ID stable on update."},
                {"requirement_id": "R2", "text": "Reject blank titles without overwriting data."},
            ],
            "count": 2,
        }
        original = copy.deepcopy(payload)
        sanitized, receipt = session.sanitize_payload(payload, call_path="planner.product")

        self.assertEqual(sanitized, original)
        self.assertEqual(receipt["sanitizer_version"], SANITIZER_VERSION)
        self.assertEqual(receipt["policy"], SANITIZER_POLICY)
        self.assertEqual(receipt["mode"], SANITIZER_MODE)
        self.assertEqual(receipt["call_path"], "planner.product")
        self.assertEqual(receipt["status"], "clean")
        self.assertEqual(receipt["replacement_count"], 0)
        self.assertEqual(receipt["distinct_placeholder_count"], 0)
        self.assertEqual(receipt["field_replacements"], [])
        self.assertEqual(tuple(receipt["categories_checked"]), COVERED_CATEGORIES)

    def test_synthetic_secrets_and_pii_replaced_without_leakage(self) -> None:
        session = SanitizerSession()
        payload = {
            "notes": (
                f"key={SYNTH_OPENAI_KEY} gh={SYNTH_GH_TOKEN} aws={SYNTH_AWS_KEY} "
                f"jwt={SYNTH_JWT} url={SYNTH_CRED_URL} "
                f"email={SYNTH_EMAIL} phone={SYNTH_PHONE} ssn={SYNTH_SSN} cc={SYNTH_CC} "
                f"password={SYNTH_INLINE_PASS}"
            ),
            "pem_excerpt": SYNTH_PEM,
            "raw_secret_blob": SYNTH_BLOB,
            "header": f"Bearer {SYNTH_GH_TOKEN}",
            "safe_context": "Preserve note IDs and return JSON.",
        }
        raw_snapshot = copy.deepcopy(payload)
        sanitized, receipt = session.sanitize_payload(payload, call_path="planner.product")

        # Raw local input stays untouched.
        self.assertEqual(payload, raw_snapshot)

        # Continue by default with sanitized remainder.
        self.assertEqual(receipt["status"], "sanitized")
        self.assertGreater(receipt["replacement_count"], 0)
        self.assertIn("raw_secret_blob", receipt["field_replacements"])
        self.assertEqual(sanitized["safe_context"], "Preserve note IDs and return JSON.")

        serialized = json.dumps(sanitized) + json.dumps(receipt) + repr(session)
        for secret in (
            SYNTH_OPENAI_KEY,
            SYNTH_GH_TOKEN,
            SYNTH_AWS_KEY,
            SYNTH_JWT,
            SYNTH_PEM,
            "s3cr3tPass99",
            SYNTH_EMAIL,
            SYNTH_PHONE,
            SYNTH_SSN,
            SYNTH_CC,
            "4111111111111111",
            SYNTH_INLINE_PASS,
            SYNTH_BLOB,
        ):
            self.assertNotIn(secret, serialized, f"Sensitive value leaked: {secret!r}")

    def test_repeated_values_keep_consistent_placeholders_across_stages(self) -> None:
        session = SanitizerSession()
        first, r1 = session.sanitize_payload(
            {"owner": SYNTH_EMAIL, "cc_copy": f"Notify {SYNTH_EMAIL} about {SYNTH_OPENAI_KEY}"},
            call_path="planner.product",
        )
        second, r2 = session.sanitize_payload(
            {"architect_note": f"Escalated to {SYNTH_EMAIL} using {SYNTH_OPENAI_KEY}"},
            call_path="planner.architect",
        )

        self.assertEqual(first["owner"], "<REDACTED_EMAIL_1>")
        self.assertIn("<REDACTED_EMAIL_1>", first["cc_copy"])
        self.assertIn("<REDACTED_EMAIL_1>", second["architect_note"])
        self.assertIn("<REDACTED_API_KEY_1>", first["cc_copy"])
        self.assertIn("<REDACTED_API_KEY_1>", second["architect_note"])
        self.assertEqual(r1["distinct_placeholder_count"], 2)
        self.assertEqual(r2["distinct_placeholder_count"], 2)

    def test_whole_field_replacement_for_sensitive_keys_and_unclosed_pem(self) -> None:
        session = SanitizerSession()
        payload = {
            "credentials": {"nested": "value"},
            "api_key": "short",
            "truncated_pem": "-----BEGIN PRIVATE KEY-----\nMIIEpartial",
            "safe_field": "Keep this text intact.",
        }
        sanitized, receipt = session.sanitize_payload(payload, call_path="planner.tech_lead")

        self.assertTrue(sanitized["credentials"].startswith("<REDACTED_FIELD_"))
        self.assertTrue(sanitized["api_key"].startswith("<REDACTED_FIELD_"))
        self.assertTrue(sanitized["truncated_pem"].startswith("<REDACTED_FIELD_"))
        self.assertEqual(sanitized["safe_field"], "Keep this text intact.")
        self.assertIn("credentials", receipt["field_replacements"])
        self.assertIn("api_key", receipt["field_replacements"])
        self.assertIn("truncated_pem", receipt["field_replacements"])

    def test_sanitize_outbound_packet_covers_all_components(self) -> None:
        session = SanitizerSession()
        packet, receipt = session.sanitize_outbound_packet(
            system_prompt=f"System instructions mentioning {SYNTH_EMAIL}",
            method_guidance=[{"skill_id": "s1", "text": f"Check token {SYNTH_GH_TOKEN}"}],
            envelope={
                "schema": "sensei.manager.product-input/1.0",
                "payload": {"source_excerpt": f"url={SYNTH_CRED_URL} email={SYNTH_EMAIL}"},
            },
            repair_diagnostics=[{"code": "err", "reason": f"Failed for {SYNTH_EMAIL}"}],
            call_path="planner.product",
        )

        self.assertEqual(
            receipt["covered_components"],
            ["system_prompt", "envelope", "method_guidance", "repair_diagnostics"],
        )
        self.assertIn("<REDACTED_EMAIL_1>", packet["system_prompt"])
        self.assertIn("<REDACTED_EMAIL_1>", packet["envelope"]["payload"]["source_excerpt"])
        self.assertIn("<REDACTED_EMAIL_1>", packet["repair_diagnostics"][0]["reason"])
        self.assertIn("<REDACTED_API_KEY_1>", packet["method_guidance"][0]["text"])
        blob = json.dumps(packet) + json.dumps(receipt)
        self.assertNotIn(SYNTH_EMAIL, blob)
        self.assertNotIn(SYNTH_GH_TOKEN, blob)
        self.assertNotIn("s3cr3tPass99", blob)

    def test_fail_closed_when_backend_missing_or_fails(self) -> None:
        with self.assertRaises(Refusal) as ctx1:
            unavailable_sanitizer_session().sanitize_payload(
                {"text": SYNTH_EMAIL},
                call_path="planner.product",
            )
        self.assertEqual(ctx1.exception.code, "sanitization_unavailable")
        self.assertEqual(ctx1.exception.exit_code, 3)

        failing = SanitizerSession(backend=FailingBackend())
        with self.assertRaises(Refusal) as ctx2:
            failing.sanitize_outbound_packet(
                system_prompt="sys",
                method_guidance=None,
                envelope={"payload": {"text": SYNTH_EMAIL}},
                call_path="planner.product",
            )
        self.assertEqual(ctx2.exception.code, "sanitization_unavailable")
        self.assertEqual(ctx2.exception.exit_code, 3)
        self.assertNotIn(SYNTH_EMAIL, ctx2.exception.message)

    def test_custom_backend_hook_preserves_placeholders(self) -> None:
        session = SanitizerSession(backend=CustomBackend())
        sanitized, receipt = session.sanitize_payload(
            {"a": "Track INTERNAL_CODENAME_42", "b": "Verify INTERNAL_CODENAME_42"},
            call_path="planner.architect",
        )
        self.assertEqual(sanitized["a"], "Track <REDACTED_FIELD_1>")
        self.assertEqual(sanitized["b"], "Verify <REDACTED_FIELD_1>")
        self.assertEqual(receipt["replacement_count"], 2)
        self.assertEqual(receipt["distinct_placeholder_count"], 1)

    def test_non_luhn_digits_not_falsely_redacted_as_card(self) -> None:
        session = SanitizerSession()
        payload = {"commit_ish": "1234567890123456"}  # Fails Luhn check
        sanitized, receipt = session.sanitize_payload(payload, call_path="planner.product")
        self.assertEqual(sanitized["commit_ish"], "1234567890123456")
        self.assertEqual(receipt["status"], "clean")

    def test_safe_assignment_placeholders_not_redacted(self) -> None:
        session = SanitizerSession()
        payload = {"doc": "password=required token=$API_TOKEN secret=<unset>"}
        sanitized, receipt = session.sanitize_payload(payload, call_path="planner.product")
        self.assertEqual(sanitized["doc"], payload["doc"])
        self.assertEqual(receipt["status"], "clean")

    def test_dict_keys_are_sanitized(self) -> None:
        session = SanitizerSession()
        payload = {SYNTH_EMAIL: "active", f"owner:{SYNTH_GH_TOKEN}": "note"}
        sanitized, receipt = session.sanitize_payload(payload, call_path="planner.product")
        self.assertEqual(receipt["status"], "sanitized")
        blob = json.dumps(sanitized) + json.dumps(receipt)
        self.assertNotIn(SYNTH_EMAIL, blob)
        self.assertNotIn(SYNTH_GH_TOKEN, blob)
        self.assertIn("<REDACTED_EMAIL_1>", sanitized)
        self.assertEqual(sanitized["<REDACTED_EMAIL_1>"], "active")

    def test_bytes_and_unsupported_types_fail_closed(self) -> None:
        session = SanitizerSession()
        for bad in (
            {"blob": b"secret=" + SYNTH_OPENAI_KEY.encode()},
            {"buf": bytearray(b"hello")},
            {"mv": memoryview(b"hello")},
            {"obj": object()},
            {123: "non-string-key"},
        ):
            with self.assertRaises(Refusal) as ctx:
                session.sanitize_payload(bad, call_path="planner.product")
            self.assertEqual(ctx.exception.code, "sanitization_unavailable")
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_set_elements_are_sanitized(self) -> None:
        session = SanitizerSession()
        sanitized, receipt = session.sanitize_payload({"emails": {SYNTH_EMAIL}}, call_path="planner.product")
        self.assertEqual(receipt["status"], "sanitized")
        self.assertEqual(sanitized["emails"], ["<REDACTED_EMAIL_1>"])


if __name__ == "__main__":
    unittest.main()
