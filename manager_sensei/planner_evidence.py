"""Bind an explicitly supplied evidence selection to Manager's native planner state."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from hashlib import sha256

from .core import Refusal, sha
from .core_snapshot import MAX_BYTES, verify_snapshot

EVIDENCE_REFUSAL = "planner_evidence_refused"


class EvidenceRefusal(Refusal):
    def __init__(self) -> None:
        super().__init__(EVIDENCE_REFUSAL, "Required planner evidence is missing, changed or outside the grant.", 3)


class _Evidence:
    def __init__(self, load_snapshot, load_grant, selection):
        self.load_snapshot = load_snapshot
        self.load_grant = load_grant
        self.selection = deepcopy(selection)
        self.closed = False
        self.record = None

    def _read(self):
        try:
            if self.closed:
                raise EvidenceRefusal()
            raw = self.load_snapshot()
            grant, roots = deepcopy(self.load_grant())
            if type(raw) is not bytes or len(raw) > MAX_BYTES:
                raise EvidenceRefusal()
            if verify_snapshot(raw, grant=grant, roots=roots)["status"] != "verified":
                raise EvidenceRefusal()
            identity = {
                "schema": "sensei.manager.planner-evidence/1", "role": "manager",
                "snapshot_sha256": sha256(raw).hexdigest(), "snapshot_digest": grant["snapshot_digest"],
                "selection_sha256": sha(self.selection), "scope_sha256": grant["scope_digest"],
                "policy_sha256": grant["policy_digest"], "repositories_sha256": sha(grant["repositories"]),
                "grant_sha256": sha(grant),
            }
            return raw, grant, roots, identity
        except Exception:
            raise EvidenceRefusal() from None

    def select(self, retained):
        raw, grant, roots, identity = self._read()
        if retained is not None:
            if (not isinstance(retained, dict) or set(retained) != {"binding", "impact", "digest"}
                    or retained["binding"] != identity or retained["digest"] != sha([identity, retained["impact"]])
                    or not isinstance(retained["impact"], dict) or retained["impact"].get("status") != "ready"):
                raise EvidenceRefusal()
            if self.record is not None and self.record != retained:
                raise EvidenceRefusal()
            self.record = deepcopy(retained)
            return deepcopy(retained["impact"])
        if self.record is not None:
            if self.record["binding"] != identity:
                raise EvidenceRefusal()
            return deepcopy(self.record["impact"])
        from .planner_impact import plan_impact

        impact = plan_impact(raw, grant=grant, roots=roots, request=self.selection)
        if impact["status"] == "ready":
            self.record = {"binding": identity, "digest": sha([identity, impact]), "impact": deepcopy(impact)}
        return impact

    def check(self) -> None:
        if self.record is None or self._read()[3] != self.record["binding"]:
            raise EvidenceRefusal()


_active: ContextVar[_Evidence | None] = ContextVar("manager_planner_evidence", default=None)


@contextmanager
def planner_evidence(load_snapshot, load_grant, *, selection):
    """Supply immutable facts and a current native grant for one logical planner job."""
    if _active.get() is not None or not callable(load_snapshot) or not callable(load_grant) or type(selection) is not dict:
        raise EvidenceRefusal()
    current = _Evidence(load_snapshot, load_grant, selection)
    token = _active.set(current)
    try:
        yield
    finally:
        current.closed = True
        current.record = None
        _active.reset(token)


def current_evidence():
    return _active.get()


def restore_evidence(draft, journal_record=None, *, sealed=False):
    """Recheck retained evidence. Only planning may select fresh evidence."""
    record = draft.get("checkpoint_evidence") if isinstance(draft, dict) else None
    stages = draft.get("stages") if isinstance(draft, dict) else None
    markers = [value["checkpoint_evidence_sha256"] for value in stages.values()
               if isinstance(value, dict) and "checkpoint_evidence_sha256" in value] if isinstance(stages, dict) else []
    if markers and (not isinstance(record, dict) or any(v != record.get("digest") for v in markers)):
        raise EvidenceRefusal()
    if journal_record is not None and record is not None and journal_record != record:
        raise EvidenceRefusal()
    retained = journal_record if journal_record is not None else record
    active = current_evidence()
    if active is None:
        if retained is not None:
            raise EvidenceRefusal()
        return None
    if sealed and retained is None:
        raise EvidenceRefusal()
    return active.select(retained)
