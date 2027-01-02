"""ManagerSensei native durable workspace binding (#125, epic #123).

Binds existing Manager v2 initiative journals, v1 child/workflow journals,
#118/#140 planner stage artifacts, and M5 quiescent backup/restore into the
normative #124 workspace layout WITHOUT replacing native SQLite authority,
writer locks, child inode/lineage fences, or approval gates.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import urllib.parse
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .core import HEX, Refusal, canonical, ident, now, parse, require, sha
from .initiative_exec import (
    event_plan_bindings, handoff_step, initiative_event_payload, resume_initiative, verify_child_journal,
)
from .initiative_store import InitiativeJournal, check_journal_path, journal_user_version
from .journal_evolution import (
    export_journal_archive,
    import_journal_archive,
)
from .outbound_privacy import PrivacyRefusal, current_privacy, require_export_clean, require_saved_privacy
from .protected_planner import current_protected_scope
from .planner_evidence import EvidenceRefusal, current_evidence, restore_evidence
from .planner_orchestrator import PLANNER_DRAFT_SCHEMA, run_model_planner
from .planner_provider import require_saved_provider
from .planner_personas import load_persona_overlay, resolve_effective_planning_workflow
from .review_exchange import journal_identity
from .workspace_planner_journal import (
    JOURNAL as PLANNER_JOURNAL, PlannerAttemptJournal, load_attempts, planner_writer,
)
from .workspace_contract import (
    CONTRACT_VERSION,
    DERIVED_STATUS_FILENAME,
    RUN_MANIFEST_FILENAME,
    RUN_SUBDIRS,
    SCHEMA_ARTIFACT_REF,
    SCHEMA_CAPABILITIES,
    SCHEMA_CHECKPOINT,
    SCHEMA_DESIGN,
    SCHEMA_EVENT,
    SCHEMA_ROOT,
    SCHEMA_RUN_MANIFEST,
    SCHEMA_STORY,
    SCHEMA_TICKET,
    TIMELINE_MARKDOWN_FILENAME,
    WORKSPACE_LAYOUT_VERSION,
    WORKSPACE_ROOT_FILENAME,
    _read_bytes_no_symlink,
    _read_jsonl_events,
    derive_run_namespace,
    rebuild_derived_status,
    render_timeline_markdown,
    run_directory,
    validate_artifact_ref,
    validate_capability_matrix,
    validate_checkpoint,
    validate_event,
    validate_run_manifest,
    validate_snapshot_record,
    validate_workspace_root_manifest,
)

MANAGER_PRODUCT = "manager-sensei"
LOCATOR_FILENAME = "locator.json"
BACKUP_MANIFEST_FILENAME = "backup-manifest.json"
BACKUP_COMPLETE_FILENAME = "COMPLETE"
ADOPTION_INCOMPLETE_MARKER = ".adoption-incomplete"
PLANNER_DRAFT_FILENAME = "planner-draft.json"
PLANNER_RECEIPT_FILENAME = "planner-receipt.json"
PLANNER_REVISION_FILENAME = "planner-revision.json"

_MANAGER_STAGES = (
    ("planner:product", "supported", "unsupported", "supported", "supported", "Reuses verified ProductBrief/v1 stage artifact; no mid-call provider resume."),
    ("planner:architect", "supported", "unsupported", "supported", "supported", "Reuses verified ArchitectureProposal/v1 stage artifact; invalidates only dependent stages on owner decision change."),
    ("planner:tech_lead", "supported", "unsupported", "supported", "supported", "Reuses verified DeliveryPlan/v1 stage artifact; preserves #140 Tech Lead clarification routing."),
    ("planner:<persona_id>", "supported", "unsupported", "supported", "supported", "Dynamic per-persona checkpoint for every configured specialist (including optional/advisory advice/v1 personas); tracks completed, skipped, held, and pending states."),
    ("planner:compile", "supported", "unsupported", "supported", "supported", "Deterministic zero-call compilation of verified stage artifacts; never grants approvals."),
    ("initiative:admit", "supported", "supported", "supported", "supported", "Admitted into authoritative initiative.sqlite (v2)."),
    ("initiative:baseline", "supported", "supported", "supported", "supported", "Reconciles original baseline handoff without duplicate reservation."),
    ("initiative:approve", "supported", "supported", "unsupported", "supported", "Owner-recorded immutable approval; never fabricated on recovery."),
    ("initiative:story", "supported", "supported", "supported", "supported", "Binds v1 child journal with inode/dev/pinned_identity fence; promotes staged receipts and holds unknown launch."),
    ("initiative:obligation", "supported", "supported", "supported", "supported", "Reconciles original obligation handoff; holds unknown effects."),
    ("initiative:gate", "supported", "unsupported", "unsupported", "supported", "Read-only gate evaluation projection; never grants delivery authorization."),
)


def _serialize_planner_writer(func):
    @wraps(func)
    def locked(sensei_root, run_namespace, *args, **kwargs):
        rdir = run_directory(Path(sensei_root), MANAGER_PRODUCT, run_namespace)
        locator = rdir / "checkpoints" / LOCATOR_FILENAME
        if locator.exists() and _read_json(locator).get("store_kind") == "planner_draft":
            # Projection refresh re-enters on the current writer's thread;
            # an independent refresh must refuse while that writer is active.
            with planner_writer(rdir):
                return func(sensei_root, run_namespace, *args, **kwargs)
        return func(sensei_root, run_namespace, *args, **kwargs)
    return locked


def _serialize_planner_bind(func):
    @wraps(func)
    def locked(sensei_root, *, repository_id, native_run_id, **kwargs):
        for name in ("planner_draft", "planner_receipt", "planner_source_request", "design_snapshot",
                     "story_snapshots", "ticket_snapshots"):
            if kwargs.get(name) is not None:
                require_export_clean(kwargs[name], destination="manager:workspace-bind")
        rdir = run_directory(Path(sensei_root), MANAGER_PRODUCT, derive_run_namespace(native_run_id, repository_id))
        locator = rdir / "checkpoints" / LOCATOR_FILENAME
        if (kwargs.get("planner_draft") is not None or
                (locator.exists() and _read_json(locator).get("store_kind") == "planner_draft")):
            init_workspace_root(sensei_root)
            rdir.mkdir(parents=True, exist_ok=True)
            with planner_writer(rdir):
                ckpt = rdir / "checkpoints"
                require(not (ckpt / PLANNER_JOURNAL).exists(),
                        "planner_attempt_unsettled", "Cannot rebind an unfinished planner operation.", 3)
                if (rdir / RUN_MANIFEST_FILENAME).exists():
                    manifest = validate_run_manifest(_read_json(rdir / RUN_MANIFEST_FILENAME))
                    require(
                        manifest["native_store"]["kind"] == "planner_draft"
                        and manifest["authority_mode"] == "native_authoritative"
                        and manifest["repository_id"] == repository_id
                        and manifest["native_run_id"] == native_run_id
                        and kwargs.get("planner_draft") == _read_json(ckpt / PLANNER_DRAFT_FILENAME)
                        and not any(kwargs.get(arg) for arg in (
                            "journal_path", "adopt", "design_snapshot", "story_snapshots", "ticket_snapshots"
                        )),
                        "planner_already_bound", "Use resume for a different draft or inputs on an existing planner run.", 3,
                    )
                    receipt = kwargs.get("planner_receipt")
                    require(
                        receipt is None or (
                            (ckpt / PLANNER_RECEIPT_FILENAME).exists()
                            and receipt == _read_json(ckpt / PLANNER_RECEIPT_FILENAME)
                        ),
                        "planner_already_bound", "Cannot replace the retained receipt on an existing planner run.", 3,
                    )
                    rev_meta = _read_json(ckpt / PLANNER_REVISION_FILENAME)
                    request = kwargs.get("planner_source_request")
                    inline = kwargs.get("inline_prompts")
                    require(
                        (request is None or request == _load_stored_planner_request(rdir, rev_meta))
                        and (inline is None or _inline_prompts_digest(inline) == rev_meta.get("inline_prompts_sha256")),
                        "planner_already_bound", "Cannot replace retained planner inputs by rebinding.", 3,
                    )
                    synced = sync_manager_exports(sensei_root, manifest["run_namespace"])
                    return {
                        "workspace_id": manifest["workspace_id"], "run_namespace": manifest["run_namespace"],
                        "run_dir": str(rdir), "manifest": synced["manifest"],
                        "effect_counts": synced["effect_counts"],
                    }
                return func(sensei_root, repository_id=repository_id, native_run_id=native_run_id, **kwargs)
        return func(sensei_root, repository_id=repository_id, native_run_id=native_run_id, **kwargs)
    return locked


def manager_workspace_capabilities() -> dict[str, Any]:
    """Return ManagerSensei's normative v1 workspace capability matrix."""
    doc = {
        "schema": SCHEMA_CAPABILITIES,
        "contract_version": CONTRACT_VERSION,
        "product": MANAGER_PRODUCT,
        "product_version": __version__,
        "authoritative_store": "initiative.sqlite(v2) + bound child *.sqlite(v1) / standalone workflow v1; bound planner native attempt journal",
        "supports_standalone_without_peers": True,
        "stages": [
            {
                "stage_id": sid,
                "inspect": insp,
                "reconcile": rec,
                "resume": res,
                "replay": rep,
                "hold": "supported",
                "read_only_copy_resumable": False,
                "notes": notes,
            }
            for sid, insp, rec, res, rep, notes in _MANAGER_STAGES
        ],
        "unsupported_lanes": [
            "mid_provider_call_resume",
            "cross_tool_peer_dispatch",
            "read_only_copy_as_writer",
            "actions_cache_as_authority",
            "shared_network_sqlite_as_authority",
            "relocated_unverified_child_journal_replacement",
            "unobservable_hosted_job_resume",
        ],
    }
    return validate_capability_matrix(doc)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, obj: Any) -> None:
    _atomic_write_bytes(path, canonical(obj) + b"\n")


def _write_immutable_blob(rdir: Path, content: bytes) -> tuple[str, int]:
    digest = hashlib.sha256(content).hexdigest()
    blob_path = rdir / "artifacts" / "sha256" / digest
    blob_path.parent.mkdir(parents=True, exist_ok=True)
    if blob_path.exists():
        require(not blob_path.is_symlink(), "unsafe_workspace_path", f"Blob path must not be symlink: {digest}.", 3)
        existing = blob_path.read_bytes()
        require(existing == content, "artifact_digest_mismatch", f"Existing blob collision for {digest}.", 3)
    else:
        _atomic_write_bytes(blob_path, content)
    return digest, len(content)


def _artifact_ref(
    rdir: Path,
    content: bytes,
    *,
    kind: str,
    producer_run_id: str,
    schema_version: str,
    subject_ref: str,
    classification: str,
    provenance: str,
    media_type: str = "application/json",
) -> dict[str, Any]:
    if current_privacy() is not None:
        if media_type != "application/json":
            raise PrivacyRefusal()
        try:
            packet = parse(content)
        except (Refusal, ValueError, RecursionError):
            raise PrivacyRefusal() from None
        require_export_clean(packet, destination="manager:workspace-artifact")
    digest, size = _write_immutable_blob(rdir, content)
    ref = {
        "schema": SCHEMA_ARTIFACT_REF,
        "sha256": digest,
        "bytes": size,
        "media_type": media_type,
        "relative_path": f"artifacts/sha256/{digest}",
        "kind": kind,
        "producer": MANAGER_PRODUCT,
        "producer_run_id": producer_run_id,
        "schema_version": schema_version,
        "subject_ref": subject_ref,
        "classification": classification,
        "provenance": provenance,
        "contains_secrets": False,
        "contains_raw_prompt": False,
    }
    return validate_artifact_ref(ref, run_dir=rdir, verify_bytes=True)


def _read_json(path: Path) -> Any:
    require(path.exists() and not path.is_symlink(), "invalid_workspace_root", f"Required file missing or symlink: {path}.", 3)
    return parse(path.read_bytes())


def _safe_filename_token(value: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in value)[:64] or "item"


def _stat_journal(path: Path) -> dict[str, Any]:
    p, st = check_journal_path(path)
    require(st is not None, "journal_missing", f"Journal does not exist: {p}.", 3)
    assert st is not None
    resolved = p.resolve()
    rst = os.lstat(resolved)
    require(not stat.S_ISLNK(rst.st_mode) and stat.S_ISREG(rst.st_mode), "unsafe_path", "Journal must be a regular non-symlink file.", 3)
    version = journal_user_version(resolved)
    return {
        "path": str(resolved),
        "dev": int(rst.st_dev),
        "ino": int(rst.st_ino),
        "user_version": version,
        "pinned_identity": journal_identity(resolved),
        "file_sha256": _file_sha256(resolved),
        "bytes": int(rst.st_size),
    }


def _open_ro_sqlite(path: Path) -> sqlite3.Connection:
    uri = f"file:{urllib.parse.quote(str(path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _fire_fault(fault_hook: Callable[[str], None] | None, window: str) -> None:
    if fault_hook is not None:
        fault_hook(window)


def init_workspace_root(
    sensei_root: str | Path,
    *,
    workspace_id: str | None = None,
    backend_kind: str = "local_private_fs",
    backend_ref: str | None = "local:private-dir",
    durable_across_job_loss: bool = False,
    single_writer_fenced: bool = True,
) -> dict[str, Any]:
    """Initialize or verify <sensei-root>/workspace.v1.json atomically."""
    root = Path(sensei_root)
    require(not root.is_symlink(), "unsafe_workspace_path", "Workspace root must not be a symlink.", 3)
    root.mkdir(parents=True, exist_ok=True)
    ws_path = root / WORKSPACE_ROOT_FILENAME
    if ws_path.exists() or ws_path.is_symlink():
        existing = validate_workspace_root_manifest(_read_json(ws_path))
        if workspace_id is not None:
            require(
                existing["workspace_id"] == workspace_id,
                "workspace_id_mismatch",
                f"Existing workspace_id {existing['workspace_id']!r} does not match requested {workspace_id!r}.",
                3,
            )
        return existing

    ws_id = workspace_id or f"ws-{hashlib.sha256(str(root.resolve()).encode('utf-8')).hexdigest()[:16]}"
    doc = {
        "schema": SCHEMA_ROOT,
        "contract_version": CONTRACT_VERSION,
        "layout_version": WORKSPACE_LAYOUT_VERSION,
        "workspace_id": ws_id,
        "created_at": now(),
        "authority_model": "per_product_native_owner",
        "storage_backend": {
            "kind": backend_kind,
            "durable_across_job_loss": durable_across_job_loss,
            "single_writer_fenced": single_writer_fenced,
            "authoritative_eligible": backend_kind != "unavailable",
            "backend_ref": backend_ref,
        },
        "privacy_policy": {
            "shared_exports_redacted": True,
            "forbid_secrets": True,
            "forbid_raw_prompts": True,
            "allow_private_logs": False,
        },
        "retention_policy": {
            "keep_all_originals": True,
            "retain_unknown_effects": True,
            "retain_pending_operations": True,
            "retain_allowances": True,
            "min_retention_days": 30,
        },
    }
    validate_workspace_root_manifest(doc)
    fd = os.open(ws_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(canonical(doc) + b"\n")
    except BaseException:
        ws_path.unlink(missing_ok=True)
        raise
    return doc


def _read_root_manifest(sensei_root: str | Path) -> dict[str, Any]:
    root = Path(sensei_root)
    require(root.is_dir() and not root.is_symlink(), "unsafe_workspace_path", "Workspace root must be a regular directory.", 3)
    return validate_workspace_root_manifest(_read_json(root / WORKSPACE_ROOT_FILENAME))


def _record_snapshot(
    rdir: Path,
    *,
    schema: str,
    subdir: str,
    workspace_id: str,
    run_namespace: str,
    native_run_id: str,
    record_id: str,
    revision: int,
    subject_ref: str,
    provenance: str,
    payload: dict[str, Any],
    title: str | None = None,
    external_ref: str | None = None,
) -> dict[str, Any]:
    raw = canonical(payload) + b"\n"
    aref = _artifact_ref(
        rdir,
        raw,
        kind=subdir,
        producer_run_id=native_run_id,
        schema_version=schema,
        subject_ref=subject_ref,
        classification="immutable_snapshot",
        provenance=provenance,
    )
    snap = {
        "schema": schema,
        "contract_version": CONTRACT_VERSION,
        "workspace_id": workspace_id,
        "product": MANAGER_PRODUCT,
        "run_namespace": run_namespace,
        "record_id": record_id,
        "revision": revision,
        "subject_ref": subject_ref,
        "provenance": provenance,
        "title": title,
        "external_ref": external_ref,
        "artifact_ref": aref,
        "mutates_native_authority": False,
        "redacted": True,
        "recorded_at": now(),
    }
    validate_snapshot_record(snap, run_dir=rdir, verify_bytes=True)
    snap_path = rdir / subdir / f"{_safe_filename_token(record_id)}.rev{revision}.{aref['sha256'][:12]}.json"
    _atomic_write_json(snap_path, snap)
    return snap


def _subject_ref_from_v2(conn: sqlite3.Connection) -> tuple[str, int, str, dict[str, Any] | None]:
    meta = conn.execute("SELECT * FROM initiative_meta WHERE id=1").fetchone()
    if meta is None:
        return sha({"empty": True}), 0, "uninitialized", None
    rev_row = conn.execute(
        "SELECT plan_json, effective_plan_digest FROM plan_revision WHERE plan_revision=?",
        (meta["active_revision"],),
    ).fetchone()
    plan = json.loads(rev_row["plan_json"]) if rev_row is not None else None
    eff = meta["active_effective_digest"]
    return eff, int(meta["active_revision"]), meta["initiative_id"], plan


def _subject_ref_from_v1(conn: sqlite3.Connection) -> tuple[str, int, str, dict[str, Any] | None]:
    tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('native_workflow', 'workflow')").fetchone()
    if tbl is None:
        return sha({"empty": True}), 0, "workflow-empty", None
    if tbl[0] == "native_workflow":
        row = conn.execute("SELECT plan, revision FROM native_workflow WHERE id=1").fetchone()
    elif tbl[0] == "workflow":
        row = conn.execute("SELECT plan, revision FROM workflow WHERE id=1").fetchone()
    else:
        return sha({"empty": True}), 0, "workflow-empty", None
    if row is None:
        return sha({"empty": True}), 0, "workflow-empty", None
    plan = json.loads(row["plan"])
    wf_id = str(plan.get("workflow_id") or "workflow")
    return sha(plan), int(row["revision"]), wf_id, plan


_BUILTIN_PLANNER_STAGES: tuple[str, ...] = ("product", "architect", "tech_lead")
_PLANNER_OPEN_ITEM_KEYS: dict[str, str] = {
    "product": "unresolved_questions",
    "architect": "behavior_impact_questions",
    "tech_lead": "integration_conflicts",
}


def _extract_overlay_stage_metadata(
    persona_overlay: dict[str, Any] | Path | str | None,
    *,
    planner_config: dict[str, Any] | None = None,
    inline_prompts: dict[str, str] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], str] | None:
    """Validate overlay, return (ordered stage metadata, overlay_sha256) using planner_personas."""
    if persona_overlay is None:
        return None
    doc, _base_dir, ov_sha = load_persona_overlay(persona_overlay)
    if planner_config is not None:
        wf = resolve_effective_planning_workflow(
            planner_config,
            persona_overlay=persona_overlay,
            inline_prompts=inline_prompts,
            env=env,
            require_credentials=False,
        )
        return (
            [
                {
                    "stage_id": st.stage_id,
                    "kind": st.kind,
                    "optional": st.optional,
                    "role": st.role,
                    "deliver_to": st.deliver_to,
                }
                for st in wf.stages
            ],
            str(wf.overlay_sha256 or ov_sha),
        )
    adds = doc.get("add") or []
    for spec in adds:
        if spec.get("before") not in ("architect", "tech_lead"):
            raise Refusal(
                "invalid_persona_graph",
                f"Unsupported placement for specialist {spec.get('id')!r}: before must be 'architect' or 'tech_lead'.",
                2,
            )
    before_arch = [s for s in adds if s.get("before") == "architect"]
    before_tl = [s for s in adds if s.get("before") == "tech_lead"]
    meta: list[dict[str, Any]] = [
        {"stage_id": "product", "kind": "builtin", "optional": False, "role": "Product Manager"}
    ]
    for s in before_arch:
        meta.append({
            "stage_id": str(s["id"]),
            "kind": str(s.get("kind") or "advice/v1"),
            "optional": bool(s.get("optional", False)),
            "role": str(s.get("role") or s["id"]),
        })
    meta.append({"stage_id": "architect", "kind": "builtin", "optional": False, "role": "System Architect"})
    for s in before_tl:
        meta.append({
            "stage_id": str(s["id"]),
            "kind": str(s.get("kind") or "advice/v1"),
            "optional": bool(s.get("optional", False)),
            "role": str(s.get("role") or s["id"]),
        })
    meta.append({"stage_id": "tech_lead", "kind": "builtin", "optional": False, "role": "Tech Lead"})
    return meta, ov_sha


def _inline_prompts_digest(inline_prompts: dict[str, str] | None) -> str | None:
    if inline_prompts is None:
        return None
    require(
        isinstance(inline_prompts, dict),
        "invalid_persona_overlay",
        "inline_prompts must be a mapping of relative paths to text.",
        2,
    )
    require(
        bool(inline_prompts),
        "invalid_cli",
        "inline_prompts must not be empty when supplied.",
        2,
    )
    hashed: dict[str, str] = {}
    for k, v in sorted(inline_prompts.items()):
        require(
            isinstance(k, str) and bool(k.strip()) and isinstance(v, str) and bool(v.strip()),
            "invalid_persona_overlay",
            "inline_prompts entries must have non-empty string keys and values.",
            2,
        )
        hashed[k] = hashlib.sha256(v.strip().encode("utf-8")).hexdigest()
    return sha(hashed)


def _resolve_planner_stage_order(
    draft: dict[str, Any],
    *,
    receipt: dict[str, Any] | None = None,
    configured_stages: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> tuple[list[str], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Resolve effective execution order, stage metadata, and receipt entries for all configured personas.

    Precedence: ``draft["effective_recipe"]["stages"]`` is authoritative for ordering when
    present; subsequent sources (``draft["ordered_stages"]``, ``draft["stage_order"]``,
    ``receipt["ordered_stages"]``, ``configured_stages``) never reorder already-placed
    stages and only insert missing stages before their next known successor.
    """
    stage_meta: dict[str, dict[str, Any]] = {}
    stage_receipts_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(receipt, dict):
        for sr in receipt.get("stage_receipts") or ():
            if isinstance(sr, dict) and isinstance(sr.get("stage"), str) and sr["stage"].strip():
                stage_receipts_by_id[sr["stage"].strip()] = sr

    def _register_entry(entry: Any) -> str | None:
        if isinstance(entry, str) and entry.strip():
            sid = entry.strip()
            stage_meta.setdefault(sid, {})
            return sid
        if isinstance(entry, dict):
            raw_id = entry.get("stage_id") or entry.get("id") or entry.get("stage")
            if isinstance(raw_id, str) and raw_id.strip():
                sid = raw_id.strip()
                existing = stage_meta.setdefault(sid, {})
                for key in ("optional", "kind", "role", "deliver_to"):
                    if key in entry and key not in existing:
                        existing[key] = entry[key]
                return sid
        return None

    ordered: list[str] = []

    def _add_unique(sid: str | None) -> None:
        if sid and sid != "compile" and sid not in ordered:
            ordered.append(sid)

    def _merge_ordered(seq: list[str]) -> None:
        """Union seq into ordered while preserving relative position before known successors."""
        for idx, sid in enumerate(seq):
            if not sid or sid == "compile" or sid in ordered:
                continue
            insert_at: int | None = None
            for nxt in seq[idx + 1:]:
                if nxt in ordered:
                    insert_at = ordered.index(nxt)
                    break
            if insert_at is not None:
                ordered.insert(insert_at, sid)
            else:
                ordered.append(sid)

    eff_recipe = draft.get("effective_recipe")
    eff_stages = eff_recipe.get("stages") if isinstance(eff_recipe, dict) else None
    sources: list[Any] = [
        eff_stages,
        draft.get("ordered_stages"),
        draft.get("stage_order"),
        receipt.get("ordered_stages") if isinstance(receipt, dict) else None,
        configured_stages,
    ]
    # Populate metadata from all structured sources first so optional flags are never lost.
    if isinstance(eff_stages, list):
        for item in eff_stages:
            _register_entry(item)
    if configured_stages is not None:
        for item in configured_stages:
            _register_entry(item)

    # Union/merge all authoritative order sources rather than breaking on the first non-empty one (RS-68FF8F).
    for src in sources:
        if isinstance(src, (list, tuple)) and src:
            ids: list[str] = []
            for item in src:
                sid = _register_entry(item)
                if sid and sid != "compile":
                    ids.append(sid)
            _merge_ordered(ids)

    if not ordered:
        for builtin in _BUILTIN_PLANNER_STAGES:
            _add_unique(_register_entry(builtin))

    stages = draft.get("stages")
    if isinstance(stages, dict):
        # Preserve stage_receipts order before sorting any remaining draft stage keys.
        for sid in stage_receipts_by_id:
            if sid in stages:
                _add_unique(_register_entry(sid))
        for sid in sorted(stages.keys()):
            if isinstance(sid, str):
                row = stages[sid]
                # A skip has no artifact and cannot revive a persona removed
                # from the explicit effective recipe/receipt.
                if sid not in ordered and isinstance(row, dict) and row.get("status") == "optional_skipped":
                    continue
                _add_unique(_register_entry(sid))

    for sid in stage_receipts_by_id:
        _add_unique(_register_entry(sid))

    # Gate held_at_stage fallback so an older receipt naming a removed persona cannot emit a phantom checkpoint (RS-E6798F).
    held_stage = receipt.get("held_at_stage") if isinstance(receipt, dict) else None
    if isinstance(held_stage, str) and held_stage.strip():
        hs = held_stage.strip()
        known_draft_stages = set(stages.keys()) if isinstance(stages, dict) else set()
        if (
            hs in stage_meta
            or hs in stage_receipts_by_id
            or hs in known_draft_stages
            or (not configured_stages and hs in _BUILTIN_PLANNER_STAGES)
        ):
            _add_unique(_register_entry(hs))

    return ordered, stage_meta, stage_receipts_by_id


def _has_open_clarifications(stage_name: str, artifact: dict[str, Any]) -> bool:
    key = _PLANNER_OPEN_ITEM_KEYS.get(stage_name, "questions")
    items = artifact.get(key)
    return isinstance(items, list) and len(items) > 0


def _planner_stage_artifact_digest(draft: dict[str, Any] | None, stage_id: str) -> str | None:
    if not isinstance(draft, dict):
        return None
    stages = draft.get("stages")
    if not isinstance(stages, dict):
        return None
    rec = stages.get(stage_id)
    if not isinstance(rec, dict):
        return None
    dig = rec.get("artifact_sha256")
    if isinstance(dig, str) and len(dig) == 64:
        return dig
    art = rec.get("artifact")
    if isinstance(art, dict):
        return sha(art)
    return None


def _extract_inline_prompts_indicator(
    planner_draft: dict[str, Any] | None,
    planner_receipt: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """Detect whether a planner draft/receipt indicates inline_prompts were used and extract any digest."""
    found_flag = False
    found_sha: str | None = None
    for doc in (planner_draft, planner_receipt):
        if not isinstance(doc, dict):
            continue
        sha_val = doc.get("inline_prompts_sha256")
        if isinstance(sha_val, str) and sha_val.strip():
            found_flag = True
            found_sha = sha_val.strip()
        if doc.get("inline_prompts_used") is True:
            found_flag = True
        stages = doc.get("stages")
        if isinstance(stages, dict):
            for rec in stages.values():
                if not isinstance(rec, dict):
                    continue
                if rec.get("inline_prompts_used") is True:
                    found_flag = True
                rec_sha = rec.get("inline_prompts_sha256")
                if isinstance(rec_sha, str) and rec_sha.strip():
                    found_flag = True
                    if found_sha is None:
                        found_sha = rec_sha.strip()
    return found_flag, found_sha


def _planner_draft_progressed(
    prior_draft: dict[str, Any],
    next_draft: dict[str, Any],
    *,
    prior_receipt: dict[str, Any] | None = None,
    next_receipt: dict[str, Any] | None = None,
) -> bool:
    """Return True iff next_draft/next_receipt progressed in artifacts, stage status/reason, plan digest, or hold state."""
    prior_stages = prior_draft.get("stages") if isinstance(prior_draft.get("stages"), dict) else {}
    next_stages = next_draft.get("stages") if isinstance(next_draft.get("stages"), dict) else {}
    for sid in next_stages:
        next_dig = _planner_stage_artifact_digest(next_draft, sid)
        prior_dig = _planner_stage_artifact_digest(prior_draft, sid)
        if next_dig is not None and next_dig != prior_dig:
            return True
        next_rec = next_stages.get(sid)
        prior_rec = prior_stages.get(sid)
        if isinstance(next_rec, dict):
            next_meta = (next_rec.get("status"), next_rec.get("reason"))
            prior_meta = (prior_rec.get("status"), prior_rec.get("reason")) if isinstance(prior_rec, dict) else (None, None)
            if next_meta != (None, None) and next_meta != prior_meta:
                return True
    if next_draft.get("effective_plan_digest") != prior_draft.get("effective_plan_digest"):
        return True
    # Also treat receipt status / held_at_stage / non-ok stage_receipt transitions as progress
    # (e.g., pending -> held without producing an artifact digest), while identical repeated
    # holds stay non-progressing.
    if isinstance(next_receipt, dict):
        def _receipt_progress_key(rcpt: dict[str, Any] | None) -> tuple[Any, ...]:
            if not isinstance(rcpt, dict):
                return (None, None, ())
            non_ok_states = tuple(
                sorted(
                    (str(sr.get("stage") or ""), str(sr.get("status") or ""), str(sr.get("reason") or ""))
                    for sr in (rcpt.get("stage_receipts") or ())
                    if isinstance(sr, dict) and sr.get("status") not in (None, "ok")
                )
            )
            return (rcpt.get("status"), rcpt.get("held_at_stage"), non_ok_states)

        if _receipt_progress_key(next_receipt) != _receipt_progress_key(prior_receipt):
            return True
    return False


def _planner_checkpoint_state_key(ckpt: dict[str, Any]) -> tuple[Any, ...]:
    out_shas = tuple(
        str(ref.get("sha256") or "")
        for ref in (ckpt.get("output_refs") or ())
        if isinstance(ref, dict)
    )
    return (
        ckpt.get("execution_state"),
        ckpt.get("effect_certainty"),
        ckpt.get("acknowledgment_state"),
        ckpt.get("next_safe_action"),
        ckpt.get("redacted_reason"),
        out_shas,
    )


def _load_stored_planner_request(rdir: Path, rev_meta: dict[str, Any]) -> dict[str, Any] | None:
    req_sha = rev_meta.get("source_request_ref")
    if req_sha is None:
        return None
    require(
        type(req_sha) is str and bool(HEX.fullmatch(req_sha)),
        "artifact_digest_mismatch",
        "Stored source_request_ref in planner-revision.json is not a valid SHA-256 digest.",
        3,
    )
    blob_path = rdir / "artifacts" / "sha256" / req_sha
    require(
        blob_path.exists() or blob_path.is_symlink(),
        "artifact_missing",
        f"Stored planner source_request artifact missing: {req_sha}.",
        3,
    )
    raw = _read_bytes_no_symlink(blob_path, anchor=rdir)
    actual_sha = hashlib.sha256(raw).hexdigest()
    require(
        actual_sha == req_sha,
        "artifact_digest_mismatch",
        f"Stored planner source_request digest mismatch: expected {req_sha}, got {actual_sha}.",
        3,
    )
    try:
        parsed = parse(raw)
    except Refusal as exc:
        raise Refusal(
            "invalid_workspace_contract",
            f"Stored planner source_request artifact is not valid JSON: {exc.message}",
            3,
        ) from exc
    except Exception as exc:
        raise Refusal(
            "invalid_workspace_contract",
            f"Stored planner source_request artifact could not be parsed ({type(exc).__name__}).",
            3,
        ) from exc
    require(
        isinstance(parsed, dict),
        "invalid_workspace_contract",
        "Stored planner source_request artifact must be a JSON object.",
        3,
    )
    return parsed


def _write_planner_draft_artifacts(
    rdir: Path,
    *,
    workspace_id: str,
    run_namespace: str,
    native_run_id: str,
    revision: int,
    draft: dict[str, Any],
    receipt: dict[str, Any] | None = None,
    source_request: dict[str, Any] | None = None,
    clarifications: dict[str, Any] | None = None,
    configured_stages: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    repository_id: str | None = None,
    inline_prompts_sha256: str | None = None,
    prior_revision: int | None = None,
    authority_mode: str = "native_authoritative",
    writer_eligibility: str = "eligible_native_owner",
) -> dict[str, Any]:
    require(type(draft) is dict and draft.get("schema") == PLANNER_DRAFT_SCHEMA, "invalid_workspace_contract", f"Expected {PLANNER_DRAFT_SCHEMA} draft.")
    src_sha = draft.get("source_requirement_sha256")
    require(type(src_sha) is str and len(src_sha) == 64, "invalid_workspace_contract", "Draft missing source_requirement_sha256.")
    eff = draft.get("effective_plan_digest")
    subject_ref = eff if (isinstance(eff, str) and len(eff) == 64) else src_sha

    stage_order, stage_meta, stage_receipts_by_id = _resolve_planner_stage_order(
        draft,
        receipt=receipt,
        configured_stages=configured_stages,
    )

    for document in (draft, receipt, source_request, clarifications):
        if document is not None:
            require_export_clean(document, destination="manager:workspace-planner")

    # Persist canonical draft & optional receipt inside checkpoints/ (Manager-owned).
    ckpt_dir = rdir / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(ckpt_dir / PLANNER_DRAFT_FILENAME, draft)
    if receipt is not None:
        _atomic_write_json(ckpt_dir / PLANNER_RECEIPT_FILENAME, receipt)
    rev_meta: dict[str, Any] = {
        "revision": revision,
        "subject_ref": subject_ref,
        "source_requirement_sha256": src_sha,
        "effective_plan_digest": eff,
        "ordered_stages": list(stage_order),
        "recorded_at": now(),
    }
    if inline_prompts_sha256 is not None:
        rev_meta["inline_prompts_sha256"] = inline_prompts_sha256
    if source_request is not None:
        req_ref = _artifact_ref(
            rdir,
            canonical(source_request) + b"\n",
            kind="planner_source_request",
            producer_run_id=native_run_id,
            schema_version="sensei.manager.initiative.request/1.0",
            subject_ref=subject_ref,
            classification="immutable_snapshot",
            provenance="operator_supplied",
        )
        rev_meta["source_request_ref"] = req_ref["sha256"]
    if clarifications is not None:
        clr_ref = _artifact_ref(
            rdir,
            canonical(clarifications) + b"\n",
            kind="owner_decision",
            producer_run_id=native_run_id,
            schema_version="sensei.manager.clarifications/1.0",
            subject_ref=subject_ref,
            classification="immutable_snapshot",
            provenance="owner_decision",
        )
        rev_meta["clarifications_ref"] = clr_ref["sha256"]
    _atomic_write_json(ckpt_dir / PLANNER_REVISION_FILENAME, rev_meta)

    stages = draft.get("stages") if isinstance(draft.get("stages"), dict) else {}
    receipt_status = receipt.get("status") if isinstance(receipt, dict) else None
    held_at_stage = receipt.get("held_at_stage") if isinstance(receipt, dict) else None
    has_compiled = isinstance(draft.get("compiled_plan"), dict)
    repo_id = repository_id or str((source_request or {}).get("repository") or native_run_id)
    effective_writer_elig = "inspect_only" if authority_mode == "read_only_replica" else writer_eligibility

    events: list[dict[str, Any]] = []
    prev_ev_id: str | None = None
    seq = revision * 100
    prev_out_ref: dict[str, Any] | None = None
    any_held = False
    for st_name in stage_order:
        seq += 1
        safe_stage = _safe_filename_token(st_name)
        rec = stages.get(st_name)
        art = rec.get("artifact") if (isinstance(rec, dict) and isinstance(rec.get("artifact"), dict)) else None
        sr = stage_receipts_by_id.get(st_name) or {}
        meta = stage_meta.get(st_name) or {}
        is_optional = bool(meta.get("optional", False))
        stage_id = f"planner:{st_name}"
        op_id = f"planner:{native_run_id}:{st_name}:rev{revision}"[:128]
        out_refs: list[dict[str, Any]] = []
        ev_art_refs: list[str] = []

        is_explicit_held = (receipt_status == "needs_owner_clarification" and held_at_stage == st_name) or (
            isinstance(rec, dict) and rec.get("status") == "held"
        )
        is_open_held = art is not None and _has_open_clarifications(st_name, art)
        is_skipped_receipt = sr.get("status") == "optional_skipped" or (
            isinstance(rec, dict) and rec.get("status") in ("optional_skipped", "skipped")
        )

        if art is not None:
            out_ref = _artifact_ref(
                rdir,
                canonical(art) + b"\n",
                kind=f"planner_{safe_stage}_artifact"[:64],
                producer_run_id=native_run_id,
                schema_version=str(art.get("schema") or f"{st_name}/v1")[:128],
                subject_ref=subject_ref,
                classification="redacted_export",
                provenance="manager_planner",
            )
            out_refs = [out_ref]
            ev_art_refs = [out_ref["sha256"]]
            if is_explicit_held or is_open_held:
                any_held = True
                exec_st = "completed"
                eff_cert = "not_requested"
                ack_st = "acknowledged"
                nxt_act = "hold"
                ev_kind = f"planner.{safe_stage}.held.v1"
                reason = f"Planner stage {st_name} held for owner clarification; zero approvals granted."
                summary = f"Planner stage {st_name} held for owner clarification (rev {revision})."
            else:
                exec_st = "completed"
                eff_cert = "not_requested"
                ack_st = "acknowledged"
                nxt_act = "replay"
                ev_kind = f"planner.{safe_stage}.completed.v1"
                reason = f"Planner stage {st_name} artifact verified; zero approvals granted."
                summary = f"Planner stage {st_name} artifact exported (rev {revision})."
        elif is_explicit_held:
            any_held = True
            exec_st = "unknown"
            eff_cert = "unknown"
            ack_st = "unknown"
            nxt_act = "hold"
            ev_kind = f"planner.{safe_stage}.held.v1"
            reason = f"Planner stage {st_name} held without verified artifact; zero approvals granted."
            summary = f"Planner stage {st_name} held (rev {revision})."
        elif is_skipped_receipt:
            skip_reason = str(sr.get("reason") or (rec.get("reason") if isinstance(rec, dict) else None) or "optional_skipped")
            rejected = (rec or {}).get("received_rejections", 0)
            attempted = type(rejected) is int and rejected > 0
            exec_st = "failed" if attempted else "not_started"
            eff_cert = "confirmed" if attempted else "not_sent"
            ack_st = "acknowledged" if attempted else "not_sent"
            nxt_act = "inspect"
            ev_kind = f"planner.{safe_stage}.skipped.v1"
            reason = (f"Optional planner stage {st_name} skipped ({skip_reason}); "
                      f"{rejected if attempted else 0} received rejections; zero approvals granted.")
            summary = f"Optional planner stage {st_name} skipped ({skip_reason}, rev {revision})."
        elif is_optional and has_compiled:
            exec_st = "not_started"
            eff_cert = "not_requested"
            ack_st = "not_started"
            nxt_act = "inspect"
            ev_kind = f"planner.{safe_stage}.skipped.v1"
            reason = f"Optional planner stage {st_name} absent from completed draft; zero approvals granted."
            summary = f"Optional planner stage {st_name} absent/skipped (rev {revision})."
        else:
            exec_st = "not_started"
            eff_cert = "not_requested"
            ack_st = "not_started"
            nxt_act = "inspect" if authority_mode == "read_only_replica" else "resume"
            ev_kind = f"planner.{safe_stage}.pending.v1"
            label = "Optional planner stage" if is_optional else "Planner stage"
            reason = f"{label} {st_name} not yet executed; eligible for resume."
            summary = f"{label} {st_name} pending (rev {revision})."

        ckpt = {
            "schema": SCHEMA_CHECKPOINT,
            "contract_version": CONTRACT_VERSION,
            "workspace_id": workspace_id,
            "product": MANAGER_PRODUCT,
            "repository_id": repo_id,
            "run_id": native_run_id,
            "run_namespace": run_namespace,
            "stage_id": stage_id,
            "story_id": None,
            "revision": revision,
            "subject_ref": subject_ref,
            "input_refs": [prev_out_ref] if prev_out_ref is not None else [],
            "output_refs": out_refs,
            "native_operation_id": op_id,
            "native_sequence": seq,
            "correlation_id": f"corr:{native_run_id}",
            "execution_state": exec_st,
            "effect_certainty": eff_cert,
            "acknowledgment_state": ack_st,
            "next_safe_action": nxt_act,
            "authority_mode": authority_mode,
            "writer_eligibility": effective_writer_elig,
            "freshness": {"mode": "fresh_readback", "observed_at": now()},
            "record_authority": "immutable_export",
            "redacted_reason": reason[:512],
            "contains_secrets": False,
            "contains_raw_prompt": False,
            "recorded_at": now(),
        }
        validate_checkpoint(ckpt, run_dir=rdir, verify_bytes=True)
        # Always retain a complete per-revision checkpoint snapshot so
        # `workspace inspect --stage-id planner:<id> --revision <N>` stays accurate,
        # while suppressing duplicate skipped/pending event log entries across revisions.
        _atomic_write_json(ckpt_dir / f"planner_{safe_stage}.rev{revision}.checkpoint.json", ckpt)
        skip_duplicate_event = False
        if prior_revision is not None and ev_kind.endswith((".skipped.v1", ".pending.v1")):
            prior_ckpt_path = ckpt_dir / f"planner_{safe_stage}.rev{prior_revision}.checkpoint.json"
            if prior_ckpt_path.exists() and not prior_ckpt_path.is_symlink():
                prior_ckpt = parse(prior_ckpt_path.read_bytes())
                if isinstance(prior_ckpt, dict) and _planner_checkpoint_state_key(prior_ckpt) == _planner_checkpoint_state_key(ckpt):
                    skip_duplicate_event = True
        if not skip_duplicate_event:
            ev_id = f"ev-planner-{safe_stage}-r{revision}-s{seq}"[:128]
            ev = {
                "schema": SCHEMA_EVENT,
                "contract_version": CONTRACT_VERSION,
                "workspace_id": workspace_id,
                "product": MANAGER_PRODUCT,
                "run_id": native_run_id,
                "run_namespace": run_namespace,
                "event_id": ev_id,
                "native_sequence": seq,
                "event_kind": ev_kind[:128],
                "stage_id": stage_id,
                "revision": revision,
                "subject_ref": subject_ref,
                "correlation_id": f"corr:{native_run_id}",
                "causal_parent_event_ids": [prev_ev_id] if prev_ev_id else [],
                "native_operation_id": op_id,
                "artifact_refs": ev_art_refs,
                "acknowledgment_state": ack_st,
                "next_safe_action": nxt_act,
                "summary": summary[:512],
                "emitted_at": now(),
                "record_authority": "immutable_export",
                "contains_secrets": False,
                "contains_raw_prompt": False,
            }
            validate_event(ev)
            events.append(ev)
            prev_ev_id = ev_id
        if out_refs:
            prev_out_ref = out_refs[0]

    seq += 1
    if has_compiled:
        plan_ref = _artifact_ref(
            rdir,
            canonical(draft["compiled_plan"]) + b"\n",
            kind="planner_compiled_plan",
            producer_run_id=native_run_id,
            schema_version=str(draft["compiled_plan"].get("schema") or "sensei.manager.initiative.plan/1.0"),
            subject_ref=subject_ref,
            classification="redacted_export",
            provenance="manager_planner",
        )
        c_out_refs = [plan_ref]
        c_ev_refs = [plan_ref["sha256"]]
        c_exec = "completed"
        c_eff = "not_requested"
        c_ack = "acknowledged"
        c_nxt = "replay"
        c_ev_kind = "planner.compiled.v1"
        c_reason = "Compiled initiative plan draft (delivery_authorized=false; zero approvals granted)."
        c_summary = f"Compiled draft plan exported (rev {revision}, no approvals)."
    elif any_held or receipt_status == "needs_owner_clarification":
        c_out_refs = []
        c_ev_refs = []
        c_exec = "not_started"
        c_eff = "not_requested"
        c_ack = "not_started"
        c_nxt = "hold"
        c_ev_kind = "planner.compile.held.v1"
        c_reason = "Compilation held awaiting owner clarification on upstream planner stage; zero approvals granted."
        c_summary = f"Draft plan compilation held (rev {revision}, awaiting clarification)."
    else:
        c_out_refs = []
        c_ev_refs = []
        c_exec = "not_started"
        c_eff = "not_requested"
        c_ack = "not_started"
        c_nxt = "inspect" if authority_mode == "read_only_replica" else "resume"
        c_ev_kind = "planner.compile.pending.v1"
        c_reason = "Compilation pending completion of upstream planner stages; zero approvals granted."
        c_summary = f"Draft plan compilation pending (rev {revision})."

    compile_op_id = f"planner:{native_run_id}:compile:rev{revision}"[:128]
    ckpt = {
        "schema": SCHEMA_CHECKPOINT,
        "contract_version": CONTRACT_VERSION,
        "workspace_id": workspace_id,
        "product": MANAGER_PRODUCT,
        "repository_id": repo_id,
        "run_id": native_run_id,
        "run_namespace": run_namespace,
        "stage_id": "planner:compile",
        "story_id": None,
        "revision": revision,
        "subject_ref": subject_ref,
        "input_refs": [prev_out_ref] if prev_out_ref is not None else [],
        "output_refs": c_out_refs,
        "native_operation_id": compile_op_id,
        "native_sequence": seq,
        "correlation_id": f"corr:{native_run_id}",
        "execution_state": c_exec,
        "effect_certainty": c_eff,
        "acknowledgment_state": c_ack,
        "next_safe_action": c_nxt,
        "authority_mode": authority_mode,
        "writer_eligibility": effective_writer_elig,
        "freshness": {"mode": "fresh_readback", "observed_at": now()},
        "record_authority": "immutable_export",
        "redacted_reason": c_reason[:512],
        "contains_secrets": False,
        "contains_raw_prompt": False,
        "recorded_at": now(),
    }
    validate_checkpoint(ckpt, run_dir=rdir, verify_bytes=True)
    _atomic_write_json(ckpt_dir / f"planner_compile.rev{revision}.checkpoint.json", ckpt)
    ev_id = f"ev-planner-compile-r{revision}-s{seq}"[:128]
    ev = {
        "schema": SCHEMA_EVENT,
        "contract_version": CONTRACT_VERSION,
        "workspace_id": workspace_id,
        "product": MANAGER_PRODUCT,
        "run_id": native_run_id,
        "run_namespace": run_namespace,
        "event_id": ev_id,
        "native_sequence": seq,
        "event_kind": c_ev_kind,
        "stage_id": "planner:compile",
        "revision": revision,
        "subject_ref": subject_ref,
        "correlation_id": f"corr:{native_run_id}",
        "causal_parent_event_ids": [prev_ev_id] if prev_ev_id else [],
        "native_operation_id": compile_op_id,
        "artifact_refs": c_ev_refs,
        "acknowledgment_state": c_ack,
        "next_safe_action": c_nxt,
        "summary": c_summary[:512],
        "emitted_at": now(),
        "record_authority": "immutable_export",
        "contains_secrets": False,
        "contains_raw_prompt": False,
    }
    validate_event(ev)
    events.append(ev)

    return {"subject_ref": subject_ref, "events": events, "revision": revision, "stage_order": stage_order}


def _persist_planner_resume(
    root: Path,
    rdir: Path,
    *,
    workspace_id: str,
    run_namespace: str,
    manifest: dict[str, Any],
    new_rev: int,
    prior_rev: int,
    draft: dict[str, Any],
    receipt: dict[str, Any] | None,
    planner_request: dict[str, Any],
    clarifications: dict[str, Any] | None,
    configured_stages: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    inline_prompts_sha256: str | None = None,
    original_events: bytes | None = None,
) -> dict[str, Any]:
    """Failure-safe single persistence helper for planner resume revisions (completed or held)."""
    ckpt_dir = rdir / "checkpoints"
    status_dir = rdir / "status"
    manifest_path = rdir / RUN_MANIFEST_FILENAME
    events_path = rdir / "events" / "events.jsonl"
    tracked_files: list[Path] = [
        manifest_path,
        events_path,
        ckpt_dir / PLANNER_DRAFT_FILENAME,
        ckpt_dir / PLANNER_RECEIPT_FILENAME,
        ckpt_dir / PLANNER_REVISION_FILENAME,
    ]
    if ckpt_dir.exists():
        tracked_files.extend(sorted(ckpt_dir.glob(f"planner_*.rev{new_rev}.checkpoint.json")))
    if status_dir.exists():
        tracked_files.extend(sorted(p for p in status_dir.rglob("*") if p.is_file() and not p.is_symlink()))
    snapshots: dict[Path, bytes | None] = {
        p: (p.read_bytes() if (p.exists() and not p.is_symlink()) else None)
        for p in tracked_files
    }
    try:
        p_out = _write_planner_draft_artifacts(
            rdir,
            workspace_id=workspace_id,
            run_namespace=run_namespace,
            native_run_id=manifest["native_run_id"],
            revision=new_rev,
            draft=draft,
            receipt=receipt,
            source_request=planner_request,
            clarifications=clarifications,
            configured_stages=configured_stages,
            repository_id=manifest["repository_id"],
            inline_prompts_sha256=inline_prompts_sha256,
            prior_revision=prior_rev,
        )
        if p_out["events"] or original_events is not None:
            existing_bytes = (original_events if original_events is not None else snapshots[events_path]) or b""
            _atomic_write_bytes(events_path, existing_bytes + b"".join(canonical(e) + b"\n" for e in p_out["events"]))
        manifest["subject_ref"] = p_out["subject_ref"]
        manifest["admitted_revision"] = new_rev
        manifest["updated_at"] = now()
        validate_run_manifest(manifest)
        _atomic_write_json(manifest_path, manifest)
        return sync_manager_exports(root, run_namespace)
    except BaseException:
        for path, old_bytes in snapshots.items():
            if old_bytes is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write_bytes(path, old_bytes)
        if ckpt_dir.exists():
            for ckpt_file in ckpt_dir.glob(f"planner_*.rev{new_rev}.checkpoint.json"):
                if ckpt_file not in snapshots:
                    ckpt_file.unlink(missing_ok=True)
        if status_dir.exists():
            for st_file in list(status_dir.rglob("*")):
                if st_file.is_file() and not st_file.is_symlink() and st_file not in snapshots:
                    st_file.unlink(missing_ok=True)
        raise


def _flush_planner_projection(rdir: Path, revision: int) -> None:
    """Retire the native receipt only after its published representation is durable."""
    ckpt = rdir / "checkpoints"
    files = {
        rdir / RUN_MANIFEST_FILENAME, rdir / "events" / "events.jsonl",
        *(ckpt / name for name in (PLANNER_DRAFT_FILENAME, PLANNER_RECEIPT_FILENAME, PLANNER_REVISION_FILENAME)),
    }
    for path in ckpt.glob(f"planner_*.rev{revision}.checkpoint.json"):
        files.add(path)
        checkpoint = validate_checkpoint(_read_json(path), run_dir=rdir, verify_bytes=True)
        for ref in (*checkpoint["input_refs"], *checkpoint["output_refs"]):
            files.add(rdir / ref["relative_path"])
    revision_doc = _read_json(ckpt / PLANNER_REVISION_FILENAME)
    for key in ("source_request_ref", "clarifications_ref"):
        digest = revision_doc.get(key)
        if digest is not None:
            require(isinstance(digest, str) and bool(HEX.fullmatch(digest)),
                    "invalid_workspace_contract", "Bad planner revision artifact digest.", 3)
            files.add(rdir / "artifacts" / "sha256" / digest)
    dirs = {rdir, rdir / "artifacts", *(p.parent for p in files)}
    for path in sorted(files) + sorted(dirs, key=lambda p: (-len(p.parts), str(p))):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _planner_projection_kind(result: dict, draft: dict, receipt: dict, exit_code: int) -> str:
    """Differentiate a verified pipeline plan from an intermediate checkpoint."""
    require(draft.get("schema") == PLANNER_DRAFT_SCHEMA, "invalid_workspace_contract",
            "Planner recovery needs a versioned draft.", 3)
    plan = draft.get("compiled_plan")
    if exit_code != 0:
        require(plan is None and not result.get("valid"), "invalid_workspace_contract",
                "A held planner revision cannot publish a compiled plan.", 3)
        return "held_draft"
    if result.get("valid") is True:
        require(isinstance(plan, dict) and plan == result.get("plan"), "invalid_workspace_contract",
                "A successful full planner revision must bind its compiled plan.", 3)
        return "compiled_plan"
    require(
        plan is None and result.get("plan") is None
        and receipt.get("status") in ("stage_completed", "stage_skipped", "replayed"),
        "invalid_workspace_contract", "A successful intermediate revision needs a scoped stage receipt.", 3,
    )
    return "stage_draft"


def _recover_planner_projection(
    root: Path, rdir: Path, manifest: dict, publication: dict, *,
    planner_request: dict, clarifications: dict | None,
    configured_stages: list[dict] | None, inline_prompts_sha256: str | None,
    journal_evidence: dict | None = None,
) -> dict:
    """Rebuild a sealed projection only while the original planner writer holds the fence."""
    require(
        publication["kind"] == _planner_projection_kind(
            publication["result"], publication["draft"], publication["receipt"], publication["exit_code"],
        ),
        "planner_revision_unsettled", "Sealed planner result and checkpoint kind disagree.", 3,
    )
    require_saved_privacy(publication["draft"])
    require_saved_provider(publication["draft"])
    restore_evidence(publication["draft"], journal_evidence, sealed=True)
    require_export_clean(publication["draft"], destination="manager:workspace-planner")
    require_export_clean(publication["receipt"], destination="manager:workspace-planner")
    before_rev = publication["previous_revision"]
    next_rev = publication["revision"]
    current = manifest["admitted_revision"]
    require(current in (before_rev, next_rev), "planner_revision_unsettled",
            "Cannot project a saved planner result over a different revision.", 3)
    existing = (rdir / "events" / "events.jsonl").read_bytes()
    prefix = existing[:publication["event_bytes"]]
    require(hashlib.sha256(prefix).hexdigest() == publication["event_sha256"],
            "planner_revision_unsettled", "Original planner event history changed during interrupted projection.", 3)
    # A projection writes this single revision's events atomically after its
    # checkpoints. Never erase or duplicate unrelated events during replay.
    tail = existing[len(prefix):]
    require(not tail or tail.endswith(b"\n"), "planner_revision_unsettled",
            "A partial event follows the sealed planner history.", 3)
    try:
        suffix = [validate_event(parse(line)) for line in tail.splitlines()]
        for event in suffix:
            stage = event["stage_id"].removeprefix("planner:")
            seq = event["native_sequence"]
            expected_id = f"ev-planner-{_safe_filename_token(stage)}-r{next_rev}-s{seq}"[:128]
            require(
                event["revision"] == next_rev
                and event["workspace_id"] == manifest["workspace_id"]
                and event["run_namespace"] == manifest["run_namespace"]
                and event["run_id"] == manifest["native_run_id"]
                and event["product"] == MANAGER_PRODUCT
                and event["stage_id"].startswith("planner:")
                and event["event_kind"].startswith("planner.")
                and event["event_id"] == expected_id,
                "planner_revision_unsettled", "Unrelated events follow the sealed planner history.", 3,
            )
        seqs = [event["native_sequence"] for event in suffix]
        require(seqs == sorted(set(seqs)), "planner_revision_unsettled",
                "The interrupted projection has out-of-order or duplicate events.", 3)
    except Refusal as exc:
        raise Refusal("planner_revision_unsettled",
                      "The interrupted projection has invalid or unrelated events; holding.", 3) from exc
    if current == next_rev:
        ckpt = rdir / "checkpoints"
        revision = _read_json(ckpt / PLANNER_REVISION_FILENAME)
        require(
            _read_json(ckpt / PLANNER_DRAFT_FILENAME) == publication["draft"]
            and _read_json(ckpt / PLANNER_RECEIPT_FILENAME) == publication["receipt"]
            and revision.get("revision") == next_rev
            and revision.get("subject_ref") == manifest["subject_ref"],
            "planner_revision_unsettled", "Completed planner revision does not match its sealed result.", 3,
        )
        return sync_manager_exports(root, manifest["run_namespace"])
    return _persist_planner_resume(
        root, rdir, workspace_id=manifest["workspace_id"], run_namespace=manifest["run_namespace"],
        manifest=manifest, new_rev=next_rev, prior_rev=before_rev,
        draft=publication["draft"], receipt=publication["receipt"],
        planner_request=planner_request, clarifications=clarifications,
        configured_stages=configured_stages, inline_prompts_sha256=inline_prompts_sha256,
        original_events=prefix,
    )


@_serialize_planner_bind
def bind_manager_run(
    sensei_root: str | Path,
    *,
    repository_id: str,
    native_run_id: str,
    journal_path: str | Path | None = None,
    adopt: bool = False,
    planner_draft: dict[str, Any] | None = None,
    planner_receipt: dict[str, Any] | None = None,
    planner_source_request: dict[str, Any] | None = None,
    inline_prompts: dict[str, str] | None = None,
    design_snapshot: dict[str, Any] | None = None,
    story_snapshots: list[dict[str, Any]] | None = None,
    ticket_snapshots: list[dict[str, Any]] | None = None,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Bind a new or existing Manager journal / planner draft into the #124 workspace."""
    root = Path(sensei_root)
    ws_manifest = init_workspace_root(root)
    ws_id = ws_manifest["workspace_id"]
    run_ns = derive_run_namespace(native_run_id, repository_id)
    rdir = run_directory(root, MANAGER_PRODUCT, run_ns)

    # Guard against namespace alias collisions if manifest already exists.
    manifest_path = rdir / RUN_MANIFEST_FILENAME
    if manifest_path.exists():
        existing_m = validate_run_manifest(_read_json(manifest_path))
        require(
            existing_m["repository_id"] == repository_id
            and existing_m["native_run_id"] == native_run_id
            and existing_m["product"] == MANAGER_PRODUCT,
            "run_namespace_collision",
            f"Run namespace {run_ns} already binds a different run.",
            3,
        )

    for sub in RUN_SUBDIRS:
        (rdir / sub).mkdir(parents=True, exist_ok=True)
    (rdir / "artifacts" / "sha256").mkdir(parents=True, exist_ok=True)

    # If adopting an existing journal, mark incomplete until finalized so interrupted adoption can roll back cleanly.
    marker_path = rdir / ADOPTION_INCOMPLETE_MARKER
    if adopt:
        marker_path.write_text(f"adopting:{native_run_id}\n", encoding="utf-8")
    _fire_fault(fault_hook, "after_adoption_marker")

    if journal_path is not None:
        jinfo = _stat_journal(Path(journal_path))
        version = jinfo["user_version"]
        require(version in (1, 2), "unsupported_journal", f"Unsupported Manager journal user_version {version}.", 3)
        conn = _open_ro_sqlite(Path(jinfo["path"]))
        try:
            if version == 2:
                subject_ref, rev, init_id, plan = _subject_ref_from_v2(conn)
                store_kind = "sqlite_v2"
            else:
                subject_ref, rev, init_id, plan = _subject_ref_from_v1(conn)
                store_kind = "sqlite_v1"
        finally:
            conn.close()
        auth_mode = "adopted_native" if adopt else "native_authoritative"
        locator = {
            "mode": auth_mode,
            "store_kind": store_kind,
            "journal_path": jinfo["path"],
            "dev": jinfo["dev"],
            "ino": jinfo["ino"],
            "user_version": version,
            "pinned_identity": jinfo["pinned_identity"],
            "initial_file_sha256": jinfo["file_sha256"],
            "adopted_at": now() if adopt else None,
        }
        native_store = {
            "kind": store_kind,
            "locator": jinfo["path"] if adopt else f"checkpoints/{Path(jinfo['path']).name}",
            "native_schema_version": f"sqlite_user_version:{version}",
            "identity_sha256": hashlib.sha256(jinfo["pinned_identity"].encode("utf-8")).hexdigest(),
            "inode": jinfo["ino"],
            "device": jinfo["dev"],
            "adopted_from": jinfo["path"] if adopt else None,
        }
        story_id = None
        if isinstance(plan, dict) and isinstance(plan.get("stories"), list) and len(plan["stories"]) == 1:
            story_id = plan["stories"][0].get("story_id")
    elif planner_draft is not None:
        src_sha = str(planner_draft.get("source_requirement_sha256") or sha(planner_draft))
        eff = planner_draft.get("effective_plan_digest")
        subject_ref = eff if (isinstance(eff, str) and len(eff) == 64) else src_sha
        rev = 1
        init_id = str((planner_draft.get("compiled_plan") or {}).get("initiative_id") or native_run_id)
        auth_mode = "native_authoritative"
        locator = {
            "mode": "planner_draft",
            "store_kind": "planner_draft",
            "draft_file": f"checkpoints/{PLANNER_DRAFT_FILENAME}",
            "revision": rev,
            "source_requirement_sha256": src_sha,
        }
        native_store = {
            "kind": "planner_draft",
            "locator": f"checkpoints/{PLANNER_DRAFT_FILENAME}",
            "native_schema_version": PLANNER_DRAFT_SCHEMA,
            "identity_sha256": src_sha,
            "inode": None,
            "device": None,
            "adopted_from": None,
        }
        story_id = None
    else:
        raise Refusal("invalid_cli", "Provide either journal_path or planner_draft to bind a Manager run.", 2)

    _fire_fault(fault_hook, "before_manifest_write")

    _atomic_write_json(rdir / "checkpoints" / LOCATOR_FILENAME, locator)

    ts = now()
    manifest = {
        "schema": SCHEMA_RUN_MANIFEST,
        "contract_version": CONTRACT_VERSION,
        "layout_version": WORKSPACE_LAYOUT_VERSION,
        "workspace_id": ws_id,
        "product": MANAGER_PRODUCT,
        "repository_id": repository_id,
        "native_run_id": native_run_id,
        "run_namespace": run_ns,
        "story_id": story_id,
        "initiative_id": init_id,
        "ticket_refs": [],
        "subject_ref": subject_ref,
        "admitted_revision": rev,
        "authority_mode": auth_mode,
        "writer_eligibility": "eligible_native_owner",
        "freshness": {"mode": "fresh_readback", "observed_at": ts},
        "storage_backend": copy.deepcopy(ws_manifest["storage_backend"]),
        "native_store": native_store,
        "schema_versions": {
            "checkpoint": SCHEMA_CHECKPOINT,
            "event": SCHEMA_EVENT,
            "artifact_ref": SCHEMA_ARTIFACT_REF,
            "native_receipt": "sensei.manager.initiative.receipt/1.0",
        },
        "created_at": ts,
        "updated_at": ts,
        "record_authority": "immutable_export",
        "contains_secrets": False,
        "contains_raw_prompt": False,
    }
    validate_run_manifest(manifest)
    _atomic_write_json(manifest_path, manifest)

    if design_snapshot is not None:
        _record_snapshot(
            rdir,
            schema=SCHEMA_DESIGN,
            subdir="design",
            workspace_id=ws_id,
            run_namespace=run_ns,
            native_run_id=native_run_id,
            record_id=str(design_snapshot.get("record_id") or f"DES-{native_run_id}"),
            revision=int(design_snapshot.get("revision") or 1),
            subject_ref=subject_ref,
            provenance=str(design_snapshot.get("provenance") or "operator_supplied"),
            payload=design_snapshot["payload"] if isinstance(design_snapshot.get("payload"), dict) else design_snapshot,
            title=design_snapshot.get("title"),
        )
    for st_snap in story_snapshots or ():
        _record_snapshot(
            rdir,
            schema=SCHEMA_STORY,
            subdir="stories",
            workspace_id=ws_id,
            run_namespace=run_ns,
            native_run_id=native_run_id,
            record_id=str(st_snap.get("record_id") or st_snap.get("story_id") or "S1"),
            revision=int(st_snap.get("revision") or 1),
            subject_ref=subject_ref,
            provenance=str(st_snap.get("provenance") or "manager_planner"),
            payload=st_snap["payload"] if isinstance(st_snap.get("payload"), dict) else st_snap,
            title=st_snap.get("title"),
        )
    ticket_refs: list[str] = []
    for tk_snap in ticket_snapshots or ():
        ext_ref = tk_snap.get("external_ref")
        if isinstance(ext_ref, str) and ext_ref:
            ticket_refs.append(ext_ref)
        _record_snapshot(
            rdir,
            schema=SCHEMA_TICKET,
            subdir="tickets",
            workspace_id=ws_id,
            run_namespace=run_ns,
            native_run_id=native_run_id,
            record_id=str(tk_snap.get("record_id") or "T-1"),
            revision=int(tk_snap.get("revision") or 1),
            subject_ref=subject_ref,
            provenance=str(tk_snap.get("provenance") or "operator_supplied"),
            payload=tk_snap["payload"] if isinstance(tk_snap.get("payload"), dict) else tk_snap,
            title=tk_snap.get("title"),
            external_ref=ext_ref,
        )
    if ticket_refs:
        manifest["ticket_refs"] = ticket_refs
        _atomic_write_json(manifest_path, manifest)

    if planner_draft is not None:
        incoming_inline_sha = _inline_prompts_digest(inline_prompts)
        needs_inline, declared_inline_sha = _extract_inline_prompts_indicator(planner_draft, planner_receipt)
        if declared_inline_sha is not None:
            require(
                bool(HEX.fullmatch(declared_inline_sha)),
                "invalid_workspace_contract",
                "Declared inline_prompts_sha256 is not a valid SHA-256 digest.",
                3,
            )
            require(
                incoming_inline_sha is not None,
                "invalid_cli",
                "Planner draft declares inline_prompts_sha256; pass inline_prompts to bind.",
                2,
            )
            require(
                incoming_inline_sha == declared_inline_sha,
                "stale_subject_ref",
                "Supplied inline_prompts digest does not match declared inline_prompts_sha256.",
                3,
            )
        elif needs_inline and incoming_inline_sha is None:
            raise Refusal(
                "invalid_cli",
                "Planner draft indicates inline_prompts were used; pass inline_prompts to bind.",
                2,
            )
        p_out = _write_planner_draft_artifacts(
            rdir,
            workspace_id=ws_id,
            run_namespace=run_ns,
            native_run_id=native_run_id,
            revision=1,
            draft=planner_draft,
            receipt=planner_receipt,
            source_request=planner_source_request,
            repository_id=repository_id,
            inline_prompts_sha256=incoming_inline_sha,
        )
        events_path = rdir / "events" / "events.jsonl"
        _atomic_write_bytes(events_path, b"".join(canonical(e) + b"\n" for e in p_out["events"]))

    if marker_path.exists():
        marker_path.unlink()

    synced = sync_manager_exports(root, run_ns)
    return {
        "workspace_id": ws_id,
        "run_namespace": run_ns,
        "run_dir": str(rdir),
        "manifest": synced["manifest"],
        "effect_counts": synced["effect_counts"],
    }


def _verify_native_locator(locator: dict[str, Any], manifest: dict[str, Any]) -> tuple[bool, str | None, dict[str, Any] | None]:
    if locator.get("store_kind") == "planner_draft":
        return True, None, None
    jp = locator.get("journal_path")
    if not isinstance(jp, str) or not jp:
        return False, "journal_missing", None
    p = Path(jp)
    try:
        current = _stat_journal(p)
    except Refusal as exc:
        return False, exc.code, None
    if current["dev"] != locator.get("dev") or current["ino"] != locator.get("ino"):
        return False, "native_journal_identity_mismatch", current
    if current["pinned_identity"] != locator.get("pinned_identity"):
        return False, "native_journal_identity_mismatch", current
    if current["user_version"] != locator.get("user_version"):
        return False, "unsupported_journal", current
    return True, None, current


def _collect_v2_exports(
    conn: sqlite3.Connection,
    rdir: Path,
    *,
    ws_id: str,
    manifest: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """Read v2 initiative.sqlite read-only and project immutable exports, checkpoints, and events."""
    repo_id = manifest["repository_id"]
    run_id = manifest["native_run_id"]
    run_ns = manifest["run_namespace"]
    subject_ref, active_rev, init_id, active_plan = _subject_ref_from_v2(conn)
    issues: list[dict[str, Any]] = []

    plan_refs: dict[int, dict] = {}

    def export_plan(revision: int, subject: str) -> dict:
        if revision not in plan_refs:
            row = conn.execute("SELECT plan_json FROM plan_revision WHERE plan_revision=?", (revision,)).fetchone()
            require(row is not None, "stale_subject_ref", "Original admitted revision is missing.", 3)
            plan = json.loads(row["plan_json"])
            plan_refs[revision] = _artifact_ref(
                rdir, canonical(plan) + b"\n", kind="initiative_plan", producer_run_id=run_id,
                schema_version=str(plan.get("schema") or "sensei.manager.initiative.plan/1.0"),
                subject_ref=subject, classification="redacted_export", provenance="native_owner",
            )
        return plan_refs[revision]

    if active_plan is not None:
        export_plan(active_rev, subject_ref)

    # Verify all bound child journals strictly against original dev/ino/pinned_identity.
    child_rows = [dict(r) for r in conn.execute("SELECT * FROM child_binding ORDER BY story_id, story_revision").fetchall()]
    bad_children: dict[tuple[str, int], str] = {}
    for ch in child_rows:
        try:
            verify_child_journal(ch)
        except Refusal as exc:
            bad_children[(ch["story_id"], int(ch["story_revision"]))] = exc.code
            issues.append({
                "code": exc.code,
                "story_id": ch["story_id"],
                "story_revision": int(ch["story_revision"]),
                "message": exc.message,
            })

    handoff_rows = [dict(r) for r in conn.execute("SELECT * FROM handoff ORDER BY created_seq ASC").fetchall()]
    approval_rows = [dict(r) for r in conn.execute("SELECT * FROM approval_history ORDER BY id ASC").fetchall()]
    evidence_rows = [dict(r) for r in conn.execute("SELECT * FROM evidence ORDER BY recorded_seq ASC").fetchall()]
    ledger_rows = [dict(r) for r in conn.execute("SELECT * FROM budget_ledger ORDER BY id ASC").fetchall()]
    op_rows = [dict(r) for r in conn.execute("SELECT command_id, kind, payload_digest, seq FROM operation ORDER BY seq ASC").fetchall()]
    event_rows = [dict(r) for r in conn.execute("SELECT seq, operation_id, kind, timestamp, payload_json FROM event ORDER BY seq ASC").fetchall()]
    lock_row = conn.execute("SELECT * FROM writer_lock WHERE id=1").fetchone()

    ev_by_handoff = {e["handoff_id"]: e for e in evidence_rows if e.get("handoff_id")}
    checkpoints: list[dict[str, Any]] = []
    origins = event_plan_bindings(conn, handoff_rows) if handoff_rows else {}
    for hr in handoff_rows:
        hid = hr["handoff_id"]
        st_id = hr["story_id"]
        plan_rev, original_subject = origins[hr["created_seq"]]
        st_rev = int(hr["story_revision"]) if hr["story_revision"] is not None else plan_rev
        step_kind = handoff_step(hr)
        stage_id = f"initiative:{step_kind}"
        ds = hr["dispatch_state"]
        state = hr["state"]
        child_bad = bad_children.get((st_id, st_rev)) if st_id else None

        if child_bad is not None:
            ack = "unknown"
            exec_st = "unknown"
            eff_cert = "unknown"
            nxt = "hold"
            w_elig = "held_requires_reconcile"
            reason = f"Child journal identity failed verification ({child_bad}); held."
        elif ds == "confirmed":
            ack = "acknowledged"
            exec_st = "completed" if state in ("passed", "failed") else ("cancelled" if state == "cancelled" else "unknown")
            eff_cert = "confirmed"
            nxt = "replay"
            w_elig = manifest["writer_eligibility"]
            reason = f"Native handoff {hid} confirmed ({state})."
        elif ds == "child_receipt_recorded":
            ack = "receipt_staged"
            exec_st = "completed"
            eff_cert = "pending"
            nxt = "resume" if manifest["writer_eligibility"] == "eligible_native_owner" else "inspect"
            w_elig = manifest["writer_eligibility"]
            reason = f"Child receipt staged for {hid}; eligible for local promotion without relaunch."
        elif ds in ("intent_committed", "child_reserved", "launch_claimed"):
            ack = "dispatched_unacknowledged" if ds == "launch_claimed" else "intent_committed"
            exec_st = "running"
            eff_cert = "pending"
            nxt = "reconcile"
            w_elig = manifest["writer_eligibility"]
            reason = f"Handoff {hid} at {ds}; reconcile original operation before any action."
        elif ds == "not_sent":
            ack = "not_sent"
            exec_st = "failed"
            eff_cert = "not_sent"
            nxt = "inspect"
            w_elig = manifest["writer_eligibility"]
            reason = f"Handoff {hid} confirmed not_sent."
        else:
            ack = "unknown"
            exec_st = "unknown"
            eff_cert = "unknown"
            nxt = "hold"
            w_elig = "held_requires_reconcile"
            reason = f"Handoff {hid} dispatch_state={ds}; held without replacement dispatch."

        if manifest["authority_mode"] == "read_only_replica":
            w_elig = "inspect_only"
            if nxt == "resume":
                nxt = "inspect"

        in_refs = [export_plan(plan_rev, original_subject)]
        out_refs: list[dict[str, Any]] = []
        ev_row = ev_by_handoff.get(hid)
        if ev_row is not None:
            rcpt_obj = json.loads(ev_row["receipt_json"])
            out_refs.append(
                _artifact_ref(
                    rdir,
                    canonical(rcpt_obj) + b"\n",
                    kind="native_receipt",
                    producer_run_id=run_id,
                    schema_version=str(rcpt_obj.get("schema") or "sensei.manager.initiative.receipt/1.0"),
                    subject_ref=original_subject,
                    classification="native_receipt_export",
                    provenance="native_owner",
                )
            )
        elif hr["receipt_sha256"]:
            arow = conn.execute("SELECT content FROM artifact WHERE sha256=?", (hr["receipt_sha256"],)).fetchone()
            if arow is not None:
                out_refs.append(
                    _artifact_ref(
                        rdir,
                        bytes(arow["content"]),
                        kind="staged_receipt",
                        producer_run_id=run_id,
                        schema_version="sensei.manager.initiative.receipt/1.0",
                        subject_ref=original_subject,
                        classification="native_receipt_export",
                        provenance="native_owner",
                    )
                )

        ckpt = {
            "schema": SCHEMA_CHECKPOINT,
            "contract_version": CONTRACT_VERSION,
            "workspace_id": ws_id,
            "product": MANAGER_PRODUCT,
            "repository_id": repo_id,
            "run_id": run_id,
            "run_namespace": run_ns,
            "stage_id": stage_id,
            "story_id": st_id,
            "revision": st_rev,
            "subject_ref": original_subject,
            "input_refs": in_refs,
            "output_refs": out_refs,
            "native_operation_id": hid,
            "native_sequence": int(hr["updated_seq"]),
            "correlation_id": f"init:{init_id}",
            "execution_state": exec_st,
            "effect_certainty": eff_cert,
            "acknowledgment_state": ack,
            "next_safe_action": nxt,
            "authority_mode": manifest["authority_mode"],
            "writer_eligibility": w_elig,
            "freshness": dict(manifest["freshness"]),
            "record_authority": "immutable_export",
            "redacted_reason": reason[:512],
            "contains_secrets": False,
            "contains_raw_prompt": False,
            "recorded_at": now(),
        }
        validate_checkpoint(ckpt, run_dir=rdir, verify_bytes=True)
        checkpoints.append(ckpt)

    # Export causal native-sequenced events.
    bad_story_ids = {sid for (sid, _rev) in bad_children}
    handoff_story_map = {hr["handoff_id"]: hr["story_id"] for hr in handoff_rows}
    events: list[dict[str, Any]] = []
    prev_ev_id: str | None = None
    for er in event_rows:
        seq = int(er["seq"])
        kind = str(er["kind"])
        payload = initiative_event_payload(er["payload_json"])
        ev_id = f"ev-m-{seq}"
        hid = payload.get("handoff_id") or er["operation_id"]
        art_refs: list[str] = []
        if isinstance(payload.get("receipt_sha256"), str):
            rsha = payload["receipt_sha256"]
            if (rdir / "artifacts" / "sha256" / rsha).exists():
                art_refs.append(rsha)
        ev_story = payload.get("story_id") or handoff_story_map.get(hid)
        if ev_story in bad_story_ids:
            ack, nxt = "unknown", "hold"
        elif kind == "initiative.receipt_recorded.v1":
            ack, nxt = "acknowledged", "replay"
        elif kind == "initiative.child_receipt_staged.v1":
            ack, nxt = "receipt_staged", "resume"
        elif kind in ("initiative.advance.intent.v1", "initiative.child_bound.v1"):
            ack, nxt = "intent_committed", "reconcile"
        elif kind == "initiative.launch_claimed.v1":
            ack, nxt = "dispatched_unacknowledged", "reconcile"
        elif "unknown" in kind or "hold" in kind:
            ack, nxt = "unknown", "hold"
        else:
            ack, nxt = "acknowledged", "inspect"
        if manifest["authority_mode"] == "read_only_replica" and nxt == "resume":
            nxt = "inspect"

        stage_label = f"initiative:{payload['step']}" if payload.get("step") else ("initiative:story" if payload.get("story_id") else "initiative:admit")
        ev = {
            "schema": SCHEMA_EVENT,
            "contract_version": CONTRACT_VERSION,
            "workspace_id": ws_id,
            "product": MANAGER_PRODUCT,
            "run_id": run_id,
            "run_namespace": run_ns,
            "event_id": ev_id,
            "native_sequence": seq,
            "event_kind": kind,
            "stage_id": stage_label,
            "revision": active_rev,
            "subject_ref": subject_ref,
            "correlation_id": f"init:{init_id}",
            "causal_parent_event_ids": [prev_ev_id] if prev_ev_id else [],
            "native_operation_id": str(hid)[:128] if hid else None,
            "artifact_refs": art_refs,
            "acknowledgment_state": ack,
            "next_safe_action": nxt,
            "summary": f"{kind} (op={str(er['operation_id'])[:64]})"[:512],
            "emitted_at": str(er["timestamp"]),
            "record_authority": "immutable_export",
            "contains_secrets": False,
            "contains_raw_prompt": False,
        }
        validate_event(ev)
        events.append(ev)
        prev_ev_id = ev_id

    effect_counts = {
        "initiative_id": init_id,
        "active_revision": active_rev,
        "handoff_count": len(handoff_rows),
        "reservation_count": sum(1 for lr in ledger_rows if lr["status"] in ("reserved", "consumed", "charged", "unknown")),
        "charged_handoffs": sum(int(lr["handoffs_delta"]) for lr in ledger_rows if lr["status"] in ("consumed", "charged")),
        "reserved_handoffs": sum(int(lr["handoffs_delta"]) for lr in ledger_rows if lr["status"] == "reserved"),
        "unknown_effects": sum(1 for hr in handoff_rows if hr["dispatch_state"] == "unknown"),
        "approval_count": sum(1 for ar in approval_rows if ar["status"] == "active"),
        "evidence_count": len(evidence_rows),
        "operation_count": len(op_rows),
        "child_binding_count": len(child_rows),
        "writer_lock_held": lock_row is not None,
        "native_ids": {
            "handoff_ids": [hr["handoff_id"] for hr in handoff_rows],
            "command_ids": [op["command_id"] for op in op_rows],
            "evidence_ids": [ev["evidence_id"] for ev in evidence_rows],
            "child_workflow_ids": [ch["workflow_id"] for ch in child_rows],
        },
    }
    return checkpoints, events, effect_counts, issues


def _collect_v1_exports(
    conn: sqlite3.Connection,
    rdir: Path,
    *,
    ws_id: str,
    manifest: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    subject_ref, rev, wf_id, plan = _subject_ref_from_v1(conn)
    repo_id = manifest["repository_id"]
    run_id = manifest["native_run_id"]
    run_ns = manifest["run_namespace"]
    task_rows = [dict(r) for r in conn.execute("SELECT * FROM task ORDER BY id").fetchall()]
    event_rows = [dict(r) for r in conn.execute("SELECT seq, operation_id, kind, timestamp, payload FROM event ORDER BY seq ASC").fetchall()]
    checkpoints: list[dict[str, Any]] = []
    for idx, tr in enumerate(task_rows, 1):
        rcpt_state = tr.get("state")
        ack = "acknowledged" if tr.get("receipt") else ("dispatched_unacknowledged" if tr.get("active_operation") else "not_started")
        nxt = "replay" if tr.get("receipt") else ("reconcile" if tr.get("active_operation") else "inspect")
        ckpt = {
            "schema": SCHEMA_CHECKPOINT,
            "contract_version": CONTRACT_VERSION,
            "workspace_id": ws_id,
            "product": MANAGER_PRODUCT,
            "repository_id": repo_id,
            "run_id": run_id,
            "run_namespace": run_ns,
            "stage_id": f"workflow:{tr['id']}",
            "story_id": None,
            "revision": rev,
            "subject_ref": subject_ref,
            "input_refs": [],
            "output_refs": [],
            "native_operation_id": tr.get("active_operation") or f"task:{tr['id']}",
            "native_sequence": idx,
            "correlation_id": f"wf:{wf_id}",
            "execution_state": "completed" if rcpt_state in ("passed", "failed") else ("running" if tr.get("active_operation") else "not_started"),
            "effect_certainty": "confirmed" if tr.get("receipt") else ("pending" if tr.get("active_operation") else "not_requested"),
            "acknowledgment_state": ack,
            "next_safe_action": nxt,
            "authority_mode": manifest["authority_mode"],
            "writer_eligibility": manifest["writer_eligibility"],
            "freshness": dict(manifest["freshness"]),
            "record_authority": "immutable_export",
            "redacted_reason": f"Adopted v1 workflow task {tr['id']} state={rcpt_state}.",
            "contains_secrets": False,
            "contains_raw_prompt": False,
            "recorded_at": now(),
        }
        validate_checkpoint(ckpt, run_dir=rdir, verify_bytes=False)
        checkpoints.append(ckpt)
    events: list[dict[str, Any]] = []
    prev_ev_id: str | None = None
    for er in event_rows:
        seq = int(er["seq"])
        ev_id = f"ev-m-v1-{seq}"
        ev = {
            "schema": SCHEMA_EVENT,
            "contract_version": CONTRACT_VERSION,
            "workspace_id": ws_id,
            "product": MANAGER_PRODUCT,
            "run_id": run_id,
            "run_namespace": run_ns,
            "event_id": ev_id,
            "native_sequence": seq,
            "event_kind": str(er["kind"]),
            "stage_id": "workflow:event",
            "revision": rev,
            "subject_ref": subject_ref,
            "correlation_id": f"wf:{wf_id}",
            "causal_parent_event_ids": [prev_ev_id] if prev_ev_id else [],
            "native_operation_id": str(er["operation_id"])[:128],
            "artifact_refs": [],
            "acknowledgment_state": "acknowledged",
            "next_safe_action": "inspect",
            "summary": f"v1 {er['kind']} ({er['operation_id']})"[:512],
            "emitted_at": str(er["timestamp"]),
            "record_authority": "immutable_export",
            "contains_secrets": False,
            "contains_raw_prompt": False,
        }
        validate_event(ev)
        events.append(ev)
        prev_ev_id = ev_id
    effect_counts = {
        "workflow_id": wf_id,
        "active_revision": rev,
        "task_count": len(task_rows),
        "attempts_total": sum(int(tr["attempts"]) for tr in task_rows),
    }
    return checkpoints, events, effect_counts, []


@_serialize_planner_writer
def sync_manager_exports(
    sensei_root: str | Path,
    run_namespace: str,
    *,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Read native Manager store read-only and project immutable exports & disposable status."""
    root = Path(sensei_root)
    ws_manifest = _read_root_manifest(root)
    ws_id = ws_manifest["workspace_id"]
    rdir = run_directory(root, MANAGER_PRODUCT, run_namespace)
    manifest_path = rdir / RUN_MANIFEST_FILENAME
    manifest = validate_run_manifest(_read_json(manifest_path))
    locator = _read_json(rdir / "checkpoints" / LOCATOR_FILENAME)

    ok, err_code, _current = _verify_native_locator(locator, manifest)
    issues: list[dict[str, Any]] = []
    effect_counts: dict[str, Any] = {}
    checkpoints: list[dict[str, Any]] = []

    if locator.get("store_kind") == "planner_draft":
        draft_path = rdir / "checkpoints" / PLANNER_DRAFT_FILENAME
        receipt_path = rdir / "checkpoints" / PLANNER_RECEIPT_FILENAME
        if draft_path.exists():
            draft = _read_json(draft_path)
            receipt = _read_json(receipt_path) if receipt_path.exists() else None
            rev_path = rdir / "checkpoints" / PLANNER_REVISION_FILENAME
            current_rev = int(_read_json(rev_path).get("revision") or 1) if rev_path.exists() else None
            stage_order, _stage_meta, _sr = _resolve_planner_stage_order(draft, receipt=receipt)
            ckpt_dir = rdir / "checkpoints"
            # Scope sync validation to the current revision so pruned/stale historical
            # revision checkpoint files cannot abort read-only sync (RS-171239).
            if current_rev is not None:
                stage_ckpts = sorted(p.name for p in ckpt_dir.glob(f"planner_*.rev{current_rev}.checkpoint.json"))
            else:
                stage_ckpts = sorted(p.name for p in ckpt_dir.glob("planner_*.checkpoint.json"))
            checkpoints = [
                validate_checkpoint(_read_json(ckpt_dir / name), run_dir=rdir, verify_bytes=False)
                for name in stage_ckpts
            ]
            effect_counts = {
                "kind": "planner_draft",
                "source_requirement_sha256": draft.get("source_requirement_sha256"),
                "effective_plan_digest": draft.get("effective_plan_digest"),
                "stages_present": sorted((draft.get("stages") or {}).keys()),
                "configured_stages": stage_order,
                "checkpoint_files": stage_ckpts,
                "approvals_granted": 0,
            }
        if current_privacy() is not None:
            for path in sorted((rdir / "checkpoints").glob("*.checkpoint.json")):
                require_export_clean(_read_json(path), destination="manager:workspace-export")
            for event in _read_jsonl_events(rdir / "events"):
                require_export_clean(event, destination="manager:workspace-export")
            prior_derived = rebuild_derived_status(root, expected_workspace_id=ws_id, verify_artifacts=True)
            require_export_clean(prior_derived, destination="manager:workspace-export")
            require_export_clean(render_timeline_markdown(prior_derived), destination="manager:workspace-export")
        fresh_mode = "offline_archive" if manifest["authority_mode"] == "read_only_replica" else "fresh_readback"
        manifest["freshness"] = {"mode": fresh_mode, "observed_at": now()}
        manifest["updated_at"] = now()
        validate_run_manifest(manifest)
        _atomic_write_json(manifest_path, manifest)
    elif not ok:
        manifest["writer_eligibility"] = "inspect_only" if manifest["authority_mode"] == "read_only_replica" else "held_requires_reconcile"
        manifest["freshness"] = {"mode": "last_seen_export", "observed_at": now()}
        manifest["updated_at"] = now()
        validate_run_manifest(manifest)
        _atomic_write_json(manifest_path, manifest)
        issues.append({"code": err_code or "native_journal_unavailable", "message": "Native journal failed verification; exports left at last seen state."})
    else:
        conn = _open_ro_sqlite(Path(locator["journal_path"]))
        try:
            if locator["user_version"] == 2:
                try:
                    checkpoints, events, effect_counts, child_issues = _collect_v2_exports(
                        conn, rdir, ws_id=ws_id, manifest=manifest,
                    )
                except Refusal as exc:
                    # The prior projection is still available. Never guess its replacement.
                    raise Refusal(exc.code, f"Workspace export held. {exc.message}", exc.exit_code) from exc
                issues.extend(child_issues)
                subject_ref, active_rev, init_id, _ = _subject_ref_from_v2(conn)
            else:
                checkpoints, events, effect_counts, child_issues = _collect_v1_exports(conn, rdir, ws_id=ws_id, manifest=manifest)
                issues.extend(child_issues)
                subject_ref, active_rev, init_id, _ = _subject_ref_from_v1(conn)
        finally:
            conn.close()

        _fire_fault(fault_hook, "before_checkpoint_export")
        if current_privacy() is not None:
            for document in (*checkpoints, *events):
                require_export_clean(document, destination="manager:workspace-export")

        ckpt_dir = rdir / "checkpoints"
        for old in list(ckpt_dir.glob("*.checkpoint.json")):
            if old.name.startswith("planner_"):
                continue
            old.unlink()
        for ckpt in checkpoints:
            sname = _safe_filename_token(ckpt["stage_id"])
            oname = _safe_filename_token(ckpt["native_operation_id"] or f"seq{ckpt['native_sequence']}")
            _atomic_write_json(ckpt_dir / f"{sname}.{oname}.rev{ckpt['revision']}.checkpoint.json", ckpt)

        _fire_fault(fault_hook, "before_event_export")
        events_path = rdir / "events" / "events.jsonl"
        _atomic_write_bytes(events_path, b"".join(canonical(e) + b"\n" for e in events))

        manifest["subject_ref"] = subject_ref
        manifest["admitted_revision"] = active_rev
        manifest["initiative_id"] = init_id
        if manifest["authority_mode"] == "read_only_replica":
            manifest["writer_eligibility"] = "inspect_only"
            manifest["freshness"] = {"mode": "offline_archive", "observed_at": now()}
        elif any(i.get("code") == "child_identity_mismatch" for i in issues):
            manifest["writer_eligibility"] = "held_requires_reconcile"
            manifest["freshness"] = {"mode": "fresh_readback", "observed_at": now()}
        else:
            manifest["freshness"] = {"mode": "fresh_readback", "observed_at": now()}
        manifest["updated_at"] = now()
        validate_run_manifest(manifest)
        _atomic_write_json(manifest_path, manifest)

    _fire_fault(fault_hook, "before_derived_status")
    derived = rebuild_derived_status(root, expected_workspace_id=ws_id, verify_artifacts=True)
    timeline = render_timeline_markdown(derived)
    if current_privacy() is not None:
        require_export_clean(derived, destination="manager:workspace-export")
        require_export_clean(timeline, destination="manager:workspace-export")
    _atomic_write_json(rdir / "status" / DERIVED_STATUS_FILENAME, derived)
    _atomic_write_bytes(rdir / "status" / TIMELINE_MARKDOWN_FILENAME, timeline.encode("utf-8"))
    return {
        "manifest": manifest,
        "effect_counts": effect_counts,
        "issues": issues,
        "checkpoint_count": len(checkpoints),
        "derived_status": derived,
    }


def inspect_manager_run(
    sensei_root: str | Path,
    run_namespace: str,
    *,
    story_id: str | None = None,
    stage_id: str | None = None,
    revision: int | None = None,
) -> dict[str, Any]:
    """Strictly read-only inspection of a Manager workspace run; never writes or dispatches."""
    root = Path(sensei_root)
    ws_manifest = _read_root_manifest(root)
    rdir = run_directory(root, MANAGER_PRODUCT, run_namespace)
    manifest = validate_run_manifest(_read_json(rdir / RUN_MANIFEST_FILENAME))
    locator = _read_json(rdir / "checkpoints" / LOCATOR_FILENAME)
    ok, err_code, _ = _verify_native_locator(locator, manifest)

    ckpt_dir = rdir / "checkpoints"
    matched_ckpts: list[dict[str, Any]] = []
    artifact_errors: list[dict[str, Any]] = []
    for cfile in sorted(ckpt_dir.glob("*.checkpoint.json")):
        ckpt = validate_checkpoint(_read_json(cfile), run_dir=rdir, verify_bytes=False)
        if story_id is not None and ckpt.get("story_id") != story_id:
            continue
        if stage_id is not None and ckpt.get("stage_id") != stage_id:
            continue
        if revision is not None and ckpt.get("revision") != revision:
            continue
        for ref in (*ckpt["input_refs"], *ckpt["output_refs"]):
            try:
                validate_artifact_ref(ref, run_dir=rdir, verify_bytes=True)
            except Refusal as exc:
                artifact_errors.append({
                    "code": exc.code,
                    "sha256": ref["sha256"],
                    "checkpoint_file": cfile.name,
                    "stage_id": ckpt.get("stage_id"),
                    "message": exc.message,
                })
        matched_ckpts.append(ckpt)

    effect_counts: dict[str, Any] = {}
    subject_stale = None
    if ok and locator.get("store_kind") == "sqlite_v2":
        conn = _open_ro_sqlite(Path(locator["journal_path"]))
        try:
            # Inspect the last published subject without refreshing it or
            # requiring any of the historical plans to be readable.
            meta = conn.execute("SELECT active_effective_digest FROM initiative_meta WHERE id=1").fetchone()
            native_subject = sha({"empty": True}) if meta is None else meta["active_effective_digest"]
            subject_stale = native_subject != manifest["subject_ref"]
            handoff_rows = [dict(r) for r in conn.execute("SELECT handoff_id, dispatch_state, state FROM handoff ORDER BY created_seq").fetchall()]
            ledger_rows = [dict(r) for r in conn.execute("SELECT status, handoffs_delta FROM budget_ledger").fetchall()]
            approval_count = conn.execute("SELECT COUNT(*) FROM approval_history WHERE status='active'").fetchone()[0]
            op_count = conn.execute("SELECT COUNT(*) FROM operation").fetchone()[0]
            effect_counts = {
                "handoff_count": len(handoff_rows),
                "reservation_count": sum(1 for lr in ledger_rows if lr["status"] in ("reserved", "consumed", "charged", "unknown")),
                "charged_handoffs": sum(int(lr["handoffs_delta"]) for lr in ledger_rows if lr["status"] in ("consumed", "charged")),
                "approval_count": int(approval_count),
                "operation_count": int(op_count),
                "unknown_effects": sum(1 for hr in handoff_rows if hr["dispatch_state"] == "unknown"),
                "handoff_ids": [hr["handoff_id"] for hr in handoff_rows],
            }
        finally:
            conn.close()

    active_planner_hold = False
    active_planner_resume = False
    if locator.get("store_kind") == "planner_draft":
        try:
            native_attempts = load_attempts(ckpt_dir / PLANNER_JOURNAL)
        except Refusal as exc:
            active_planner_hold = True
            effect_counts["planner_attempt_journal_error"] = exc.code
        else:
            if native_attempts is not None:
                states = [attempt["state"] for attempt in native_attempts["attempts"].values()]
                effect_counts.update(
                    planner_attempts_prepared=states.count("prepared"),
                    planner_attempts_uncertain=states.count("possibly_sent"),
                    planner_attempts_completed=states.count("completed"),
                    planner_attempts_rejected=states.count("rejected"),
                    planner_projection_pending=bool(native_attempts.get("publication")),
                    approvals_granted=0,
                )
                active_planner_hold = "possibly_sent" in states
                active_planner_resume = not active_planner_hold
    next_action = "inspect"
    held = not ok or bool(artifact_errors) or subject_stale is True or active_planner_hold
    if held:
        next_action = "hold"
    elif active_planner_resume and manifest["authority_mode"] != "read_only_replica":
        next_action = "resume"
    elif matched_ckpts:
        matched_ckpts.sort(key=lambda c: c["native_sequence"])
        next_action = matched_ckpts[-1]["next_safe_action"]

    return {
        "workspace_id": ws_manifest["workspace_id"],
        "run_namespace": run_namespace,
        "native_run_id": manifest["native_run_id"],
        "subject_ref": manifest["subject_ref"],
        "subject_stale": subject_stale,
        "authority_mode": manifest["authority_mode"],
        "writer_eligibility": manifest["writer_eligibility"] if not held else (
            "inspect_only" if manifest["authority_mode"] == "read_only_replica" else "held_requires_reconcile"),
        "freshness": manifest["freshness"] if ok and not subject_stale else {
            "mode": "last_seen_export", "observed_at": manifest["freshness"]["observed_at"]},
        "native_locator_ok": ok,
        "native_locator_error": err_code,
        "checkpoints": matched_ckpts,
        "artifact_errors": artifact_errors,
        "effect_counts": effect_counts,
        "next_safe_action": next_action,
        "read_only": True,
        "dispatched": False,
    }


@_serialize_planner_writer
def resume_manager_run(
    sensei_root: str | Path,
    run_namespace: str,
    *,
    story_id: str | None = None,
    stage_id: str | None = None,
    revision: int | None = None,
    handoff_id: str | None = None,
    expected_subject_ref: str | None = None,
    probe_fn: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
    planner_request: dict[str, Any] | None = None,
    planner_config: dict[str, Any] | None = None,
    clarifications: dict[str, Any] | None = None,
    persona_overlay: dict[str, Any] | Path | str | None = None,
    inline_prompts: dict[str, str] | None = None,
    replan_changed_stages: bool = False,
    transport: Any = None,
    env: dict[str, str] | None = None,
    trusted_profiles: dict[str, dict[str, Any]] | None = None,
    core_options: Any = None,
    managed_projection: Any = None,
) -> dict[str, Any]:
    """Reconcile and resume ONLY the eligible original Manager operation; never fabricate approvals."""
    root = Path(sensei_root)
    ws_manifest = _read_root_manifest(root)
    ws_id = ws_manifest["workspace_id"]
    rdir = run_directory(root, MANAGER_PRODUCT, run_namespace)
    manifest = validate_run_manifest(_read_json(rdir / RUN_MANIFEST_FILENAME))
    locator = _read_json(rdir / "checkpoints" / LOCATOR_FILENAME)

    # Read-only replicas can NEVER resume as writers.
    require(
        manifest["authority_mode"] != "read_only_replica",
        "inspect_only_replica",
        "Read-only replica is inspect-only and cannot resume native writer operations.",
        3,
    )
    require(
        manifest["writer_eligibility"] == "eligible_native_owner",
        "writer_not_eligible",
        f"Run writer_eligibility is {manifest['writer_eligibility']!r}; held or inspect-only.",
        3,
    )
    require(
        manifest["storage_backend"]["authoritative_eligible"] is True,
        "unsupported_storage_backend",
        "Storage backend is not eligible for authoritative resume.",
        3,
    )

    if expected_subject_ref is not None and locator.get("store_kind") != "planner_draft":
        require(
            manifest["subject_ref"] == expected_subject_ref,
            "stale_subject_ref",
            f"Expected subject_ref {expected_subject_ref}, manifest binds {manifest['subject_ref']}.",
            3,
        )

    # Verify all exported checkpoint artifact blobs are intact before resuming.
    ckpt_dir = rdir / "checkpoints"
    for cfile in sorted(ckpt_dir.glob("*.checkpoint.json")):
        ckpt = validate_checkpoint(_read_json(cfile), run_dir=rdir, verify_bytes=False)
        for ref in (*ckpt["input_refs"], *ckpt["output_refs"]):
            validate_artifact_ref(ref, run_dir=rdir, verify_bytes=True)

    # Reject stage_id or planner inputs that do not match the bound store kind (RS-FF5B2B).
    store_kind = locator.get("store_kind")
    if current_evidence() is not None and store_kind != "planner_draft":
        raise EvidenceRefusal()
    has_planner_args = replan_changed_stages or any(
        v is not None for v in (planner_request, planner_config, clarifications, persona_overlay, inline_prompts)
    )
    if has_planner_args and store_kind != "planner_draft":
        raise Refusal("stage_mismatch", f"Planner resume inputs require a planner_draft run, not {store_kind!r}.", 3)
    if has_planner_args and handoff_id is not None:
        raise Refusal("stage_mismatch", "Planner resume inputs cannot be combined with handoff_id.", 3)
    if stage_id is not None:
        if stage_id.startswith("planner:") and store_kind != "planner_draft":
            raise Refusal("stage_mismatch", f"Stage {stage_id!r} requires a planner_draft run, not {store_kind!r}.", 3)
        if stage_id.startswith("initiative:") and store_kind == "planner_draft":
            raise Refusal("stage_mismatch", f"Stage {stage_id!r} is incompatible with a planner_draft run.", 3)

    require(store_kind != "planner_draft" or handoff_id is None, "stage_mismatch",
            "A planner draft has no native initiative handoff.", 3)

    # Planner draft recovery / partial replan lane (#118 / #140 / #149).
    if store_kind == "planner_draft":
        attempt_path = ckpt_dir / PLANNER_JOURNAL
        existing_attempts = load_attempts(attempt_path)
        publication = (existing_attempts or {}).get("publication")
        require(
            manifest["workspace_id"] == ws_id and manifest["storage_backend"] == ws_manifest["storage_backend"]
            and manifest["storage_backend"].get("single_writer_fenced", False),
            "planner_writer_unsupported",
            "Resume needs the original workspace storage_backend with single_writer_fenced=true.", 3,
        )
        require(
            expected_subject_ref is None or expected_subject_ref == (
                existing_attempts["binding"]["subject_ref"] if publication else manifest["subject_ref"]
            ),
            "stale_subject_ref", "The selected subject does not match this planner operation.", 3,
        )
        require(story_id is None, "stage_mismatch", "A planner draft has no admitted story.", 3)
        require(stage_id is None or stage_id.startswith("planner:"),
                "stage_mismatch", "A planner draft needs a planner stage.", 3)
        bound_revision = publication["previous_revision"] if publication else manifest["admitted_revision"]
        require(revision is None or revision == bound_revision,
                "stale_revision", "The selected revision does not match the current planner revision.", 3)
        rev_meta = _read_json(ckpt_dir / PLANNER_REVISION_FILENAME) if (ckpt_dir / PLANNER_REVISION_FILENAME).exists() else {"revision": 1}
        stored_req_sha = rev_meta.get("source_request_ref")
        if planner_request is None:
            planner_request = _load_stored_planner_request(rdir, rev_meta)
        elif stored_req_sha is not None:
            require(
                type(stored_req_sha) is str and bool(HEX.fullmatch(stored_req_sha)),
                "invalid_workspace_contract",
                "Stored source_request_ref in planner-revision.json is not a valid SHA-256 digest.",
                3,
            )
            supplied_req_sha = hashlib.sha256(canonical(planner_request) + b"\n").hexdigest()
            require(
                supplied_req_sha == stored_req_sha,
                "stale_subject_ref",
                f"Supplied planner_request digest {supplied_req_sha} does not match stored source_request_ref {stored_req_sha}.",
                3,
            )
        require(
            planner_request is not None,
            "invalid_cli",
            "Planner stage resume requires planner_request (or a stored source_request_ref in planner-revision.json).",
            2,
        )
        assert planner_request is not None
        # Native planner JSON is optional when env or checkout YAML supplies
        # an explicit route; the existing attempt journal still binds it.
        planner_config = {} if planner_config is None else planner_config
        draft_path = ckpt_dir / PLANNER_DRAFT_FILENAME
        require(draft_path.exists(), "planner_draft_missing", "Prior planner draft missing from checkpoints/.", 3)
        prior_draft = _read_json(draft_path)
        if stored_req_sha is None and isinstance(prior_draft.get("source_requirement_sha256"), str):
            from .initiative_plan import _normalize_request
            from .planner_stages import source_requirement_digest

            try:
                norm_req = _normalize_request(planner_request, model_plan=True)
                norm_req["requirements"] = list(norm_req["supplied_requirements"])
                supplied_src_sha = source_requirement_digest(norm_req)
            except Refusal:
                supplied_src_sha = None
            require(
                supplied_src_sha == prior_draft["source_requirement_sha256"],
                "stale_subject_ref",
                "Supplied planner_request source_requirement_sha256 does not match bound prior_draft.",
                3,
            )
        bound_overlay_sha = prior_draft.get("overlay_sha256")
        if isinstance(bound_overlay_sha, str) and bound_overlay_sha:
            if persona_overlay is None:
                raise Refusal(
                    "invalid_cli",
                    "Bound planner draft uses a persona overlay; pass --persona-overlay to resume.",
                    2,
                )
        old_rev = bound_revision
        require(publication is not None or (
                int(rev_meta.get("revision") or 1) == old_rev and
                rev_meta.get("subject_ref", manifest["subject_ref"]) == manifest["subject_ref"]
                ),
                "planner_revision_unsettled", "Planner revision and run manifest disagree; inspect before resuming.", 3)
        stored_inline_sha = rev_meta.get("inline_prompts_sha256")
        if stored_inline_sha is not None:
            require(
                type(stored_inline_sha) is str and bool(HEX.fullmatch(stored_inline_sha)),
                "invalid_workspace_contract",
                "Stored inline_prompts_sha256 in planner-revision.json is not a valid SHA-256 digest.",
                3,
            )
        incoming_inline_sha = _inline_prompts_digest(inline_prompts)
        if stored_inline_sha is not None and incoming_inline_sha is None:
            raise Refusal(
                "invalid_cli",
                "Bound planner draft requires matching inline_prompts to resume.",
                2,
            )
        if incoming_inline_sha is not None and stored_inline_sha is None:
            raise Refusal(
                "stale_subject_ref",
                "Cannot supply inline_prompts when the bound planner draft did not record inline_prompts_sha256.",
                3,
            )
        if stored_inline_sha is not None and incoming_inline_sha != stored_inline_sha:
            raise Refusal(
                "stale_subject_ref",
                "Supplied inline_prompts digest does not match bound inline_prompts_sha256.",
                3,
            )
        ov_info = _extract_overlay_stage_metadata(
            persona_overlay,
            # Sealed publication is replayed from saved artifacts, never re-routed.
            planner_config=None if publication else planner_config,
            inline_prompts=inline_prompts,
            env=env,
        )
        configured_stages: list[dict[str, Any]] | None = None
        actual_overlay_sha: str | None = None
        if ov_info is not None:
            configured_stages, actual_overlay_sha = ov_info
        if isinstance(bound_overlay_sha, str) and bound_overlay_sha:
            require(
                actual_overlay_sha == bound_overlay_sha,
                "stale_subject_ref",
                f"Supplied persona_overlay digest {actual_overlay_sha} does not match bound overlay_sha256 {bound_overlay_sha}.",
                3,
            )
        elif actual_overlay_sha is not None:
            raise Refusal(
                "stale_subject_ref",
                f"Cannot supply persona_overlay ({actual_overlay_sha}) when bound planner draft has no overlay_sha256.",
                3,
            )
        binding = {
            "workspace_id": ws_id,
            "run_namespace": run_namespace,
            "revision": old_rev,
            "subject_ref": manifest["subject_ref"],
        }
        if publication:
            saved_binding = existing_attempts["binding"]
            require(
                saved_binding.get("workspace_id") == ws_id and saved_binding.get("run_namespace") == run_namespace
                and saved_binding.get("revision") == old_rev and
                (manifest["admitted_revision"] == publication["revision"]
                 or saved_binding.get("subject_ref") == manifest["subject_ref"]),
                "planner_attempt_context_mismatch", "Sealed planner result belongs to a different run.", 3,
            )
            binding = saved_binding
        journal = PlannerAttemptJournal(
            attempt_path, binding=binding,
            context_sha=sha({
                "request": planner_request, "config": planner_config, "clarifications": clarifications,
                "overlay": actual_overlay_sha, "inline_prompts": incoming_inline_sha,
                "trusted_profiles": trusted_profiles, "selected_stage": stage_id,
                **({"replan_changed_stages": True} if replan_changed_stages else {}),
            }),
        )
        synced: dict[str, Any] | None = None
        if publication:
            res, code = publication["result"], publication["exit_code"]
            draft_out = publication["draft"]
            rcpt = publication["receipt"]
            new_rev = publication["revision"]
            synced = _recover_planner_projection(
                root, rdir, manifest, publication, planner_request=planner_request, clarifications=clarifications,
                configured_stages=configured_stages, inline_prompts_sha256=incoming_inline_sha,
                journal_evidence=journal.doc.get("checkpoint_evidence"),
            )
            journal.recovered = [
                {"stage": saved["receipt"]["stage"], "attempt": saved["receipt"]["attempt"], "state": "completed"}
                for saved in existing_attempts["attempts"].values() if saved["state"] == "completed"
            ]
        else:
            require_export_clean(planner_request, destination="manager:workspace-planner")
            if clarifications is not None:
                require_export_clean(clarifications, destination="manager:workspace-planner")
            res, code = run_model_planner(
                planner_request,
                planner_config=planner_config,
                trusted_profiles=trusted_profiles,
                transport=transport,
                env=env,
                persona_overlay=persona_overlay,
                inline_prompts=inline_prompts,
                clarifications=clarifications,
                prior_draft=prior_draft,
                replan_changed_stages=replan_changed_stages,
                resume_stage=stage_id.removeprefix("planner:") if stage_id is not None else None,
                attempt_journal=journal,
                core_options=core_options,
                managed_projection=managed_projection,
            )
            journal.assert_recovered()
            rcpt = res.get("receipt") if isinstance(res.get("receipt"), dict) else {}
            accounted = journal.receipts()
            if accounted:
                rcpt["attempt_records"] = accounted
            draft_out = res.get("draft")
            changed = bool(rcpt.get("executed_stages")) or (
                journal.path.exists()
                and any(sr.get("status") == "optional_skipped" for sr in rcpt.get("stage_receipts", ()))
            )
            if changed and not isinstance(draft_out, dict):
                raise Refusal(
                    "invalid_workspace_contract",
                    "Planner executed stage(s) without returning a persistable draft.",
                    3,
                )
            if code != 0 or not isinstance(draft_out, dict):
                # Repeating a hold with no changed evidence never invents a revision.
                prior_receipt_path = ckpt_dir / PLANNER_RECEIPT_FILENAME
                prior_receipt = _read_json(prior_receipt_path) if prior_receipt_path.exists() else None
                should_persist = (
                    changed and isinstance(draft_out, dict)
                    and _planner_draft_progressed(prior_draft, draft_out, prior_receipt=prior_receipt, next_receipt=rcpt)
                )
            else:
                should_persist = changed or (
                    isinstance(draft_out.get("compiled_plan"), dict) and prior_draft.get("compiled_plan") is None
                )
            # Settled sent evidence may advance the revision of a held draft
            # without making it a compiled plan. A definitely-unsent refusal
            # clears its preparation and cannot advance a revision on that basis.
            should_persist = should_persist or (journal.path.exists() and isinstance(draft_out, dict))
            new_rev = old_rev + 1 if should_persist else old_rev
            if should_persist:
                assert isinstance(draft_out, dict)
                event_bytes = (rdir / "events" / "events.jsonl").read_bytes()
                publication = {
                    "previous_revision": old_rev, "revision": new_rev, "draft": draft_out,
                    "kind": _planner_projection_kind(res, draft_out, rcpt, code),
                    "receipt": rcpt, "result": {k: v for k, v in res.items() if k not in ("draft", "receipt")},
                    "exit_code": code, "event_bytes": len(event_bytes),
                    "event_sha256": hashlib.sha256(event_bytes).hexdigest(),
                }
                require_export_clean(publication["draft"], destination="manager:workspace-planner")
                require_export_clean(publication["receipt"], destination="manager:workspace-planner")
                journal.seal_projection(publication)
                synced = _recover_planner_projection(
                    root, rdir, manifest, publication, planner_request=planner_request, clarifications=clarifications,
                    configured_stages=configured_stages, inline_prompts_sha256=incoming_inline_sha,
                    journal_evidence=journal.doc.get("checkpoint_evidence"),
                )
        executed_stages = list(rcpt.get("executed_stages") or ())
        reused_stages = list(rcpt.get("reused_stages") or ())
        total_attempt_calls = int(rcpt.get("calls_made") or 0)
        new_sends = journal.new_sends if journal.path.exists() else total_attempt_calls
        recovered_attempts = journal.recovered
        if publication is not None:
            _flush_planner_projection(rdir, new_rev)
            journal.finish()
        else:
            has_unsettled = any(
                isinstance(row, dict) and row.get("state") == "possibly_sent"
                for row in (journal.doc.get("attempts") or {}).values()
            )
            if code == 0 or not has_unsettled:
                journal.finish()
        if code != 0 or not isinstance(draft_out, dict):
            held_resp = {
                "mode": "planner_stage",
                "status": "held",
                "next_safe_action": "hold",
                "revision": new_rev,
                "previous_revision": old_rev,
                "reused_stages": reused_stages,
                "executed_stages": executed_stages,
                "calls_made": new_sends,
                "total_attempt_calls": total_attempt_calls,
                "recovered_attempts": recovered_attempts,
                "result": {**res, "draft": draft_out, "receipt": rcpt},
                "exit_code": code,
                "approvals_granted": 0,
            }
            if actual_overlay_sha is not None:
                held_resp["overlay_sha256"] = actual_overlay_sha
            return held_resp
        if synced is None:
            if (current_evidence() is not None or current_protected_scope() is not None or core_options is not None) and not executed_stages and new_rev == old_rev:
                if current_privacy() is not None:
                    for path in sorted(ckpt_dir.glob("*.checkpoint.json")):
                        require_export_clean(_read_json(path), destination="manager:workspace-export")
                    for event in _read_jsonl_events(rdir / "events"):
                        require_export_clean(event, destination="manager:workspace-export")
                derived = rebuild_derived_status(root, expected_workspace_id=ws_id, verify_artifacts=True)
                require_export_clean(derived, destination="manager:workspace-export")
                synced = {"derived_status": derived}
            else:
                synced = sync_manager_exports(root, run_namespace)
        ok_resp = {
            "mode": "planner_stage",
            "status": rcpt["status"],
            "revision": new_rev,
            "previous_revision": old_rev,
            "reused_stages": reused_stages,
            "executed_stages": executed_stages,
            "calls_made": new_sends,
            "total_attempt_calls": total_attempt_calls,
            "recovered_attempts": recovered_attempts,
            "effective_plan_digest": res.get("effective_plan_digest"),
            "approvals_granted": 0,
            "delivery_authorized": False,
            "derived_status": synced["derived_status"],
        }
        if actual_overlay_sha is not None:
            ok_resp["overlay_sha256"] = actual_overlay_sha
        return ok_resp

    # Authoritative initiative v2 journal recovery.
    ok, err_code, _ = _verify_native_locator(locator, manifest)
    require(ok, err_code or "native_journal_identity_mismatch", "Authoritative native journal failed identity/fence check.", 3)
    require(locator.get("user_version") == 2, "unsupported_journal", "Workspace resume currently supports initiative v2 journals; v1 workflow journals are inspect-only.", 3)

    journal = InitiativeJournal(locator["journal_path"], create=False)
    try:
        # Verify child bindings before promoting/reconciling anything.
        child_rows = [dict(r) for r in journal.db.execute("SELECT * FROM child_binding ORDER BY story_id, story_revision").fetchall()]
        for ch in child_rows:
            verify_child_journal(ch)
        require(stage_id is None or stage_id.startswith("initiative:"), "stage_mismatch",
                "A journal handoff needs an initiative stage.", 3)
        scoped = any(v is not None for v in (stage_id, story_id, revision, handoff_id))
        # The caller must match the manifest above and the journal inside
        # resume_initiative. Use the inspected binding only when omitted.
        guard = expected_subject_ref
        if scoped and guard is None:
            guard = manifest["subject_ref"]
        rec = resume_initiative(
            journal, probe_fn=probe_fn, step=stage_id.removeprefix("initiative:") if stage_id is not None else None,
            story_id=story_id, revision=revision, handoff_id=handoff_id,
            expected_subject_ref=guard,
        )
    finally:
        journal.close()

    try:
        synced = sync_manager_exports(root, run_namespace)
    except (Refusal, OSError, sqlite3.Error) as exc:
        # Recovery committed before this readback. A failed export cannot undo it.
        count = len(rec["promoted"])
        summary = f"Native resume promoted {count} {'receipt' if count == 1 else 'receipts'} before sync failed."
        if isinstance(exc, Refusal):
            raise Refusal(exc.code, f"{summary} {exc.message}", exc.exit_code) from exc
        raise Refusal("local_operation_failed", f"{summary} Inspect the native journal before retrying.", 4) from exc
    sync_issues = list(synced.get("issues") or ())
    writer_held = synced["manifest"].get("writer_eligibility") != "eligible_native_owner"
    next_action = "hold" if (rec.get("held_unknown") or sync_issues or writer_held) else "replay"
    return {
        "mode": "initiative_v2",
        "native_resume": rec,
        "next_safe_action": next_action,
        "effect_counts": synced["effect_counts"],
        "manifest": synced["manifest"],
        "issues": sync_issues,
        "derived_status": synced["derived_status"],
    }


@_serialize_planner_writer
def backup_manager_workspace_run(
    sensei_root: str | Path,
    run_namespace: str,
    archive_dir: str | Path,
    *,
    archive_id: str,
    fault_hook: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Create a quiescent, byte-verified backup archive of a Manager run and its bound child DBs."""
    ident(archive_id, "archive_id")
    root = Path(sensei_root)
    ws_manifest = _read_root_manifest(root)
    rdir = run_directory(root, MANAGER_PRODUCT, run_namespace)
    manifest = validate_run_manifest(_read_json(rdir / RUN_MANIFEST_FILENAME))
    locator = _read_json(rdir / "checkpoints" / LOCATOR_FILENAME)

    adir = Path(archive_dir)
    require(not adir.is_symlink() and (not adir.exists() or not any(adir.iterdir())), "archive_exists", "Backup destination must be empty and not a symlink.", 3)
    adir.mkdir(parents=True, exist_ok=True)

    journal_archives: list[dict[str, Any]] = []
    if locator.get("store_kind") in ("sqlite_v2", "sqlite_v1"):
        jp = Path(locator["journal_path"])
        main_arch_dir = adir / "journals" / "main"
        main_manifest = export_journal_archive(jp, main_arch_dir, archive_id=f"{archive_id}-main", fault_hook=fault_hook)
        journal_archives.append({"role": "main", "rel_dir": "journals/main", "archive_sha256": main_manifest["archive_sha256"], "journal_sha256": main_manifest["journal_sha256"], "original_path": str(jp.resolve())})

        if locator["user_version"] == 2:
            conn = _open_ro_sqlite(jp)
            try:
                child_rows = [dict(r) for r in conn.execute("SELECT * FROM child_binding ORDER BY story_id, story_revision").fetchall()]
                lock_row = conn.execute("SELECT * FROM writer_lock WHERE id=1").fetchone()
                writer_lock_held = lock_row is not None
            finally:
                conn.close()
            for idx, ch in enumerate(child_rows):
                verify_child_journal(ch)
                cpath = Path(ch["path"])
                crel = f"journals/child-{idx}-{_safe_filename_token(ch['story_id'])}-rev{ch['story_revision']}"
                cman = export_journal_archive(cpath, adir / crel, archive_id=f"{archive_id}-child-{idx}")
                journal_archives.append({
                    "role": "child",
                    "story_id": ch["story_id"],
                    "story_revision": int(ch["story_revision"]),
                    "workflow_id": ch["workflow_id"],
                    "rel_dir": crel,
                    "archive_sha256": cman["archive_sha256"],
                    "journal_sha256": cman["journal_sha256"],
                    "original_path": str(cpath.resolve()),
                })
        else:
            writer_lock_held = False
    else:
        writer_lock_held = False

    # Copy immutable workspace exports (excluding disposable status/).
    export_files: list[dict[str, Any]] = []
    exp_root = adir / "run_exports"
    for item in sorted(rdir.rglob("*")):
        rel = item.relative_to(rdir)
        if (rel.parts[0] == "status" or item.name.startswith(".planner-attempt-")
                or item.name.endswith(".sqlite") or "-wal" in item.name or "-shm" in item.name or "-journal" in item.name):
            continue
        if item.is_file() and not item.is_symlink():
            dest = exp_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            raw = item.read_bytes()
            dest.write_bytes(raw)
            export_files.append({"rel_path": str(rel), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})

    bman = {
        "schema": "sensei.manager.workspace-backup/1.0",
        "archive_id": archive_id,
        "workspace_id": ws_manifest["workspace_id"],
        "run_namespace": run_namespace,
        "native_run_id": manifest["native_run_id"],
        "repository_id": manifest["repository_id"],
        "subject_ref": manifest["subject_ref"],
        "writer_lock_held_at_backup": writer_lock_held,
        "journal_archives": journal_archives,
        "export_files": export_files,
        "created_at": now(),
    }
    bman["backup_sha256"] = sha({k: v for k, v in bman.items() if k != "backup_sha256"})
    _atomic_write_json(adir / BACKUP_MANIFEST_FILENAME, bman)
    _atomic_write_json(adir / BACKUP_COMPLETE_FILENAME, {"state": "complete", "backup_sha256": bman["backup_sha256"]})
    return bman


def restore_manager_workspace_run(
    archive_dir: str | Path,
    dest_sensei_root: str | Path,
    *,
    mode: str = "read_only",
    authority_ref: str | None = None,
) -> dict[str, Any]:
    """Restore a sealed backup archive as read_only_replica (default) or qualified isolated writer."""
    require(mode in ("read_only", "writer_qualified"), "invalid_cli", "mode must be 'read_only' or 'writer_qualified'.", 2)
    adir = Path(archive_dir)
    require((adir / BACKUP_COMPLETE_FILENAME).exists(), "incomplete_archive", "Backup archive lacks COMPLETE marker.", 3)
    bman = _read_json(adir / BACKUP_MANIFEST_FILENAME)
    expected_bsha = sha({k: v for k, v in bman.items() if k != "backup_sha256"})
    require(bman.get("backup_sha256") == expected_bsha, "archive_corrupt", "Backup manifest digest mismatch.", 3)

    dest_root = Path(dest_sensei_root)
    init_workspace_root(dest_root, workspace_id=bman["workspace_id"])
    run_ns = bman["run_namespace"]
    rdir = run_directory(dest_root, MANAGER_PRODUCT, run_ns)
    require(not rdir.exists(), "destination_exists", f"Restore destination already exists: {rdir}.", 3)

    # Determine authority & writer eligibility strictly without escalating read-only copies.
    lock_held = bool(bman.get("writer_lock_held_at_backup"))
    if mode == "read_only":
        auth_mode = "read_only_replica"
        writer_elig = "inspect_only"
        fresh_mode = "offline_archive"
    else:
        require(isinstance(authority_ref, str) and bool(authority_ref.strip()), "missing_approval", "writer_qualified restore requires explicit authority_ref.", 3)
        if lock_held:
            auth_mode = "native_authoritative"
            writer_elig = "held_requires_reconcile"
            fresh_mode = "last_seen_export"
        else:
            auth_mode = "native_authoritative"
            writer_elig = "eligible_native_owner"
            fresh_mode = "fresh_readback"

    # Stage restore inside a sibling temp dir so interrupted/failed restores never leave half-populated rdir (RS-F15F5F).
    rdir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = rdir.parent / f".restore-tmp-{os.getpid()}-{run_ns}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    moved = False
    try:
        for sub in RUN_SUBDIRS:
            (tmp_dir / sub).mkdir(parents=True, exist_ok=True)

        # Restore verified export files.
        exp_root = adir / "run_exports"
        for ef in bman["export_files"]:
            src = exp_root / ef["rel_path"]
            raw = src.read_bytes()
            require(len(raw) == ef["bytes"] and hashlib.sha256(raw).hexdigest() == ef["sha256"], "artifact_digest_mismatch", f"Corrupt export file in backup: {ef['rel_path']}.", 3)
            dst = tmp_dir / ef["rel_path"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw)

        # Restore native SQLite journals into isolated run checkpoints/ directory.
        has_main = False
        child_rel_paths: list[tuple[str, int, str]] = []
        for jentry in bman["journal_archives"]:
            j_adir = adir / jentry["rel_dir"]
            if jentry["role"] == "main":
                main_tmp = tmp_dir / "checkpoints" / "initiative.sqlite"
                import_journal_archive(j_adir, main_tmp, expected_archive_sha256=jentry["archive_sha256"])
                has_main = True
            else:
                cdir = tmp_dir / "checkpoints" / "children"
                cdir.mkdir(parents=True, exist_ok=True)
                crel = f"checkpoints/children/{jentry['story_id']}.rev{jentry['story_revision']}.sqlite"
                import_journal_archive(j_adir, tmp_dir / crel, expected_archive_sha256=jentry["archive_sha256"])
                child_rel_paths.append((jentry["story_id"], int(jentry["story_revision"]), crel))

        # Pre-validate manifest schema inside tmp_dir before renaming into place.
        tmp_manifest = _read_json(tmp_dir / RUN_MANIFEST_FILENAME)
        require(
            mode != "writer_qualified" or not (tmp_dir / "checkpoints" / PLANNER_JOURNAL).exists(),
            "planner_attempt_unsettled", "An unfinished planner archive is only eligible for read-only restore.", 3,
        )
        tmp_manifest["authority_mode"] = auth_mode
        tmp_manifest["writer_eligibility"] = writer_elig
        tmp_manifest["freshness"] = {"mode": fresh_mode, "observed_at": now()}
        tmp_manifest["updated_at"] = now()
        if mode == "writer_qualified":
            tmp_manifest["native_store"]["adopted_from"] = None
        validate_run_manifest(tmp_manifest)
        _atomic_write_json(tmp_dir / RUN_MANIFEST_FILENAME, tmp_manifest)

        tmp_dir.rename(rdir)
        moved = True

        locator_path = rdir / "checkpoints" / LOCATOR_FILENAME
        locator = _read_json(locator_path)
        main_dest = (rdir / "checkpoints" / "initiative.sqlite") if has_main else None
        if main_dest is not None:
            new_info = _stat_journal(main_dest)
            # Rebind child paths ONLY inside isolated writer_qualified restore with no active writer lock.
            restored_children_meta: list[dict[str, Any]] = []
            if mode == "writer_qualified" and not lock_held and child_rel_paths and new_info["user_version"] == 2:
                j = InitiativeJournal(main_dest, create=False)
                try:
                    with j._write_transaction():
                        for sid, srev, crel in child_rel_paths:
                            ci = _stat_journal(rdir / crel)
                            j.db.execute(
                                "UPDATE child_binding SET path=?, dev=?, ino=?, pinned_identity=? WHERE story_id=? AND story_revision=?",
                                (ci["path"], ci["dev"], ci["ino"], ci["pinned_identity"], sid, srev),
                            )
                    # Verify every rebound child BEFORE finalizing eligible_native_owner manifest (RS-1FD18E/RS-B5287C).
                    rebound_rows = [dict(r) for r in j.db.execute("SELECT * FROM child_binding ORDER BY story_id, story_revision").fetchall()]
                    for rrow in rebound_rows:
                        verify_child_journal(rrow)
                        restored_children_meta.append({
                            "story_id": rrow["story_id"],
                            "story_revision": int(rrow["story_revision"]),
                            "pinned_identity": rrow["pinned_identity"],
                        })
                finally:
                    j.close()
                new_info = _stat_journal(main_dest)
            locator["journal_path"] = new_info["path"]
            locator["dev"] = new_info["dev"]
            locator["ino"] = new_info["ino"]
            locator["pinned_identity"] = new_info["pinned_identity"]
            locator["mode"] = auth_mode
            locator["restored_authority_ref"] = authority_ref
            if restored_children_meta:
                locator["restored_children"] = restored_children_meta
            _atomic_write_json(locator_path, locator)

        manifest_path = rdir / RUN_MANIFEST_FILENAME
        manifest = _read_json(manifest_path)
        manifest["authority_mode"] = auth_mode
        manifest["writer_eligibility"] = writer_elig
        manifest["freshness"] = {"mode": fresh_mode, "observed_at": now()}
        manifest["updated_at"] = now()
        if main_dest is not None:
            manifest["native_store"]["locator"] = "checkpoints/initiative.sqlite"
            manifest["native_store"]["inode"] = locator["ino"]
            manifest["native_store"]["device"] = locator["dev"]
            manifest["native_store"]["identity_sha256"] = hashlib.sha256(locator["pinned_identity"].encode("utf-8")).hexdigest()
        if mode == "writer_qualified":
            manifest["native_store"]["adopted_from"] = None
        validate_run_manifest(manifest)
        _atomic_write_json(manifest_path, manifest)

        derived = rebuild_derived_status(dest_root, expected_workspace_id=bman["workspace_id"], verify_artifacts=True)
        _atomic_write_json(rdir / "status" / DERIVED_STATUS_FILENAME, derived)
        _atomic_write_bytes(rdir / "status" / TIMELINE_MARKDOWN_FILENAME, render_timeline_markdown(derived).encode("utf-8"))
        return {
            "run_namespace": run_ns,
            "run_dir": str(rdir),
            "authority_mode": auth_mode,
            "writer_eligibility": writer_elig,
            "writer_lock_held_at_backup": lock_held,
            "manifest": manifest,
            "derived_status": derived,
        }
    except BaseException:
        if moved and rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
        elif tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def rollback_manager_adoption(sensei_root: str | Path, run_namespace: str) -> dict[str, Any]:
    """Roll back an adopted or interrupted-adoption workspace projection without touching the original DB."""
    root = Path(sensei_root)
    rdir = run_directory(root, MANAGER_PRODUCT, run_namespace)
    require(rdir.exists() and rdir.is_dir() and not rdir.is_symlink(), "run_missing", f"Run directory does not exist: {rdir}.", 3)

    marker = rdir / ADOPTION_INCOMPLETE_MARKER
    manifest_path = rdir / RUN_MANIFEST_FILENAME
    locator_path = rdir / "checkpoints" / LOCATOR_FILENAME
    orig_check: dict[str, Any] | None = None

    # Refuse rollback on a native_authoritative manifest even if .adoption-incomplete remains (RS-FD652D/RS-28924D).
    if manifest_path.exists():
        manifest = _read_json(manifest_path)
        require(
            manifest.get("authority_mode") != "native_authoritative",
            "rollback_refused",
            "Refusing rollback: manifest.authority_mode is 'native_authoritative'.",
            3,
        )

    if locator_path.exists():
        locator = _read_json(locator_path)
        require(
            locator.get("mode") == "adopted_native" or marker.exists(),
            "rollback_refused",
            "Rollback is permitted only for adopted_native or incomplete adoption runs.",
            3,
        )
        jp = locator.get("journal_path")
        if isinstance(jp, str) and jp:
            jp_resolved = Path(jp).resolve(strict=False)
            require(
                not jp_resolved.is_relative_to(rdir.resolve(strict=False)),
                "rollback_refused",
                "Refusing rollback: locator.journal_path resides inside the run projection directory.",
                3,
            )
            if jp_resolved.exists():
                orig_check = _stat_journal(jp_resolved)
    elif manifest_path.exists():
        manifest = _read_json(manifest_path)
        require(
            manifest.get("authority_mode") == "adopted_native" or marker.exists(),
            "rollback_refused",
            "Rollback is permitted only for adopted_native or incomplete adoption runs.",
            3,
        )
    else:
        require(marker.exists(), "rollback_refused", "Run is not an adopted or incomplete adoption projection.", 3)

    shutil.rmtree(rdir)
    return {
        "rolled_back": True,
        "run_namespace": run_namespace,
        "original_journal_preserved": orig_check is not None or not locator_path.exists(),
        "original_journal": orig_check,
    }


__all__ = [
    "BACKUP_COMPLETE_FILENAME",
    "BACKUP_MANIFEST_FILENAME",
    "LOCATOR_FILENAME",
    "backup_manager_workspace_run",
    "bind_manager_run",
    "init_workspace_root",
    "inspect_manager_run",
    "manager_workspace_capabilities",
    "restore_manager_workspace_run",
    "resume_manager_run",
    "rollback_manager_adoption",
    "sync_manager_exports",
]
