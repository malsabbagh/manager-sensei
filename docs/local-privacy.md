# Local model-input projection

Tracked by [Manager #121](https://github.com/malsabbagh/manager-sensei/issues/121).

Manager's built-in initiative planners and stage coordinator are deterministic
and do not call a model. `build_initiative_plan` projects a copy of the request
before giving it to a custom proposal source. The original request remains with
the local caller for source identity. A caller can pass one `LocalSanitizer`
instance across related source calls to keep opaque labels stable for the task.
The mapping is memory-only and the implementation adds no runtime dependency.

This does not qualify Code or Review native subprocesses invoked by Manager.
Their own provider-visible workspace and exact remote request boundaries need
separate verification. Future PM, Architect and Tech Lead model stages must use
the same projection at their actual transport boundary before being enabled.
Detected values are replaced; an ambiguous sensitive field is removed. The
bounded recognizers can miss unknown formats, so receipt and log projections
must be tested for each future route. The comparative synthetic evaluation is
recorded in ReviewSensei's `docs/privacy-library-evaluation.md`.
