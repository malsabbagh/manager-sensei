"""Closed local contracts and a single transactional workflow journal.

The journal owns reservations, intent and retained evidence. Fixed native CLI
adapters and operator handoffs share the same revision and budget fence.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

MAX_BYTES = 1024 * 1024
MAX_ARTIFACTS = 16
ROLES = {"manager", "code", "review", "qa"}
STATES = {"proposed", "awaiting_approval", "ready", "running", "blocked",
          "needs_decision", "passed", "failed", "cancelled"}
CAPABILITIES = {"qualify_route", "propose_patch", "review_candidate", "verify_candidate", "prove_continuity"}
NATIVE_EVIDENCE = {
    "qa": {"native_receipt", "qa_export", "qa_gate", "qa_bundle_manifest"},
    "code": {"native_receipt", "candidate_manifest", "patch", "developer_tests", "code_sensei_status",
             "code_sensei_registration", "code_sensei_events"},
    "review": {"native_receipt", "assessment"},
    "manager": {"resume_receipt"},
}
TYPED_REVIEW_PROFILE = "cli:review-sensei:typed-v1:fixture"
KEYED_CODE_PROFILE = "cli:code-sensei:keyed-typed:fixture"
MUSE_CODE_PROFILE = "cli:code-sensei:muse-receipt"
MUSE_CODE_CRITERION = "implementation_provenance"
MUSE_CODE_EVIDENCE = frozenset({"native_receipt", "candidate_manifest", "patch"})


def native_required_evidence(role, profile):
    if role == "code" and profile == KEYED_CODE_PROFILE:
        return {"native_receipt", "code_freeze", "patch", "candidate_manifest", "developer_tests"}
    if role == "code" and profile == MUSE_CODE_PROFILE:
        return MUSE_CODE_EVIDENCE
    if role == "review" and profile == TYPED_REVIEW_PROFILE:
        return NATIVE_EVIDENCE[role] | {"typed_evidence"}
    return NATIVE_EVIDENCE[role]


RETIRED_CODE_EVIDENCE = frozenset({"taskalong_status", "taskalong_registration", "taskalong_events"})
EFFECTS = {"read_source", "workspace_write", "local_test"}
HEX = re.compile(r"[0-9a-f]{64}\Z")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


class Refusal(Exception):
    def __init__(self, code, message, exit_code=2):
        self.code, self.message, self.exit_code = code, message, exit_code
        super().__init__(message)


class ReviewWithheld(Refusal):
    """Manager rejected final typed authority before starting the review."""


def require(condition, code, message, exit_code=2):
    if not condition:
        raise Refusal(code, message, exit_code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def sha(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate_key", "Duplicate JSON keys are refused.")
        result[key] = value
    return result


def load_bytes(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, "input_too_large", "Input exceeds the 1 MiB local transport bound.")
    return raw


def load(path):
    return parse(load_bytes(path))


def parse(raw):
    require(len(raw) <= MAX_BYTES, "input_too_large", "Input exceeds the 1 MiB local transport bound.")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite")))
    except (ValueError, UnicodeError) as exc:
        raise Refusal("invalid_json", "Input must be finite UTF-8 JSON.") from exc


def closed(value, fields, where):
    require(type(value) is dict and set(value) == set(fields), "invalid_contract",
            f"{where} requires exactly: {', '.join(fields)}.")


def require_typed_capture_fields(value, *, persisted):
    """Check field presence only. The journal checks hashes, bytes, exit type
    and event revision. Only the writer adds the revision to the observation.
    """
    observed = ("exit_code", "result", "outcome", "typed")
    checkpoint = (*observed, "revision")
    # The original hold reason contributes to the idempotency key. Preserve
    # it across first observation and replay, including older held journals.
    require(type(value) is dict and set(value) == set(checkpoint if persisted else observed),
            "invalid_capture", f"typed Review terminal capture requires exactly: {', '.join(checkpoint)}.", 3)


def string(value, where):
    require(type(value) is str and bool(value.strip()), "invalid_contract", f"{where} must be nonempty text.")


def ident(value, where):
    require(type(value) is str and bool(ID.fullmatch(value)), "invalid_identifier", f"Invalid {where}.")


def strings(value, where, *, empty=False):
    require(type(value) is list and (empty or len(value) > 0), "invalid_contract", f"{where} must be a list.")
    for item in value:
        string(item, where)
    require(len(value) == len(set(value)), "invalid_contract", f"{where} contains duplicates.")


def positive_or_unresolved(value, where):
    require(value is None or type(value) is int and value > 0,
            "invalid_budget", f"{where} must be positive or null (unresolved).")


def path_scope(value):
    require(type(value) is str and value and not value.startswith("/") and "\\" not in value,
            "invalid_scope", "Write scopes must be literal relative POSIX paths.")
    parts = value.rstrip("/").split("/")
    require(all(p and p not in {".", "..", ".git", ".agents", ".codex", ".aws", ".ssh", ".env"} for p in parts),
            "invalid_scope", "Unsafe write scope.")
    return PurePosixPath(value)


def behavior_digest(plan):
    # Source, graph, criteria, budgets, capabilities and routes all invalidate approvals.
    return sha({key: value for key, value in plan.items() if key != "approvals"})


def validate_candidate(candidate, source):
    closed(candidate, ["schema", "repository", "base_commit", "commit", "tree", "diff_sha256",
                       "dirty", "untracked_sha256", "fixture_sha256", "environment_sha256"], "candidate")
    require(candidate["schema"] == "sensei.candidate/1.0", "unsupported_schema", "Unsupported candidate schema.")
    require(candidate["repository"] == source["repository"] and candidate["base_commit"] == source["base_commit"],
            "identity_mismatch", "Candidate source differs from the approved source.", 3)
    for key in ("commit", "tree"):
        require(type(candidate[key]) is str and bool(COMMIT.fullmatch(candidate[key])), "invalid_candidate", "Candidate needs immutable commit and tree identities.")
    for key in ("diff_sha256", "untracked_sha256", "fixture_sha256", "environment_sha256"):
        require(type(candidate[key]) is str and bool(HEX.fullmatch(candidate[key])), "invalid_candidate", "Candidate needs content/environment SHA-256 identities.")
    require(type(candidate["dirty"]) is bool, "invalid_candidate", "Candidate must declare dirty state.")
    return candidate


def validate_receipt(receipt):
    closed(receipt, ["schema", "workflow_id", "task_id", "handoff_operation_id", "component_run_ref", "state",
                     "candidate", "effects", "obligations", "criteria", "artifacts", "reason"], "receipt")
    require(receipt["schema"] == "sensei.manager.receipt/1.0", "unsupported_schema", "Unsupported receipt schema.")
    require(type(receipt["state"]) is str and receipt["state"] in {"passed", "failed", "blocked", "needs_decision", "cancelled"}, "invalid_state", "Invalid terminal/blocked state.")
    require(type(receipt["effects"]) is str and receipt["effects"] in {"confirmed", "not_sent", "unknown"}, "invalid_effects", "Record effect certainty separately.")
    strings(receipt["obligations"], "obligations", empty=True)
    string(receipt["component_run_ref"], "component run reference"); string(receipt["reason"], "reason")
    require(type(receipt["criteria"]) is dict and type(receipt["artifacts"]) is list
            and len(receipt["artifacts"]) <= MAX_ARTIFACTS, "invalid_receipt", "Criteria and at most 16 artifacts are required.")
    for artifact in receipt["artifacts"]:
        closed(artifact, ["kind", "path", "sha256", "bytes", "media_type", "producer", "created_at"], "artifact")
        for key in ("kind", "path", "media_type", "producer", "created_at"): string(artifact[key], key)
        require(type(artifact["bytes"]) is int and 0 <= artifact["bytes"] <= MAX_BYTES, "invalid_artifact", "Artifact size must be 0–1 MiB.")
        require(type(artifact["sha256"]) is str and bool(HEX.fullmatch(artifact["sha256"])), "invalid_artifact", "Artifact needs a SHA-256.")


def stored_receipt(raw):
    require(type(raw) is str, "invalid_receipt", "Expected a retained JSON receipt.")
    receipt = parse(raw.encode("utf-8"))
    validate_receipt(receipt)
    return receipt


def replay_receipt(row, *, native):
    """Keep invalid completed work on hold, never turn it into a new dispatch."""
    if row["receipt"] is None:
        return None
    try:
        receipt = stored_receipt(row["receipt"])
        if native:
            ident(receipt["handoff_operation_id"], "retained operation ID")
        return receipt
    except (Refusal, RecursionError):
        if native and row["state"] == "passed":
            return None
        raise


def native_details(intent):
    """Check the dispatch projection before exposing its component identity."""
    if (type(intent) is not dict or intent.get("dispatch") != "intent_committed"
            or not all(type(intent.get(k)) is str for k in ("operation_id", "attempt_id", "task_id"))):
        return None
    native = intent.get("native")
    if (type(native) is not dict or type(native.get("settings")) is not dict
            or not all(type(native.get(k)) is str for k in ("component", "run_ref"))
            or type(native.get("tool")) is not dict or type(native["tool"].get("sha256")) is not str
            or not HEX.fullmatch(native["tool"]["sha256"])):
        return None
    return native


def qa_manifest_entries(manifest):
    entries = manifest.get("artifacts") if isinstance(manifest, dict) else None
    require(type(entries) is list and 2 <= len(entries) <= 66, "artifact_integrity",
            "The QA manifest needs a bounded artifact inventory.", 3)
    for item in entries:
        require(type(item) is dict and set(item) == {"path", "sha256", "size"}
                and type(item["path"]) is str and type(item["sha256"]) is str and HEX.fullmatch(item["sha256"])
                and type(item["size"]) is int and 0 <= item["size"] <= MAX_BYTES,
                "artifact_integrity", "Invalid QA manifest artifact.", 3)
    return entries


def validate(plan):
    closed(plan, ["schema", "workflow_id", "behavior", "source", "limits", "routes", "approvals", "tasks"], "plan")
    require(plan["schema"] == "sensei.manager.plan/1.0", "unsupported_schema", "Unsupported plan schema.")
    ident(plan["workflow_id"], "workflow ID")
    b = plan["behavior"]
    closed(b, ["goal", "examples", "acceptance", "non_goals", "decision_owner"], "behavior")
    string(b["goal"], "goal"); string(b["decision_owner"], "decision owner")
    strings(b["examples"], "examples"); strings(b["non_goals"], "non-goals")
    require(type(b["acceptance"]) is dict and bool(b["acceptance"]), "invalid_contract", "Acceptance criteria are required.")
    for key, value in b["acceptance"].items():
        ident(key, "criterion ID"); string(value, "criterion")
    closed(plan["source"], ["repository", "base_commit"], "source")
    string(plan["source"]["repository"], "repository")
    require(type(plan["source"]["base_commit"]) is str and bool(COMMIT.fullmatch(plan["source"]["base_commit"])),
            "invalid_source", "An immutable base commit is required.")
    closed(plan["limits"], ["max_handoffs", "repair_limit"], "limits")
    positive_or_unresolved(plan["limits"]["max_handoffs"], "max_handoffs")
    require(plan["limits"]["repair_limit"] is None or type(plan["limits"]["repair_limit"]) is int
            and plan["limits"]["repair_limit"] == 0, "repair_unsupported",
            "Bootstrap supports repair_limit=0 or null; repairs require a separately reviewed plan.", 3)
    require(type(plan["routes"]) is dict and set(plan["routes"]) == ROLES, "invalid_contract", "Each role needs an explicit route.")
    for route in plan["routes"].values():
        closed(route, ["profile_ref", "available", "capabilities", "reason"], "route")
        string(route["profile_ref"], "profile reference")
        require(type(route["available"]) is bool, "invalid_contract", "Route availability must be boolean.")
        strings(route["capabilities"], "route capabilities", empty=True)
        string(route["reason"], "route observation")
    closed(plan["approvals"], ["behavior", "implementation"], "approvals")
    for approval in plan["approvals"].values():
        if approval is not None:
            closed(approval, ["digest", "authority_ref"], "approval")
            string(approval["authority_ref"], "existing authority reference")
            require(approval["digest"] == behavior_digest(plan), "stale_approval", "Approval does not bind this exact plan.", 3)
    tasks = plan["tasks"]
    require(type(tasks) is list and 1 <= len(tasks) <= 32, "invalid_graph", "A static graph of 1–32 tasks is required.")
    by_id = {}
    for task in tasks:
        closed(task, ["task_id", "outcome", "role", "dependencies", "inputs", "acceptance", "permitted_effects",
                      "write_paths", "max_attempts", "required_capabilities", "required_evidence", "mandatory"], "task")
        ident(task["task_id"], "task ID")
        require(task["task_id"] not in by_id, "invalid_graph", "Task IDs must be unique.")
        by_id[task["task_id"]] = task
        string(task["outcome"], "task outcome")
        require(type(task["role"]) is str and task["role"] in ROLES, "invalid_role", "Unknown role.")
        require(type(task["mandatory"]) is bool, "invalid_contract", "mandatory must be boolean.")
        for field in ("dependencies", "inputs", "acceptance", "permitted_effects", "write_paths", "required_capabilities", "required_evidence"):
            strings(task[field], field, empty=field in {"dependencies", "write_paths"})
        require(set(task["acceptance"]) <= set(b["acceptance"]), "unknown_criterion", "Task names an unknown criterion.")
        require(set(task["permitted_effects"]) <= EFFECTS, "unsupported_effect", "Only local bootstrap effects are supported.", 3)
        require(set(task["required_capabilities"]) <= CAPABILITIES, "unsupported_capability", "Unknown required capability.", 3)
        positive_or_unresolved(task["max_attempts"], "max_attempts")
        for path in task["write_paths"]: path_scope(path)
        require(not task["write_paths"] or "workspace_write" in task["permitted_effects"], "invalid_scope", "Write paths require workspace_write.")
        require(task["role"] == "code" or not task["write_paths"], "conflicting_writer", "Only Code may own mutable source scope.", 3)
        if task["role"] == "code":
            require({"native_receipt", "candidate_manifest"} <= set(task["required_evidence"]),
                    "missing_evidence_contract", "Code requires its native receipt and exact candidate manifest.")
    seen, active = set(), set()
    def visit(task_id):
        require(task_id in by_id, "missing_dependency", f"Unknown dependency: {task_id}.")
        require(task_id not in active, "dependency_cycle", "Task dependencies contain a cycle.")
        if task_id in seen: return
        active.add(task_id)
        for dependency in by_id[task_id]["dependencies"]: visit(dependency)
        active.remove(task_id); seen.add(task_id)
    for task_id in by_id: visit(task_id)
    writers = [(t["task_id"], path_scope(p)) for t in tasks for p in t["write_paths"]]
    for index, (owner, path) in enumerate(writers):
        for other, target in writers[index + 1:]:
            require(owner == other or not (path == target or path in target.parents or target in path.parents),
                    "conflicting_writer", "One integration owner is required per overlapping write scope.", 3)
    for task in tasks:
        if task["role"] in {"review", "qa"} and any(by_id[d]["role"] == "code" for d in task["dependencies"]):
            require(task["inputs"].count("candidate") == 1, "candidate_required", "Post-Code review/QA must consume candidate.")
    require(any(t["mandatory"] and t["role"] == "code" for t in tasks)
            and any(t["mandatory"] and t["role"] == "review" and "candidate" in t["inputs"] for t in tasks)
            and any(t["mandatory"] and t["role"] == "qa" and "candidate" in t["inputs"] for t in tasks),
            "missing_independent_gate", "Mandatory candidate Review and QA tasks are required.")
    require(set(b["acceptance"]) <= {c for t in tasks if t["mandatory"] for c in t["acceptance"]},
            "uncovered_criterion", "Every behavior criterion needs a mandatory task.")
    return plan


def interview(plan):
    validate(plan)
    unresolved = []
    for kind, value in plan["approvals"].items():
        if value is None: unresolved.append({"field": f"approvals.{kind}", "question": f"Record existing {kind} authority for digest {behavior_digest(plan)}."})
    for field, value in plan["limits"].items():
        if value is None: unresolved.append({"field": f"limits.{field}", "question": f"Resolve {field}; no allowance is assumed."})
    for task in plan["tasks"]:
        if task["max_attempts"] is None: unresolved.append({"field": f"{task['task_id']}.max_attempts", "question": "Resolve the task attempt ceiling."})
        if task["role"] == "code" and not task["write_paths"]:
            unresolved.append({"field": f"{task['task_id']}.write_paths", "question": "Qualify the failure, then bind the smallest required write scope before implementation."})
    return {"behavior_digest": behavior_digest(plan), "unresolved": unresolved,
            "unavailable_routes": [role for role, route in plan["routes"].items() if not route["available"]]}


def _require_current_native_code_route(plan):
    require(plan["routes"]["code"]["profile_ref"] != "cli:taskalong",
            "retired_native_code_route",
            "This TaskAlong native plan cannot use the Code Sensei runtime. Preserve the journal and run data. "
            "Use events or export-artifact to inspect retained history without changing the journal. "
            "Use the exact original Manager and TaskAlong versions for status and reconciliation. Do not redispatch.",
            3)


def _require_current_code_artifacts(artifacts, role, *, native):
    # Both incoming and stored receipts pass validate_receipt before this check.
    # Only the native Code adapter owns these labels.
    if native and role == "code":
        require(
            not any(a["kind"] in RETIRED_CODE_EVIDENCE for a in artifacts),
            "retired_artifact_kind",
            "Retired pre-release Code artifact kinds are unsupported. Preserve the original journal "
            "and use its originating Manager and TaskAlong versions for reconciliation.",
            3,
        )


def validate_native_plan(plan):
    validate(plan)
    _require_current_native_code_route(plan)
    profiles = {"qa": {"cli:qa-sensei"}, "code": {"cli:code-sensei", MUSE_CODE_PROFILE, KEYED_CODE_PROFILE},
                "review": {"cli:review-sensei:fixture", "cli:review-sensei:local-ollama",
                           "cli:review-sensei:deep-verification", TYPED_REVIEW_PROFILE},
                "manager": {"cli:manager-sensei"}}
    require(all(plan["routes"][role]["profile_ref"] in allowed for role, allowed in profiles.items()),
            "unsupported_adapter", "Native journals require an explicit fixed CLI route for every role.", 3)
    stages = {"qualify_route": ("qa", "baseline", set()), "propose_patch": ("code", "baseline", {"qualify_route"}),
              "review_candidate": ("review", "candidate", {"propose_patch"}),
              "verify_candidate": ("qa", "candidate", {"propose_patch"}),
              "prove_continuity": ("manager", "candidate", {"review_candidate", "verify_candidate"})}
    tasks = plan["tasks"]
    require(len(tasks) == len(stages) and all(t["mandatory"] and len(t["required_capabilities"]) == 1 for t in tasks),
            "unsupported_native_plan", "The native pilot requires five mandatory stages.", 3)
    by_stage = {t["required_capabilities"][0]: t for t in tasks}
    require(by_stage.keys() == stages.keys(), "unsupported_native_plan", "Missing a fixed native stage.", 3)
    for stage, (role, subject, dependencies) in stages.items():
        task = by_stage[stage]
        require(task["role"] == role and subject in task["inputs"] and not {"candidate", "baseline"} <= set(task["inputs"])
                and set(task["dependencies"]) == {by_stage[d]["task_id"] for d in dependencies},
                "unsupported_native_plan", "Native stages must follow the fixed baseline and candidate dependencies.", 3)
    if plan["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE:
        inputs = by_stage["propose_patch"]["inputs"]
        pins = [s.removeprefix("code-admission:") for s in inputs if s.startswith("code-admission:")]
        require(len(pins) == 1 and HEX.fullmatch(pins[0])
                and plan["routes"]["review"]["profile_ref"] == TYPED_REVIEW_PROFILE,
                "unsupported_native_plan", "Keyed Code needs one approved admission and the typed fixture reviewer.", 3)
    if plan["routes"]["code"]["profile_ref"] == MUSE_CODE_PROFILE:
        require(by_stage["propose_patch"]["acceptance"] == [MUSE_CODE_CRITERION]
                and MUSE_CODE_CRITERION in plan["behavior"]["acceptance"],
                "unsupported_native_plan", "The Muse route verifies implementation provenance only.", 3)
    product = set(by_stage["verify_candidate"]["acceptance"])
    muse = plan["routes"]["code"]["profile_ref"] == MUSE_CODE_PROFILE
    excluded = {"continuity", MUSE_CODE_CRITERION} if muse else {"continuity"}
    require(product == set(plan["behavior"]["acceptance"]) - excluded
            and (muse or set(by_stage["propose_patch"]["acceptance"]) == product),
            "unsupported_native_plan", "Native stages must preserve all declared product criteria.", 3)
    require("continuity" not in product and set(by_stage["qualify_route"]["acceptance"]) == product
            and set(by_stage["review_candidate"]["acceptance"]) == product
            and by_stage["prove_continuity"]["acceptance"] == ["continuity"],
            "unsupported_native_plan", "Both QA stages and independent Review require the same product criteria. Continuity proves its own criterion.", 3)
    return plan


class Journal:
    """SQLite transactions serialize writers and atomically retain events/receipts."""
    def __init__(self, path, *, create=False):
        path = Path(path).resolve()
        self.path = path
        if not create: require(path.is_file(), "workflow_missing", "Initialize a workflow first.")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.create_function("manager_native_v1", 0, lambda: 1)
        if self._workflow_table() == "workflow" and create:
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS workflow (id INTEGER PRIMARY KEY CHECK(id=1), plan TEXT NOT NULL, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS task (id TEXT PRIMARY KEY, state TEXT NOT NULL, attempts INTEGER NOT NULL, active_operation TEXT, receipt TEXT);
                CREATE TABLE IF NOT EXISTS operation (id TEXT PRIMARY KEY, payload_digest TEXT NOT NULL, result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS event (seq INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, timestamp TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS artifact (sha256 TEXT PRIMARY KEY, content BLOB NOT NULL);
                CREATE TRIGGER IF NOT EXISTS event_no_update BEFORE UPDATE ON event BEGIN SELECT RAISE(ABORT, 'append-only'); END;
                CREATE TRIGGER IF NOT EXISTS event_no_delete BEFORE DELETE ON event BEGIN SELECT RAISE(ABORT, 'append-only'); END;
            ''')

    def close(self): self.db.close()

    def _workflow_table(self):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        require(version in (0, 1), "unsupported_journal", "Unsupported journal version. Use its originating Manager release.", 3)
        return "native_workflow" if version == 1 else "workflow"

    def _workflow(self):
        row = self.db.execute(f"SELECT * FROM {self._workflow_table()} WHERE id=1").fetchone()
        require(row is not None, "workflow_missing", "Initialize a workflow first.")
        return json.loads(row["plan"]), row["revision"]

    @contextmanager
    def _read_transaction(self):
        self.db.execute("BEGIN")
        try:
            yield
        finally:
            # End this snapshot without persisting any incidental write.
            self.db.rollback()

    @contextmanager
    def _write_transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _mutate_locked(self, operation_id, payload, expected_revision, action):
        ident(operation_id, "operation ID")
        require(type(expected_revision) is int and expected_revision >= 0, "invalid_revision", "Revision must be nonnegative.")
        table = self._workflow_table()
        # An exact retry reads only the committed result. It never runs action(),
        # so a replayed dispatch intent cannot grant another launch.
        old = self._operation_row(operation_id)
        if old:
            require(old["payload_digest"] == sha(payload), "operation_conflict", "Operation ID was already used with a different payload.", 3)
            result = self._acknowledgment(operation_id, old, kind=payload["kind"])
            require(result is not None, "operation_evidence_mismatch",
                    "The retained acknowledgment does not match its original event. Preserve the journal.", 3)
            return result
        row = self.db.execute(f"SELECT plan,revision FROM {table} WHERE id=1").fetchone()
        if table == "native_workflow" and row is not None:
            # The originating runtime owns every new operation on a retired plan.
            _require_current_native_code_route(json.loads(row["plan"]))
            # A proposal holds its handoff ID before the dispatch intent
            # exists. No other new command can consume that exact ID.
            # Unrelated IDs proceed, and committed replays returned above.
            if payload["kind"] != "dispatch.v1":
                require(self.db.execute("SELECT 1 FROM task WHERE active_operation=?", (operation_id,)).fetchone() is None,
                        "handoff_conflict", "That operation ID belongs to an active task.", 3)
        revision = row["revision"] if row else 0
        require(revision == expected_revision, "revision_conflict", "Refresh status before changing this workflow.", 3)
        result = action()
        revision += 1
        self.db.execute(f"UPDATE {self._workflow_table()} SET revision=? WHERE id=1", (revision,))
        result["revision"] = revision
        self.db.execute("INSERT INTO operation VALUES(?,?,?)", (operation_id, sha(payload), canonical(result).decode()))
        self.db.execute("INSERT INTO event(operation_id,kind,timestamp,payload) VALUES(?,?,?,?)",
                        (operation_id, payload["kind"], now(), canonical(payload).decode()))
        return result

    def _mutate(self, operation_id, payload, expected_revision, action):
        with self._write_transaction():
            return self._mutate_locked(operation_id, payload, expected_revision, action)

    def init(self, plan, operation_id, expected_revision=0, *, native=False):
        if native:
            validate_native_plan(plan)
        else:
            validate(plan)
        def action():
            require(native or self._workflow_table() == "workflow", "route_mismatch",
                    "An existing native journal requires its original mode.", 3)
            require(self.db.execute(f"SELECT 1 FROM {self._workflow_table()}").fetchone() is None, "workflow_exists", "Workflow already exists.", 3)
            if native:
                # Opt in only on an empty journal, atomically with the original plan.
                # The compatibility view refuses workflow reads/writes by pre-v1 clients.
                self.db.execute("ALTER TABLE workflow RENAME TO native_workflow")
                self.db.execute("CREATE VIEW workflow AS SELECT * FROM native_workflow WHERE manager_native_v1()=1")
                self.db.execute("PRAGMA user_version=1")
            self.db.execute(f"INSERT INTO {self._workflow_table()} VALUES(1,?,0)", (canonical(plan).decode(),))
            for task in plan["tasks"]:
                self.db.execute("INSERT INTO task VALUES(?, 'proposed', 0, NULL, NULL)", (task["task_id"],))
            return {"workflow_id": plan["workflow_id"], "behavior_digest": behavior_digest(plan)}
        created = False
        def tracked_action():
            nonlocal created
            res = action()
            created = True
            return res
        result = self._mutate(operation_id, {"kind": "native_init.v1" if native else "init", "plan": plan}, expected_revision, tracked_action)
        if created:
            from .native_effects import emit_native_event
            emit_native_event(
                "scheduler_admission",
                attempt_id=operation_id,
                stage="workflow:init",
                dedupe_key=f"workflow_v1_init:{operation_id}",
                detail="workflow_v1_init",
            )
        return result

    def _rows(self):
        return {row["id"]: dict(row) for row in self.db.execute("SELECT * FROM task")}

    def _recorded(self, operation_id, revision, kind, **values):
        """Compare a projection with the command committed at its own revision."""
        if type(revision) is not int or not 0 < revision < 2**63:
            return False
        entry = self.db.execute(
            "SELECT e.operation_id,e.kind,e.payload,o.payload_digest FROM event e "
            "JOIN operation o ON o.id=e.operation_id WHERE e.seq=?", (revision,)
        ).fetchone()
        command = {"kind": kind, **values}
        return (entry is not None and (kind == "native_init.v1" or operation_id == entry["operation_id"])
                and entry["kind"] == kind and entry["payload"] == canonical(command).decode()
                and entry["payload_digest"] == sha(command))

    def _check_native_snapshot(self, plan, revision, rows):
        # V1 has no in-place plan amendment. The original approvals, not just
        # the digest of the behavior, are part of the initialization command.
        validate_native_plan(plan)
        count, bound, last = self.db.execute(
            "SELECT COUNT(*),COUNT(o.id),MAX(e.seq) FROM event e LEFT JOIN operation o ON o.id=e.operation_id"
        ).fetchone()
        require(count == bound == last == revision and self._recorded(None, 1, "native_init.v1", plan=plan)
                and set(rows) == {task["task_id"] for task in plan["tasks"]},
                "native_snapshot_mismatch", "The native journal no longer matches its original plan or revision.", 3)

    def _native_pass_matches(self, plan, task, row, receipt, intent, *, frozen=False):
        """A passed projection must still describe the original native task."""
        native = native_details(intent)
        if native is None:
            return False
        try:
            validate_receipt(receipt)
            candidate = validate_candidate(receipt["candidate"], plan["source"])
        except Refusal:
            return False
        profile = plan["routes"][task["role"]]["profile_ref"]
        # A v1 task may only be claimed once. Compare the full task, including
        # purpose and criterion inventory, without treating True as integer 1.
        expected = {"schema": "sensei.manager.handoff/1.0", "workflow_id": plan["workflow_id"],
                    "task_id": task["task_id"], "task": task, "attempt_id": task["task_id"] + ".1",
                    "operation_id": row["active_operation"], "dispatch": "intent_committed",
                    "profile_ref": profile, "source": plan["source"], "behavior_digest": behavior_digest(plan),
                    "candidate": receipt["candidate"] if "candidate" in task["inputs"] else None}
        if (row["attempts"] != 1 or not expected.keys() <= intent.keys()
                or canonical({k: intent[k] for k in expected}) != canonical(expected)):
            return False
        if (native["component"] != profile.split(":")[1]
                or native.get("run_ref") != receipt["component_run_ref"]
                or receipt["workflow_id"] != plan["workflow_id"] or receipt["task_id"] != task["task_id"]
                or receipt["handoff_operation_id"] != row["active_operation"]
                or not self._recorded(row["active_operation"], intent.get("revision"), "dispatch.v1",
                                      task_id=task["task_id"], settings=native.get("settings"))):
            return False
        if frozen:
            # Not a pass. Only this confirmed, pending observation can reserve
            # the two independent checks. They cannot accept Code for it.
            return (profile == KEYED_CODE_PROFILE and receipt["state"] == "blocked"
                    and receipt["effects"] == "confirmed"
                    and receipt["obligations"] == ["awaiting_independent_review"]
                    and receipt["criteria"] == dict.fromkeys(task["acceptance"], "not_run"))
        if (receipt["state"] != "passed" or receipt["effects"] != "confirmed" or receipt["obligations"]
                or set(receipt["criteria"]) != set(task["acceptance"])
                or any(value not in ("passed", "pass") for value in receipt["criteria"].values())):
            return False
        # The QA bundle's own ArtifactRefs use its native producer spelling.
        producers = {"qa-sensei", "qasensei"} if task["role"] == "qa" else {native["component"]}
        refs = receipt["artifacts"]
        if len({ref["kind"] for ref in refs}) != len(refs) or any(ref["producer"] not in producers for ref in refs):
            return False
        if profile == TYPED_REVIEW_PROFILE:
            # Check the same journal-only proof both at settlement and on
            # subsequent gates. Never inspect mutable producer directories.
            from .typed_review import matches
            if not matches(intent, self, receipt):
                return False
        if task["required_capabilities"] == ["qualify_route"]:
            return (candidate["commit"] == plan["source"]["base_commit"] and not candidate["dirty"]
                    and candidate["untracked_sha256"] == sha([])
                    and candidate["diff_sha256"] == hashlib.sha256(b"").hexdigest())
        return True

    def _code_qualification(self, receipt, *, historical=False):
        intent = self.operation(receipt["handoff_operation_id"], kind="dispatch.v1")
        if intent and intent.get("profile_ref") == KEYED_CODE_PROFILE:
            from .keyed_adapter import matches
            return "synthetic" if matches(self, intent, receipt, settled=True) else None
        if intent and intent.get("profile_ref") == MUSE_CODE_PROFILE:
            from .code_adapter import command_result
            from .muse_adapter import GIT_BINDING, PROOF, bound_result, git_binding, receipt_identity
            refs = {kind: [a for a in receipt["artifacts"] if a["kind"] == kind] for kind in MUSE_CODE_EVIDENCE}
            candidate = receipt["candidate"]
            if (any(len(items) != 1 for items in refs.values()) or not isinstance(candidate, dict)
                    or receipt["component_run_ref"] != intent["native"]["run_ref"]):
                return None
            try:
                validate_candidate(candidate, intent["source"])
            except Refusal:
                return None
            manifest_sha = refs["candidate_manifest"][0]["sha256"]
            patch_sha = refs["patch"][0]["sha256"]
            # The model's proposal patch and Git's binary diff differ in format.
            # Bind Git bytes and the original frozen manifest separately from the
            # proposal digest already verified by Code's candidate-receipt CLI.
            if (manifest_sha != intent["native"]["settings"].get("candidate_sha256")
                    or patch_sha != candidate.get("diff_sha256")):
                return None
            native = intent["native"]
            receipt_sha = refs["native_receipt"][0]["sha256"]
            bindings = [a for a in receipt["artifacts"] if a["kind"] == "muse_git_binding"]
            try:
                raw_receipt = self.artifact(receipt_sha)
                msg = command_result(raw_receipt, "candidate-receipt")
                pin = native.get("verified_code_receipt_sha256")
                if pin is not None and receipt_identity(raw_receipt) != pin:
                    return None
                if parse(self.artifact(manifest_sha)) != candidate or not self.artifact(patch_sha):
                    return None
                # New reservations require the original observed Git binding.
                # Historical pre-contract settlements remain readable without
                # asserting a Git observation they did not persist.
                if native.get("git_binding_contract") is not None or bindings:
                    if (native.get("git_binding_contract", GIT_BINDING) != GIT_BINDING
                            or len(bindings) != 1 or native.get("repository") != intent["source"]["repository"]):
                        return None
                    expected = git_binding(native["run_ref"], intent["source"]["repository"], candidate["base_commit"],
                                           candidate["commit"], candidate["tree"], patch_sha, manifest_sha,
                                           receipt_sha, native["git"]["sha256"])
                    if self.artifact(bindings[0]["sha256"]) != canonical(expected):
                        return None
            except (Refusal, KeyError, TypeError):
                return None
            if not bound_result(msg, native["run_ref"], candidate):
                return None
            if pin is not None and native.get("git_binding_contract") == GIT_BINDING and bindings:
                return PROOF
            return "historical_muse" if historical else None
        refs = [a for a in receipt["artifacts"] if a["kind"] == "code_sensei_status"]
        if len(refs) != 1:
            return None
        try:
            message = parse(self.artifact(refs[0]["sha256"]))
        except Refusal:
            return None
        data = message.get("data") if isinstance(message, dict) else None
        intent = self.operation(receipt["handoff_operation_id"], kind="dispatch.v1")
        if (intent and isinstance(data, dict) and message.get("kind") == "command_result" and message.get("schema_version") == "1.0"
                and message.get("ok") is True and message.get("command") == "status" and message.get("errors") == []
                and message.get("run_id") == data.get("run_id") == receipt["component_run_ref"] == intent["native"]["run_ref"]
                and type(data.get("spec_digest")) is str and data["spec_digest"] == intent["native"]["settings"].get("spec_digest")
                and data.get("state") == "accepted" and type(data.get("revision")) is int
                and data.get("qualification") in ("synthetic", "production")):
            return data["qualification"]
        return None

    def _artifacts_intact(self, receipt, *, native):
        for artifact in receipt["artifacts"]:
            stored = self.db.execute("SELECT content FROM artifact WHERE sha256=?", (artifact["sha256"],)).fetchone()
            if (stored is None or type(stored[0]) is not bytes or len(stored[0]) != artifact["bytes"]
                    or hashlib.sha256(stored[0]).hexdigest() != artifact["sha256"]):
                return False
            if artifact["kind"] == "qa_bundle_manifest" and native:
                # The native manifest also binds plan.json, receipt.json and every check log.
                try:
                    entries = qa_manifest_entries(parse(stored[0]))
                except Refusal:
                    return False
                for entry in entries:
                    leaf = self.db.execute("SELECT content FROM artifact WHERE sha256=?", (entry["sha256"],)).fetchone()
                    if (leaf is None or type(leaf[0]) is not bytes or len(leaf[0]) != entry["size"]
                            or hashlib.sha256(leaf[0]).hexdigest() != entry["sha256"]):
                        return False
        return True

    def _evidence_blocker(self, receipt, task, plan, row, *, historical=False):
        native = self._workflow_table() == "native_workflow"
        _require_current_code_artifacts(receipt["artifacts"], task["role"], native=native)
        if not self._artifacts_intact(receipt, native=native):
            return "retained_artifact_integrity"
        if not native or row["state"] != "passed":
            return None
        receipt_digest = sha(receipt)
        settlement_id = "receipt." + receipt_digest
        settlement = self.operation(settlement_id, kind="native_receipt.v1")
        intent = self.operation(receipt["handoff_operation_id"], kind="dispatch.v1")
        if (receipt["state"] != "passed" or native_details(intent) is None
                or type(settlement) is not dict or settlement.get("receipt_digest") != receipt_digest):
            return "native_obligation_mismatch"
        profile = plan["routes"][task["role"]]["profile_ref"]
        if intent.get("profile_ref") != profile or intent.get("source") != plan["source"]:
            return "native_obligation_mismatch"
        kinds = {a["kind"] for a in receipt["artifacts"]}
        required = set(task["required_evidence"]) | native_required_evidence(task["role"], profile)
        if not required <= kinds:
            return "retained_artifact_integrity"
        if task["role"] == "code":
            qualification = self._code_qualification(receipt, historical=historical)
            if qualification is None:
                return "native_obligation_mismatch"
            if qualification == "historical_muse":
                # Report preserves the old observation, never a current pass.
                return None
        if (not self._native_pass_matches(plan, task, row, receipt, intent)
                or settlement.get("task_id") != task["task_id"] or settlement.get("state") != "passed"
                or not self._recorded(settlement_id, settlement.get("revision"),
                                      "native_receipt.v1", receipt=receipt)):
            return "native_obligation_mismatch"
        return None

    def _frozen(self, plan, task, row):
        if (task["role"] != "code" or row["state"] != "blocked" or not row["receipt"]
                or plan["routes"]["code"]["profile_ref"] != KEYED_CODE_PROFILE
                or self._workflow_table() != "native_workflow"):
            return None
        from .keyed_adapter import matches
        receipt = replay_receipt(row, native=True)
        intent = self.operation(row["active_operation"], kind="dispatch.v1")
        if (receipt and self._artifacts_intact(receipt, native=True)
                and self._native_pass_matches(plan, task, row, receipt, intent, frozen=True)
                and matches(self, intent, receipt, settled=False)):
            return receipt["candidate"]
        return None

    def _blockers(self, plan, task, rows):
        blockers = []
        baseline_qualification = (task["role"] == "qa" and not task["dependencies"]
                                  and task["required_capabilities"] == ["qualify_route"]
                                  and not task["write_paths"]
                                  and set(task["permitted_effects"]) <= {"read_source", "local_test"})
        # Baseline qualification supplies the evidence for the later behavior
        # decision; requiring that decision first would deadlock the pilot.
        if not baseline_qualification:
            for kind, approval in plan["approvals"].items():
                if approval is None: blockers.append(f"missing_{kind}_authority")
        if any(value is None for value in plan["limits"].values()): blockers.append("unresolved_limits")
        by_id = {item["task_id"]: item for item in plan["tasks"]}
        if task["role"] == "manager" and plan["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE:
            if any(rows[t["task_id"]]["state"] != "passed" for t in plan["tasks"] if t["role"] == "code"):
                blockers.append("code_settlement_required")
        for dependency in task["dependencies"]:
            dep = rows[dependency]
            if task["role"] in {"review", "qa"} and self._frozen(plan, by_id[dependency], dep):
                continue
            if dep["state"] != "passed":
                blockers.append(f"dependency:{dependency}")
                continue
            receipt = replay_receipt(dep, native=self._workflow_table() == "native_workflow")
            if not receipt or self._evidence_blocker(receipt, by_id[dependency], plan, dep):
                blockers.append(f"dependency_evidence:{dependency}")
        route = plan["routes"][task["role"]]
        if not route["available"]: blockers.append(f"route_unavailable:{task['role']}")
        if not set(task["required_capabilities"]) <= set(route["capabilities"]): blockers.append("required_capability_unavailable")
        row = rows[task["task_id"]]
        if task["max_attempts"] is None: blockers.append("unresolved_attempt_limit")
        elif row["attempts"] >= task["max_attempts"]: blockers.append("attempt_limit")
        used = sum(t["attempts"] for t in rows.values())
        if plan["limits"]["max_handoffs"] is not None and used >= plan["limits"]["max_handoffs"]: blockers.append("handoff_limit")
        if "candidate" in task["inputs"] and self._candidate(rows, plan) is None: blockers.append("candidate_missing")
        return blockers

    def _candidate(self, rows, plan, *, historical=False):
        candidates = []
        for task in plan["tasks"]:
            row = rows[task["task_id"]]
            pending = self._frozen(plan, task, row)
            if pending:
                candidates.append(pending)
            if task["role"] == "code" and row["state"] == "passed" and row["receipt"]:
                receipt = replay_receipt(row, native=self._workflow_table() == "native_workflow")
                if receipt and receipt["state"] == "passed" and not self._evidence_blocker(
                        receipt, task, plan, row, historical=historical):
                    candidates.append(receipt["candidate"])
        require(len({sha(c) for c in candidates}) <= 1, "candidate_conflict", "Code tasks disagree on final candidate.", 3)
        return candidates[0] if candidates else None

    def _claimable(self, task_id, *, native):
        plan, revision = self._workflow(); rows = self._rows()
        require((self._workflow_table() == "native_workflow") == native, "route_mismatch",
                "Use the handoff operation declared by the approved route.", 3)
        if native:
            self._check_native_snapshot(plan, revision, rows)
        tasks = {t["task_id"]: t for t in plan["tasks"]}
        require(task_id in tasks, "task_missing", "Unknown task ID.")
        row, task = rows[task_id], tasks[task_id]
        require(row["state"] == "proposed", "task_not_claimable", "Task already has an outcome or unresolved handoff; reconcile its receipt.", 3)
        blockers = self._blockers(plan, task, rows)
        require(not blockers, "task_blocked", ", ".join(blockers), 3)
        return plan, task, rows

    def _reserve(self, task_id, operation_id, *, native):
        plan, task, rows = self._claimable(task_id, native=native)
        attempt = rows[task_id]["attempts"] + 1
        self.db.execute("UPDATE task SET state='running', attempts=?, active_operation=? WHERE id=?", (attempt, operation_id, task_id))
        return self._handoff(plan, task, rows, operation_id, attempt)

    def _handoff(self, plan, task, rows, operation_id, attempt):
        task_id = task["task_id"]
        return {"schema": "sensei.manager.handoff/1.0", "workflow_id": plan["workflow_id"],
                "task_id": task_id, "attempt_id": f"{task_id}.{attempt}", "operation_id": operation_id,
                "source": plan["source"], "candidate": self._candidate(rows, plan),
                "behavior_digest": behavior_digest(plan), "task": task,
                "profile_ref": plan["routes"][task["role"]]["profile_ref"],
                "dispatch": "not_performed", "next_action": "operator_invokes_existing_component_once_then_records_receipt"}

    def claim(self, task_id, operation_id, expected_revision):
        claimed = False
        def tracked_claim():
            nonlocal claimed
            res = self._reserve(task_id, operation_id, native=False)
            claimed = True
            return res
        result = self._mutate(operation_id, {"kind": "claim", "task_id": task_id}, expected_revision, tracked_claim)
        if claimed:
            from .native_effects import emit_native_event
            emit_native_event(
                "scheduler_job_created",
                attempt_id=f"{operation_id}:{task_id}",
                stage="workflow:claim",
                dedupe_key=f"workflow_v1_claim:{operation_id}:{task_id}",
                detail="workflow_v1_claim",
            )
        return result

    def _prepare_intent(self, task_id, operation_id, settings, prepare):
        pin = settings.get("admission") if type(settings) is dict else None
        if type(pin) is not dict or "proposal_owner" not in pin:
            handoff = self._reserve(task_id, operation_id, native=True)
            intent = prepare(handoff)
        else:
            from .review_exchange import validate_admission

            plan, _ = self._workflow()
            task = next((t for t in plan["tasks"] if t["task_id"] == task_id), None)
            require(task and task["role"] == "code" and plan["routes"]["code"]["profile_ref"] == KEYED_CODE_PROFILE,
                    "proposal_mismatch", "Use the approved keyed Code task.", 3)
            validate_admission(task, pin, managed=True)
            from . import proposal

            prior = proposal.freeze(self, task_id, operation_id)
            require(prior is not None, "proposal_mismatch", "Reserve the original managed proposal before freeze.", 3)
            ack, original, observed, identity = prior
            rows = self._rows()
            handoff = self._handoff(plan, task, rows, operation_id, rows[task_id]["attempts"])
            require(handoff["attempt_id"] == ack["attempt_id"], "proposal_mismatch",
                    "Use the reserved attempt.", 3)
            intent = prepare(handoff)
            require(intent["run_ref"] == observed["run_id"] and intent["tool"] == identity["tool"]
                    and intent["state_identity"] == identity["state_identity"]
                    and intent["checkout_identity"] == identity["checkout_identity"]
                    and intent["settings"]["state_dir"] == original["state_dir"]
                    and canonical(intent["settings"]["admission"]) == canonical(original["admission"]),
                    "proposal_mismatch", "Freeze the original observed proposal.", 3)
            intent["proposal_sha256"] = sha(ack)
        return handoff | {"dispatch": "intent_committed", "native": intent,
                          "next_action": "reconcile_native_evidence"}

    def dispatch_intent(self, task_id, operation_id, revision, settings, prepare):
        # Only the process that committed a new reservation receives launch=True.
        launch = False

        def action():
            nonlocal launch
            handoff = self._prepare_intent(task_id, operation_id, settings, prepare)
            launch = True
            return handoff

        payload = {"kind": "dispatch.v1", "task_id": task_id, "settings": settings}
        handoff = self._mutate(operation_id, payload, revision, action)
        return handoff, launch

    def _prior_submission(self, request, settings, raw):
        command_id, handoff_id = request["command_id"], request["handoff_operation_id"]
        row = self._operation_row(command_id)
        if row is None:
            return None
        saved = self._acknowledgment(command_id, row, kind="native_submit.v1")
        require(saved is not None and all(saved.get(k) == v for k, v in request.items()),
                "operation_conflict", "The command ID already names another submission.", 3)
        original = self.operation(handoff_id, kind="dispatch.v1")
        # artifact() verifies the digest. Also require byte identity, including whitespace.
        require(original is not None and sha(original) == saved["handoff_sha256"]
                and self.artifact(request["request_sha256"]) == raw
                and self._recorded(handoff_id, saved["handoff_revision"], "dispatch.v1",
                                   task_id=request["task_id"], settings=settings),
                "operation_evidence_mismatch", "Preserve the original submission and its handoff.", 3)
        return saved

    @staticmethod
    def _command_id(value):
        ident(value, "command or handoff ID")
        require(not value.lower().startswith(("capture.", "receipt.")),
                "reserved_operation", "Choose an ID outside the native evidence namespace.", 3)

    def reserve_submission(self, task_id, handoff_id, revision, settings, prepare, *, command_id, task_revision, raw):
        """Return a launchable handoff only to the caller committing a fresh submission."""
        for value in (command_id, handoff_id):
            self._command_id(value)
        require(type(revision) is int and revision >= 0, "invalid_revision", "Revision must be nonnegative.")
        require(command_id != handoff_id, "operation_conflict", "Use separate command and handoff IDs.", 3)
        require(type(task_revision) is int and task_revision == 1,
                "task_revision_conflict", "The v1 plan binds immutable task revision 1.", 3)
        require(canonical(parse(raw)) == canonical(settings), "invalid_contract", "Settings differ from submitted bytes.")
        request = {"task_id": task_id, "task_revision": task_revision, "command_id": command_id,
                   "handoff_operation_id": handoff_id, "request_sha256": hashlib.sha256(raw).hexdigest()}
        # A replay needs one coherent read snapshot, even alongside a pending writer.
        with self._read_transaction():
            previous = self._prior_submission(request, settings, raw)
            if previous is not None:
                return None, previous
        with self._write_transaction():
            # A competing writer may have committed between transactions.
            previous = self._prior_submission(request, settings, raw)
            if previous is not None:
                return None, previous
            require(self._operation_row(handoff_id) is None, "handoff_conflict",
                    "Use the original command to observe this handoff.", 3)
            intent = {"kind": "dispatch.v1", "task_id": task_id, "settings": settings}
            handoff = self._mutate_locked(handoff_id, intent, revision,
                                          lambda: self._prepare_intent(task_id, handoff_id, settings, prepare))
            self._store_blob(request["request_sha256"], raw)
            receipt = {**request, "schema": "sensei.manager.submission/1.0", "acknowledgement": "reserved",
                       "handoff_sha256": sha(handoff), "workflow_id": handoff["workflow_id"],
                       "attempt_id": handoff["attempt_id"], "handoff_revision": handoff["revision"],
                       "behavior_digest": handoff["behavior_digest"]}
            command = {"kind": "native_submit.v1", "receipt": receipt}
            saved = self._mutate_locked(command_id, command, handoff["revision"], receipt.copy)
            return handoff, saved

    def _submitted_handoff(self, submission_id, handoff_id):
        saved = self.operation(submission_id, kind="native_submit.v1")
        require(saved and saved["handoff_operation_id"] == handoff_id,
                "handoff_mismatch", "Use the original submission and handoff.", 3)
        raw = self.artifact(saved["request_sha256"])
        request = {k: saved[k] for k in ("task_id", "task_revision", "command_id",
                                         "handoff_operation_id", "request_sha256")}
        self._prior_submission(request, parse(raw), raw)
        handoff = self.operation(handoff_id, kind="dispatch.v1")
        plan, revision = self._workflow()
        rows = self._rows()
        require(self._workflow_table() == "native_workflow", "route_mismatch", "Expected a native handoff.", 3)
        self._check_native_snapshot(plan, revision, rows)
        row = rows[saved["task_id"]]
        require(row["active_operation"] == handoff_id and handoff["operation_id"] == handoff_id
                and handoff["task_id"] == saved["task_id"] and handoff["workflow_id"] == plan["workflow_id"]
                and handoff["attempt_id"] == saved["attempt_id"] and handoff["behavior_digest"] == behavior_digest(plan),
                "handoff_mismatch", "The active handoff no longer matches its reservation.", 3)
        return saved, handoff, row

    def _followup_observation(self, request, saved, handoff, row):
        native = handoff["native"]
        receipt = replay_receipt(row, native=True)
        if row["receipt"] is not None:
            require(receipt and receipt["handoff_operation_id"] == handoff["operation_id"]
                    and receipt["component_run_ref"] == native["run_ref"]
                    and self.operation("receipt." + sha(receipt), kind="native_receipt.v1"),
                    "operation_evidence_mismatch", "The retained receipt differs from its native record.", 3)
        pending = receipt is None or self._unresolved(receipt)
        # The QA bundle and Review directory are locators, never native run IDs.
        run = native["settings"].get("run_id") if native["component"] == "code-sensei" else None
        require(run is None or run == native["run_ref"], "handoff_mismatch", "The original Code run changed.", 3)
        outcomes = {"observe": "observed", "cancel": "cancellation_unsupported",
                    "reconcile": "reconciliation_requested" if pending else "already_recorded"}
        return {**request, "schema": "sensei.manager.followup/1.0", "outcome": outcomes[request["action"]],
                "task_id": saved["task_id"], "task_revision": saved["task_revision"],
                "workflow_id": saved["workflow_id"], "attempt_id": saved["attempt_id"],
                "request_sha256": saved["request_sha256"], "handoff_sha256": saved["handoff_sha256"],
                "component": native["component"], "native_run_id": run, "unresolved": pending,
                "effects": receipt["effects"] if receipt else "unknown", "cancellation_confirmed": False,
                "receipt_sha256": sha(receipt) if receipt else None}

    def _prior_followup(self, request):
        command_id = request["command_id"]
        row = self._operation_row(command_id)
        if row is None:
            return None
        require(row["kind"] == "native_followup.v1", "operation_conflict", "Use a fresh command ID.", 3)
        ack = self._acknowledgment(command_id, row, kind="native_followup.v1")
        require(ack, "operation_evidence_mismatch", "Preserve the original command acknowledgement.", 3)
        require(all(ack.get(k) == v for k, v in request.items()),
                "operation_conflict", "The command already names another request.", 3)
        self._submitted_handoff(request["submission_id"], request["handoff_operation_id"])
        return ack

    def handoff_command(self, command_id, submission_id, handoff_id, revision, action):
        """Only a fresh reconcile command may ask for readback of the original operation."""
        require(action in ("observe", "cancel", "reconcile"), "unsupported_action", "Unknown handoff action.")
        self._command_id(command_id)
        ident(submission_id, "submission ID")
        ident(handoff_id, "handoff operation ID")
        require(type(revision) is int and revision >= 0, "invalid_revision", "Revision must be nonnegative.")
        request = {"command_id": command_id, "submission_id": submission_id,
                   "handoff_operation_id": handoff_id, "action": action}
        with self._read_transaction():
            previous = self._prior_followup(request)
            if previous is not None:
                return previous, None
        with self._write_transaction():
            previous = self._prior_followup(request)
            if previous is not None:
                return previous, None
            saved, handoff, row = self._submitted_handoff(submission_id, handoff_id)
            observation = self._followup_observation(request, saved, handoff, row)
            event = {"kind": "native_followup.v1", "receipt": observation}
            ack = self._mutate_locked(command_id, event, revision, observation.copy)
            return ack, handoff if ack["outcome"] == "reconciliation_requested" else None

    def _operation_row(self, operation_id):
        # A row missing its event still owns the operation ID. It is not a new claim.
        return self.db.execute("SELECT o.result, o.payload_digest, e.seq, e.kind, e.payload FROM operation o "
                               "LEFT JOIN event e ON e.operation_id=o.id WHERE o.id=?", (operation_id,)).fetchone()

    @staticmethod
    def _acknowledgment(operation_id, row, *, kind=None):
        """Read only a result consistent with the original committed event."""
        if row is None or type(row["seq"]) is not int or (kind is not None and row["kind"] != kind):
            return None
        if type(row["payload"]) is not str or type(row["result"]) is not str:
            return None
        try:
            request_bytes = row["payload"].encode("utf-8")
            result_bytes = row["result"].encode("utf-8")
            payload = json.loads(request_bytes, object_pairs_hook=_pairs)
            result = json.loads(result_bytes, object_pairs_hook=_pairs)
            if (type(payload) is not dict or payload.get("kind") != row["kind"]
                    or canonical(payload) != request_bytes
                    or hashlib.sha256(request_bytes).hexdigest() != row["payload_digest"]
                    or type(result) is not dict or type(result.get("revision")) is not int
                    or result["revision"] != row["seq"] or canonical(result) != result_bytes):
                return None
            # These command events retain enough information to reconstruct
            # the exact response. In particular, an incomparable Review
            # capture must not turn a lost/failed exit into a confirmed pass.
            projection = None
            if row["kind"] in {"native_capture.v1", "native_capture.v2"}:
                original, projection = payload["operation"], payload["result"]
                if (type(original) is not str or operation_id != "capture." + sha(original)
                        or type(projection) is not dict):
                    return None
            elif row["kind"] in {"native_proposal.v1", "native_proposal_observed.v1"}:
                projection = payload["receipt"]
                if type(projection) is not dict or type(projection.get("command_id")) is not str:
                    return None
                original = projection["command_id"]
                key = original if row["kind"] == "native_proposal.v1" else "capture." + sha(original)
                if operation_id != key:
                    return None
            elif row["kind"] == "native_followup.v1":
                projection = payload["receipt"]
                if (type(projection) is not dict or projection["command_id"] != operation_id
                        or projection["cancellation_confirmed"] is not False):
                    return None
            elif row["kind"] == "native_submit.v1":
                projection = payload["receipt"]
                if (type(projection) is not dict or projection["command_id"] != operation_id
                        or projection["handoff_revision"] != row["seq"] - 1):
                    return None
            elif row["kind"] in {"record", "observe_external", "native_receipt.v1"}:
                receipt = payload["receipt"]
                projection = {"task_id": receipt["task_id"], "state": receipt["state"],
                              "receipt_digest": sha(receipt)}
                # The earlier Muse proof retained a digest-only settlement.
                # Keep reading that exact projection; it never adds a state
                # or satisfies the current native proof contract.
                if (row["kind"] == "native_receipt.v1" and set(result) == {"receipt_digest", "revision"}
                        and receipt["state"] == "passed" and set(receipt["criteria"]) == {MUSE_CODE_CRITERION}
                        and {a["kind"] for a in receipt["artifacts"]} == MUSE_CODE_EVIDENCE):
                    projection = {"receipt_digest": projection["receipt_digest"]}
            if projection is not None and result_bytes != canonical(projection | {"revision": row["seq"]}):
                return None
        except (Refusal, TypeError, ValueError, KeyError, RecursionError):
            return None
        return result

    def operation(self, operation_id, *, kind=None):
        if type(operation_id) is not str:
            return None
        return self._acknowledgment(operation_id, self._operation_row(operation_id), kind=kind)

    def _capture_review(self, operation_id, result, blobs, *, typed=False):
        # The one-shot process may finish alongside another stage. Bind its checkpoint
        # to the original review intent and read the current revision under one write lock.
        if typed:
            # Missing outputs leave the original operation unresolved, not
            # eligible for redispatch. Never write a partial v2 checkpoint.
            require_typed_capture_fields(result, persisted=False)
        else:
            require(type(result) is dict and set(result) <= {"exit_code", "result", "outcome"},
                    "invalid_capture", "Invalid native review output.", 3)
        kind = "native_capture.v2" if typed else "native_capture.v1"
        require(type(result.get("exit_code")) is int, "invalid_capture", "Invalid native review output.", 3)
        hashes = [v for k, v in result.items() if k != "exit_code"]
        require(all(type(v) is str and HEX.fullmatch(v) for v in hashes)
                and set(blobs) == set(hashes) and all(type(raw) is bytes and len(raw) <= MAX_BYTES
                and hashlib.sha256(raw).hexdigest() == key for key, raw in blobs.items()),
                "artifact_integrity", "Review capture must supply its exact output bytes.", 3)
        key = "capture." + sha(operation_id)
        def action():
            intent = self.operation(operation_id, kind="dispatch.v1")
            require(self._workflow_table() == "native_workflow" and intent and intent.get("dispatch") == "intent_committed"
                    and intent["workflow_id"] == self._workflow()[0]["workflow_id"]
                    and intent["task_id"] == intent["task"]["task_id"] and intent["operation_id"] == operation_id
                    and intent["task"]["role"] == "review" and intent["native"]["component"] == "review-sensei",
                    "handoff_mismatch", "Capture requires an existing native review intent.", 3)
            require((intent.get("profile_ref") == TYPED_REVIEW_PROFILE) is typed,
                    "handoff_mismatch", "Review capture does not match the reserved evidence profile.", 3)
            row = self._rows()[intent["task_id"]]
            previous = stored_receipt(row["receipt"]) if row["receipt"] else None
            require(row["active_operation"] == operation_id and
                    (row["state"] == "running" or previous and self._unresolved(previous)),
                    "handoff_mismatch", "The original review is no longer pending.", 3)
            for digest, content in blobs.items():
                self._store_blob(digest, content)
            return result.copy()

        with self._write_transaction():
            _, revision = self._workflow()
            return self._mutate_locked(key, {"kind": kind, "operation": operation_id, "result": result},
                                       revision, action)

    @staticmethod
    def _unresolved(receipt):
        return receipt["effects"] == "unknown" or bool(receipt["obligations"])

    def _store_blob(self, digest, content):
        require(type(content) is bytes and len(content) <= MAX_BYTES and hashlib.sha256(content).hexdigest() == digest,
                "artifact_integrity", "Artifact bytes or SHA-256 do not match.", 3)
        self.db.execute("INSERT OR IGNORE INTO artifact VALUES(?,?)", (digest, content))
        self.artifact(digest)

    def record(self, receipt, operation_id, expected_revision, *, external_observation=False, native_blobs=None):
        validate_receipt(receipt)
        if external_observation:
            require(receipt["state"] in {"blocked", "needs_decision"}, "observation_not_acceptance",
                    "External observation imports facts and blockers; it cannot establish acceptance or authorize dispatch.", 3)
        # Persist paths only as original transport provenance, never re-execute them.
        def action():
            plan, revision = self._workflow(); rows = self._rows()
            require(receipt["workflow_id"] == plan["workflow_id"], "identity_mismatch", "Receipt names another workflow.", 3)
            task = next((t for t in plan["tasks"] if t["task_id"] == receipt["task_id"]), None)
            require(task is not None, "task_missing", "Unknown task.")
            native_route = self._workflow_table() == "native_workflow"
            if native_route:
                self._check_native_snapshot(plan, revision, rows)
            require(not native_route or native_blobs is not None or external_observation,
                    "native_receipt_required", "A native route requires evidence from its reserved CLI.", 3)
            profile = plan["routes"][task["role"]]["profile_ref"]
            op = None
            if native_blobs is not None:
                op = self.operation(receipt["handoff_operation_id"], kind="dispatch.v1")
                # An incomplete historical observation can lack executable
                # metadata. A passing result must satisfy the full check below.
                require(native_route and type(op) is dict and op.get("dispatch") == "intent_committed"
                        and type(op.get("native")) is dict
                        and op.get("workflow_id") == plan["workflow_id"] and op.get("task_id") == task["task_id"]
                        and op.get("operation_id") == receipt["handoff_operation_id"] and op.get("profile_ref") == profile
                        and op["native"].get("component") == profile.split(":")[1]
                        and op["native"].get("run_ref") == receipt["component_run_ref"],
                        "handoff_mismatch", "The receipt must bind the reserved native run.", 3)
            row = rows[receipt["task_id"]]
            if native_blobs is not None and row["receipt"]:
                previous = stored_receipt(row["receipt"])
                require(self._unresolved(previous), "native_receipt_conflict",
                        "The original native operation already has a settled receipt.", 3)
                # A completed native QA bundle is immutable, including inconclusive
                # outcomes. A different bundle cannot settle the same dispatch.
                before = [a["sha256"] for a in previous["artifacts"] if a["kind"] == "qa_bundle_manifest"]
                after = [a["sha256"] for a in receipt["artifacts"] if a["kind"] == "qa_bundle_manifest"]
                require(not before or before == after, "native_receipt_conflict",
                        "The original native QA evidence must be preserved for reconciliation.", 3)
            if external_observation:
                previous = stored_receipt(row["receipt"]) if row["receipt"] else None
                unclaimed = row["state"] == "proposed" and row["active_operation"] is None
                known_not_sent = (row["state"] in {"blocked", "needs_decision"}
                                  and row["attempts"] == 0 and previous is not None
                                  and previous["effects"] == "not_sent" and not previous["obligations"])
                require(unclaimed or known_not_sent,
                        "observation_conflict", "An existing task operation must be reconciled rather than replaced.", 3)
                ident(receipt["handoff_operation_id"], "external operation ID")
                self.db.execute("UPDATE task SET active_operation=?, attempts=? WHERE id=?",
                                (receipt["handoff_operation_id"], int(receipt["effects"] != "not_sent"), receipt["task_id"]))
            else:
                require(row["active_operation"] == receipt["handoff_operation_id"] and row["state"] in {"running", "blocked", "needs_decision", "cancelled"},
                        "handoff_mismatch", "Receipt must reconcile this task's original handoff.", 3)
            _require_current_code_artifacts(receipt["artifacts"], task["role"], native=native_route)
            criteria = receipt["criteria"]
            require(set(criteria) == set(task["acceptance"]), "coverage_mismatch", "Receipt must account for every declared criterion.", 3)
            require(all(v in {"passed", "failed", "pass", "fail", "blocked", "not_run", "skipped", "flaky"} for v in criteria.values()),
                    "invalid_criterion_result", "Unknown criterion outcome.")
            candidate = receipt["candidate"]
            if candidate is not None: validate_candidate(candidate, plan["source"])
            if receipt["state"] == "passed":
                require(receipt["effects"] != "unknown" and not receipt["obligations"], "unresolved_effects", "Passed work cannot have uncertain effects or obligations.", 3)
                require(all(value in {"passed", "pass"} for value in criteria.values()), "incomplete_acceptance", "All required criteria must pass.", 3)
                kinds = {a["kind"] for a in receipt["artifacts"]}
                required = set(task["required_evidence"])
                if native_route:
                    require(task["role"] != "code" or profile in ("cli:code-sensei", MUSE_CODE_PROFILE, KEYED_CODE_PROFILE),
                            "unsupported_adapter", "Unknown native Code receipt route.", 3)
                    required.update(native_required_evidence(task["role"], profile))
                    if task["role"] == "code" and profile == MUSE_CODE_PROFILE:
                        from .muse_adapter import GIT_BINDING
                        pin = op["native"].get("verified_code_receipt_sha256")
                        require(op["native"].get("git_binding_contract") == GIT_BINDING
                                and isinstance(pin, str) and HEX.fullmatch(pin),
                                "obsolete_muse_reservation",
                                "The Muse handoff predates the Git evidence contract; preserve it and start a new verification plan.", 3)
                        required.add("muse_git_binding")
                require(required <= kinds, "missing_evidence", "Passed task is missing required evidence.", 3)
                if task["role"] == "code": require(candidate is not None, "candidate_required", "Code must name an immutable candidate.", 3)
                if "candidate" in task["inputs"]:
                    require(candidate == self._candidate(rows, plan), "stale_candidate", "Verdict does not bind the current candidate.", 3)
                if native_route:
                    require(self._native_pass_matches(plan, task, row, receipt, op),
                            "native_obligation_mismatch", "Result does not satisfy the reserved native task.", 3)
            if native_blobs is not None:
                expected = {a["sha256"] for a in receipt["artifacts"]}
                require(type(native_blobs) is dict and expected <= native_blobs.keys(), "artifact_integrity",
                        "Each native reference needs the bytes observed for this handoff.", 3)
                for artifact in receipt["artifacts"]:
                    if artifact["kind"] == "qa_bundle_manifest":
                        raw = native_blobs[artifact["sha256"]]
                        require(type(raw) is bytes, "artifact_integrity", "Expected native manifest bytes.", 3)
                        for entry in qa_manifest_entries(parse(raw)):
                            blob = native_blobs.get(entry["sha256"])
                            require(type(blob) is bytes and len(blob) == entry["size"], "artifact_integrity",
                                    "Each QA manifest entry needs its exact observed bytes.", 3)
                            expected.add(entry["sha256"])
                require(native_blobs.keys() == expected, "artifact_integrity", "Unreferenced native evidence bytes.", 3)
                for digest, content in native_blobs.items():
                    self._store_blob(digest, content)
            for artifact in receipt["artifacts"]:
                if native_blobs is None:
                    with Path(artifact["path"]).open("rb") as stream: content = stream.read(MAX_BYTES + 1)
                else:
                    content = native_blobs[artifact["sha256"]]
                require(len(content) == artifact["bytes"] and hashlib.sha256(content).hexdigest() == artifact["sha256"],
                        "artifact_integrity", "Artifact bytes or SHA-256 do not match.", 3)
                if receipt["state"] == "passed" and artifact["kind"] == "candidate_manifest":
                    try: manifest = json.loads(content, object_pairs_hook=_pairs)
                    except (ValueError, UnicodeError) as exc:
                        raise Refusal("invalid_candidate", "Candidate manifest must be valid JSON.") from exc
                    require(manifest == candidate, "candidate_artifact_mismatch", "Retained candidate manifest differs from the receipt identity.", 3)
                if native_blobs is None:
                    self._store_blob(artifact["sha256"], content)
            if (native_route and profile == KEYED_CODE_PROFILE and task["role"] == "code"
                    and (receipt["state"] == "passed" or receipt["candidate"] is not None)):
                from .keyed_adapter import matches
                settled = receipt["state"] == "passed"
                previous_freeze = self._frozen(plan, task, row)
                require(op is not None and (previous_freeze == candidate if settled else
                        self._native_pass_matches(plan, task, row, receipt, op, frozen=True))
                        and matches(self, op, receipt, settled=settled, recording=True),
                        "invalid_code_exchange", "The original Code observation or typed Review settlement differs.", 3)
            if (native_route and receipt["state"] == "passed"
                    and task["role"] == "code" and profile == MUSE_CODE_PROFILE):
                require(native_blobs is not None and op is not None, "native_receipt_required",
                        "Muse settlement requires the verified native observation.", 3)
                from .current_gate import verify_current_muse
                from .muse_adapter import PROOF
                require(self._code_qualification(receipt) == PROOF, "invalid_muse_evidence",
                        "The Muse receipt does not match the reserved evidence.", 3)
                refs = {a["kind"]: a["sha256"] for a in receipt["artifacts"]}
                try:
                    verify_current_muse((op, self.artifact(refs["patch"]), self.artifact(refs["candidate_manifest"]),
                                         self.artifact(refs["native_receipt"]), self.artifact(refs["muse_git_binding"])), candidate)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    raise Refusal("invalid_muse_evidence", "Could not recheck Code and Git evidence at settlement.", 3) from exc
            self.db.execute("UPDATE task SET state=?, receipt=? WHERE id=?", (receipt["state"], canonical(receipt).decode(), receipt["task_id"]))
            return {"task_id": receipt["task_id"], "state": receipt["state"], "receipt_digest": sha(receipt)}
        kind = "native_receipt.v1" if native_blobs is not None else ("observe_external" if external_observation else "record")
        return self._mutate(operation_id, {"kind": kind, "receipt": receipt}, expected_revision, action)

    def report(self):
        with self.snapshot() as (_, report):
            return report

    @contextmanager
    def snapshot(self):
        # A read transaction guarantees one coherent snapshot during concurrent writes.
        self.db.execute("BEGIN")
        try:
            plan, revision = self._workflow(); rows = self._rows(); tasks = []
            obligations = []
            native_roles = set()
            native_workflow = self._workflow_table() == "native_workflow"
            if native_workflow:
                self._check_native_snapshot(plan, revision, rows)
            fixture = native_workflow and plan["routes"]["review"]["profile_ref"].endswith(":fixture")
            muse_proof = native_workflow and plan["routes"]["code"]["profile_ref"] == MUSE_CODE_PROFILE
            candidate = self._candidate(rows, plan, historical=True)
            historical_muse = False
            for task in plan["tasks"]:
                row = rows[task["task_id"]]; state = row["state"]
                blockers = self._blockers(plan, task, rows) if state == "proposed" else []
                if state == "proposed":
                    state = "awaiting_approval" if any("authority" in b for b in blockers) else ("blocked" if blockers else "ready")
                receipt = replay_receipt(row, native=native_workflow)
                invalid_pass = native_workflow and state == "passed" and row["receipt"] is not None and not receipt
                handoff = self.operation(row["active_operation"], kind="dispatch.v1") if native_workflow and row["active_operation"] else None
                native = native_details(handoff)
                if state == "passed" and native_workflow:
                    if (not receipt or receipt["state"] != "passed" or not native
                        or handoff["task_id"] != task["task_id"] or receipt["task_id"] != task["task_id"]
                        or receipt["handoff_operation_id"] != handoff["operation_id"]
                        or receipt["component_run_ref"] != native["run_ref"]
                        or "candidate" in task["inputs"] and (candidate is None or receipt["candidate"] != candidate)):
                        blockers.append("native_obligation_mismatch" if invalid_pass else "native_receipt_required")
                        state = "blocked"
                if receipt:
                    problem = self._evidence_blocker(receipt, task, plan, row, historical=True)
                    if (not problem and state == "passed" and muse_proof and task["role"] == "code"
                            and self._code_qualification(receipt, historical=True) == "historical_muse"):
                        historical_muse = True
                        blockers.append("historical_muse_evidence")
                        state = "blocked"
                    if state == "passed" and native_workflow and task["mandatory"] and not problem:
                        if task["role"] == "code":
                            fixture |= self._code_qualification(receipt) == "synthetic"
                        native_roles.add(task["role"])
                    if problem: blockers.append(problem)
                    if blockers and state == "passed": state = "blocked"
                unresolved = not invalid_pass and row["active_operation"] and (receipt is None or self._unresolved(receipt))
                if unresolved:
                    obligation = {"task_id": task["task_id"], "operation_id": row["active_operation"], "action": "reconcile_existing_component; do_not_redispatch"}
                    if native:
                        obligation.update(effects="unknown", execution_status="indeterminate",
                                          component_run_ref=native["run_ref"])
                    obligations.append(obligation)
                next_action = "none"
                if unresolved:
                    next_action = "reconcile_existing_component"
                    if not handoff and native_workflow and task["role"] == "code":
                        from . import proposal
                        ack = proposal.reservation(self)
                        if ack and ack["handoff_operation_id"] == row["active_operation"]:
                            saved = proposal.observed(self, ack)
                            next_action = "awaiting_candidate_freeze" if saved else "read_existing_proposal"
                            obligation.update(action=next_action, effects="unknown",
                                              execution_status="proposal_ready" if saved else "indeterminate",
                                              component_run_ref=saved["run_id"] if saved else None)
                    if self._frozen(plan, task, row):
                        next_action = ("settle_original_code" if any(
                            t["role"] == "review" and rows[t["task_id"]]["state"] == "passed"
                            for t in plan["tasks"]) else "awaiting_independent_review")
                        obligation.update(effects="confirmed", execution_status="candidate_observed", action=next_action)
                elif state == "ready":
                    next_action = "dispatch" if native_workflow else "claim"
                view = {"task_id": task["task_id"], "role": task["role"], "state": state, "attempts": row["attempts"],
                        "blockers": blockers, "receipt": receipt, "next_action": next_action}
                if native:
                    view["native_operation"] = {
                        "operation_id": handoff["operation_id"], "attempt_id": handoff["attempt_id"],
                        "component": native["component"], "component_run_ref": native["run_ref"],
                        "input_sha256": sha(native["settings"]), "executable_sha256": native["tool"]["sha256"]}
                tasks.append(view)
            mandatory = {t["task_id"] for t in plan["tasks"] if t["mandatory"]}
            complete = all(t["state"] == "passed" for t in tasks if t["task_id"] in mandatory) and not obligations
            report = {"schema": "sensei.manager.report/1.0", "workflow_id": plan["workflow_id"], "revision": revision,
                    "behavior_digest": behavior_digest(plan), "candidate": candidate,
                    "tasks": tasks, "complete": complete, "unresolved_operations": obligations,
                    "handoffs_used": sum(t["attempts"] for t in tasks), "limits": plan["limits"],
                    "usage": {"status": "not_aggregated", "tokens": None, "cost": None},
                    "delivery": {"pr": "not_managed", "release": "not_managed", "live_recovery": "not_managed"},
                    "native_evidence_complete": complete and {"code", "review", "qa"} <= native_roles,
                    "proof_scope": ("experimental_muse_historical" if historical_muse else
                                     "experimental_muse_with_fixture_review" if muse_proof and fixture else
                                     "experimental_muse_candidate" if muse_proof else
                                     "deterministic_fixture" if fixture else "native_component_evidence") if native_workflow else "operator_attestations",
                    "dispatch": "fixed_native_cli" if native_workflow else "operator_driven_only"}
            yield plan, report
        finally: self.db.execute("COMMIT")

    def events(self, after=0):
        require(type(after) is int and after >= 0, "invalid_cursor", "Event cursor must be nonnegative.")
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in self.db.execute("SELECT * FROM event WHERE seq>? ORDER BY seq", (after,))]

    def artifact(self, digest):
        require(type(digest) is str and bool(HEX.fullmatch(digest)), "invalid_digest", "Expected SHA-256.")
        row = self.db.execute("SELECT content FROM artifact WHERE sha256=?", (digest,)).fetchone()
        require(row is not None and hashlib.sha256(row[0]).hexdigest() == digest,
                "artifact_integrity", "Retained artifact is missing or corrupt.", 3)
        return row[0]


def build_plan(request, *, native=False):
    """Build the fixed five tasks for a bounded bug or the legacy G34 request."""
    if request.get("schema") == "sensei.manager.plan/1.0":
        return validate_native_plan(request) if native else validate(request)
    routes = request.get("routes")
    keyed = (native and type(routes) is dict and type(routes.get("code")) is dict
             and routes["code"].get("profile_ref") == KEYED_CODE_PROFILE)
    request_fields = ["schema", "workflow_id", "behavior", "source", "limits", "routes", "write_paths"]
    if keyed:
        request_fields.append("code_admission_sha256")
    closed(request, request_fields, "request")
    if keyed:
        require(type(request["code_admission_sha256"]) is str and HEX.fullmatch(request["code_admission_sha256"]),
                "invalid_contract", "Pin the approved Code admission by SHA-256.")
    require(request["schema"] == "sensei.manager.request/1.0", "unsupported_schema", "Unsupported request schema.")
    criteria = request["behavior"].get("acceptance", {}) if isinstance(request["behavior"], dict) else {}
    if native:
        require(isinstance(criteria, dict) and "continuity" in criteria and len(criteria) > 1,
                "invalid_pilot_criteria", "The native template requires product criteria and a separate continuity criterion.")
        muse_proof = request["routes"]["code"]["profile_ref"] == MUSE_CODE_PROFILE
        excluded = {"continuity", MUSE_CODE_CRITERION} if muse_proof else {"continuity"}
        product = [key for key in criteria if key not in excluded]
        require(product, "invalid_pilot_criteria", "At least one product behavior criterion is required.")
    else:
        require(isinstance(criteria, dict) and set(criteria) == {"route-qualified", "result-retained", "candidate-aligned", "no-duplicate-effects"},
                "invalid_pilot_criteria", "G34 template requires route-qualified, result-retained, candidate-aligned and no-duplicate-effects.")
    strings(request["write_paths"], "write_paths", empty=True)
    def task(task_id, role, outcome, deps, inputs, criteria, evidence, capabilities, writes=None):
        return {"task_id": task_id, "role": role, "outcome": outcome, "dependencies": deps,
                "inputs": inputs, "acceptance": criteria, "required_evidence": evidence,
                "required_capabilities": capabilities, "write_paths": writes or [],
                "permitted_effects": ["read_source", "local_test"] + (["workspace_write"] if writes else []),
                "max_attempts": 1, "mandatory": True}
    plan = {"schema": "sensei.manager.plan/1.0", "workflow_id": request["workflow_id"],
            **{k: request[k] for k in ("behavior", "source", "limits", "routes")},
            "approvals": {"behavior": None, "implementation": None}}
    if native:
        plan["tasks"] = [
            task("qualify", "qa", "Witness the baseline behavior with the independent oracle.", [], ["baseline", "behavior"],
                 product, ["native_receipt", "qa_gate", "qa_export", "qa_bundle_manifest"], ["qualify_route"]),
            task("implement", "code", "Implement the bounded correction in the admitted Code Sensei unit.", ["qualify"], ["baseline"],
                 [MUSE_CODE_CRITERION] if muse_proof else product,
                 sorted(MUSE_CODE_EVIDENCE) if muse_proof else ["native_receipt", "patch", "developer_tests", "candidate_manifest"],
                 ["propose_patch"], request["write_paths"]),
            task("review", "review", "Independently review the complete candidate diff.", ["implement"], ["candidate", "behavior"],
                 product, ["native_receipt", "assessment"] + (
                     ["typed_evidence"] if request["routes"]["review"]["profile_ref"] == TYPED_REVIEW_PROFILE else []),
                 ["review_candidate"]),
            task("qa", "qa", "Verify candidate behavior against the frozen oracle.", ["implement"], ["candidate", "behavior"],
                 product, ["native_receipt", "qa_gate", "qa_export", "qa_bundle_manifest"], ["verify_candidate"]),
            task("continuity", "manager", "Recover the same candidate and verdicts in a fresh process.", ["review", "qa"], ["candidate"],
                 ["continuity"], ["resume_receipt"], ["prove_continuity"])]
        if keyed:
            plan["tasks"][1]["inputs"].append("code-admission:" + request["code_admission_sha256"])
            plan["tasks"][1]["required_evidence"].append("code_freeze")
    else:
        plan["tasks"] = [
                    task("qualify", "qa", "Qualify the full baseline route or name the earlier guard.", [], ["baseline", "behavior"],
                         ["route-qualified"], ["qualification_report", "effect_trace"], ["qualify_route"]),
                    task("implement", "code", "Produce the bounded fix through admitted Code Sensei.", ["qualify"], ["baseline", "qualification_report"],
                         ["result-retained"], ["native_receipt", "patch", "developer_tests", "candidate_manifest"], ["propose_patch"], request["write_paths"]),
                    task("review", "review", "Independently assess the frozen candidate through ReviewSensei.", ["implement"], ["candidate", "behavior"],
                         ["result-retained", "candidate-aligned"], ["native_receipt", "assessment"], ["review_candidate"]),
                    task("verify", "qa", "Run frozen acceptance against the same candidate.", ["implement"], ["candidate", "qualification_report", "behavior"],
                         ["result-retained", "candidate-aligned", "no-duplicate-effects"], ["native_receipt", "check_receipts", "effect_trace"], ["verify_candidate"]),
                    task("continuity", "manager", "Prove fresh-process resume and report retained component outcomes.", ["review", "verify"], ["candidate", "component_receipts"],
                         ["candidate-aligned", "no-duplicate-effects"], ["resume_receipt"], ["prove_continuity"])]
    return validate_native_plan(plan) if native else validate(plan)
