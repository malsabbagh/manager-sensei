# Local model-input projection

Tracked by [Manager #121](https://github.com/malsabbagh/manager-sensei/issues/121).

Manager's built-in deterministic, alternate-draft, and reviewed offline-mapping
planners make no model call and retain the original request identity by
declaring `manages_local_projection = True` on their own class definition.
`build_initiative_plan` projects a copy of the request before giving it to any
custom proposal source (including subclasses that do not explicitly declare
`manages_local_projection = True` on their own class). The original request
remains with the local caller for source identity. A caller can pass one
`LocalSanitizer` instance across related source calls to keep opaque labels
stable for the task. The mapping is memory-only and adds no runtime dependency.

The opt-in three-persona model planner (`Product`, `Architect`, `Tech Lead`)
runs `privacy_sanitizer.SanitizerSession` across every outbound component
(`system_prompt`, `method_guidance`, `envelope`, `repair_diagnostics`) and
composes with `local_sanitizer.LocalSanitizer` on the dynamic outbound fields
(`envelope["payload"]` and `repair_diagnostics`) at `planner_transport.py`,
preserving static role prompts and reviewed `method_guidance` observation
matching.

Field-name sensitive-key removal applies to dict keys traversed by
`project(dict)` (including nested dicts/lists); top-level callers that pass a
plain string without `field_name` rely on value-level recognizers and ambiguity
removal. Strings that fail UTF-8 encoding (for example unpaired surrogates)
are replaced with the removal placeholder.

This module does not qualify Code or Review native subprocesses invoked by
Manager; their provider-visible workspace and exact remote request boundaries
require separate verification. Detected values are replaced with task-local
HMAC labels, and ambiguous sensitive fields are removed. The bounded
recognizers can miss unknown formats, so receipt and log projections must be
tested for each route. The comparative synthetic evaluation is recorded in
ReviewSensei's `docs/privacy-library-evaluation.md`.
