# Local Privacy Sanitization (`sanitize-and-continue`)

Every outbound LLM-facing request in ManagerSensei passes through a local,
offline sanitize-and-continue step before transmission. Sanitization runs **per
outbound call** (including retries and targeted repairs), never as a one-time
intake pass alone.

Implemented in [manager_sensei/privacy_sanitizer.py](../manager_sensei/privacy_sanitizer.py)
for [Manager #121](https://github.com/malsabbagh/manager-sensei/issues/121).

## Covered Call Paths and Components

All model-bound planning call paths run through `SanitizerSession`:

- Product Manager stage (`planner.product`)
- Architect stage (`planner.architect`)
- Technical Lead stage (`planner.tech_lead`)
- Targeted repair / re-call attempts for any stage
- Any future outbound model call path wired through `SanitizerSession`

`sanitize_outbound_packet(...)` covers every outbound component in one
task-scoped session:

- `system_prompt` (persona instructions)
- `method_guidance` (selected AGENTS / qualified skill text)
- `envelope` (projected stage input payload, including pinned source excerpts)
- `repair_diagnostics` (bounded field-level retry diagnostics)

Raw local artifacts remain separate and untouched; `SanitizerSession` returns
deep-copied sanitized structures.

## Covered Data Categories

- **Secrets and credentials:** API keys/tokens (`sk-...`, `ghp_...`, `gho_...`,
  `github_pat_...`, `AKIA...`, `AIza...`, `xox...`), Bearer tokens, JWTs,
  PEM private key blocks, URLs with embedded credentials, inline `key=value` /
  `key: value` secret assignments.
- **Personal data:** email addresses, phone numbers, US SSNs, Luhn-validated
  credit card numbers.
- **Whole-field replacement:** sensitive field keys (for example `password`,
  `api_key`, `secret`, `access_token`, `private_key`, `credential`,
  `authorization`, `cookie`, `ssn`, `tax_id`, `raw_secret_blob`) and unclosed
  or un-isolatable private-key blocks are replaced as a whole with an opaque
  placeholder (`<REDACTED_FIELD_N>`).

## Placeholder Semantics and Non-Leakage

- Repeated identical sensitive values within a task receive the **same** opaque
  placeholder (for example `<REDACTED_EMAIL_1>`) across fields, outbound
  components, and sequential stages so relationships remain usable.
- The original-to-placeholder map lives strictly in memory inside
  `SanitizerSession` and is never serialized, returned in receipts, or logged
  (including `__repr__`).
- Exported sanitizer receipts contain only non-sensitive metadata:
  `sanitizer_version`, `policy`, `mode`, `call_path`, `status`
  (`"clean"` or `"sanitized"`), `covered_components`, `categories_checked`,
  `category_counts`, `replacement_count`, `distinct_placeholder_count`,
  `field_replacements`, and `limitations`.

## Policy: Sanitize, Continue, and Fail Closed

- **Continue by default:** detecting sensitive values replaces them and sets
  `status = "sanitized"`; it does **not** introduce a review hold.
- **Fail closed:** if the sanitizer backend is missing, invalid, or raises an
  unexpected error — or if a payload contains non-string mapping keys,
  `bytes`/`bytearray`/`memoryview`, or unsupported object types —
  `SanitizerSession` raises `Refusal("sanitization_unavailable", ..., exit_code=3)`.
  Original unsanitized text is **never** sent as a fallback.
- **Mapping keys and shape:** string mapping keys are sanitized alongside
  values; `set`/`frozenset` elements are sanitized into sorted lists. When
  whole-field replacement replaces a nested dict or list value under a
  sensitive key, the sanitized value becomes an opaque placeholder string.
- **Standalone / zero external dependency:** the default backend
  (`LocalRegexSanitizerBackend`) uses only the Python standard library and makes
  no network calls.

## Daybreak Coordination and Library Qualification

`SanitizerSession` accepts any local backend implementing the `SanitizerBackend`
protocol (`sanitize_text(text, *, field_path, allocate_placeholder) -> (str, list[dict])`).
This provides a clean integration seam for coordinated Daybreak local security
tooling without duplicating or bypassing independent restrictions.

## Limitations and False Positives

Pattern-based local sanitization is best-effort and does **not** claim perfect
detection. Custom proprietary token formats, encoded/obfuscated secrets, free-form
personal data (names, street addresses), and unusual phone formats may not be
detected. Conversely, synthetic test strings matching email/key patterns or
Luhn-valid numeric IDs may trigger false positives. External scanner candidates
(such as Presidio, detect-secrets, and Gitleaks) require separate evaluation
and qualification before adoption as runtime dependencies.
