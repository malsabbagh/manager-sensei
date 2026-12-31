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

## Require an additional local privacy backend

[Manager #172](https://github.com/malsabbagh/manager-sensei/issues/172) adds the
in-process `manager_sensei.outbound_privacy.outbound_privacy` context manager.
Use it once per logical planning or rehearsal task. Standalone commands use
Manager's built-in filters. The host supplies the optional implementation
explicitly through these two interfaces:

- A context manager factory yielding an object with
  `sanitize(packet, *, native_action="continue")`. Configure the selected
  policy when constructing that session.
- A verifier with `require_clean(packet, *, policy=None, native_action="continue")`
  that returns `None` on success and raises on refusal.

```python
from manager_sensei.cli import main
from manager_sensei.outbound_privacy import outbound_privacy

with outbound_privacy(
    make_local_session,
    require_clean=verify_local_packet,
    policy_sha256=bound_policy_sha256,
    policy=bound_policy,
    check_access=check_current_grant,
):
    exit_code = main(["initiative", "plan", "--proposal-source", "model",
                      "--input", "request.json", "--planner-config", "planner.json"])
```

The host supplies a stable SHA-256 identity for the effective policy and its
backend configuration. `check_current_grant(destination, paths)` must return
`True` only while that identity and the grant are current. Destination is the
exact provider URL, `native:gemini-cli`, or a `manager:…` channel for local
outputs and pinned evidence. Paths is a tuple of pinned evidence paths for
that send, or an empty tuple. The host verifies any external file identity or
access when granting inline evidence. Manager sends the bounded inline
projection and does not fetch attachments.

Start new standalone jobs outside the context to disable composition. Resume
an opted-in planner with the same policy identity and current grant. Manager
binds the policy identity in the workflow fingerprint and saved stage records.
Projection treats unowned placeholder text as opaque input and reissues it
with a task-local alias. Verification requires exact ownership by the current
live scope, including for aliases in JSON keys or embedded in text. Alias
mappings are never persisted. Closing the scope retires those aliases, so a
fresh scope holds replay of any artifact that still contains one. The
original settled attempt and its evidence remain available for native inspection.

| Manager boundary | Treatment with the additional policy |
| --- | --- |
| Planner personas, owner clarifications, imported intake, replans and targeted repairs over OpenAI-compatible or Ollama HTTP | Native projection first. The adapter screens the closed request and checks the exact budgeted bytes and live grant again before dispatch. The adapter uses HTTPS for remote hosts and permits HTTP for loopback. |
| Manager rehearsal coder | Uses the same HTTP verification on each initial or rework request. Manager checks the returned content and decoded candidate files separately. |
| Native Gemini CLI | Offline process coverage checks argv, stdin, generated workspace contents and the executable. The production Gemini route remains subject to its existing admission hold. |
| Native Codex, Muse, rehearsal Review child and arbitrary proposal or transport extensions | Required composition refuses these routes when Manager cannot verify all provider-visible inputs. |
| Provider results, saved planner stages, Manager CLI output, initiative Markdown and workspace artifacts | Verify before sharing. A refusal preserves authoritative bytes and withholds the affected output. Byte-identical SQLite archives are opaque to the policy and are refused inside the scope. |

Native validation, approval requirements and usage limits still apply.
Configuration errors, unknown filter state, unsupported channels and
post-filter changes result in a local refusal. A host denial during projection
stops before Manager charges an attempt. The fixed diagnostic covers both
policy denials and projection failures. Receipts expose bounded counters and
digests. Authentication material is carried in the selected transport's
credential channel.
Manager preserves original private evidence for local verification. If a
workspace operation would export a private original, use the private view
or supply an approved clean input for a new run.

The outbound check covers Manager-owned request data and export boundaries.
Peer execution has its own authority and provider contract. Public tests use
an original offline backend, fake HTTP and a synthetic process. Installed
backend parity, live native provider context exclusion and additional peer
boundaries require separate qualification.
