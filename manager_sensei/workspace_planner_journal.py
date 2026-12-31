"""Private Manager-owned recovery journal for one bound planner revision.

Only validated results, observed stage diagnostics, non-secret counters and
identity digests are retained. Dispatch cannot proceed until the possible send
is durable. A transport exception is not evidence that a request was unsent.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # No cross-process directory fence on this platform.
    fcntl = None

from .core import Refusal, canonical, require, sha
from .outbound_privacy import require_export_clean

JOURNAL = "planner-attempts.json"
_SCHEMA = "sensei.manager.planner-attempts/1.0"
_local = threading.local()


@contextmanager
def planner_writer(run_dir: Path):
    """Fence the run directory itself; never create/reset a lock file."""
    require(fcntl is not None, "planner_writer_unsupported", "Planner resume needs a supported local writer fence.", 3)
    fd = os.open(run_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        st = os.fstat(fd)
        key = st.st_dev, st.st_ino
        held = getattr(_local, "planner_writers", None)
        if held is None:
            held = _local.planner_writers = set()
        if key in held:
            yield
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Refusal("planner_writer_busy", "Another process is writing this planner run.", 3) from exc
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)
    finally:
        os.close(fd)


def load_attempts(path: Path):
    require(not path.is_symlink(), "planner_attempt_journal_invalid", "Planner attempt journal must be a native file.", 3)
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_bytes())
        require(
            isinstance(doc, dict) and doc.get("schema") == _SCHEMA
            and isinstance(doc.get("attempts"), dict)
            and doc.get("digest") == sha({k: v for k, v in doc.items() if k != "digest"}),
            "planner_attempt_journal_invalid", "The native planner attempt journal is invalid.", 3,
        )
    except (OSError, ValueError, Refusal) as exc:
        raise Refusal("planner_attempt_journal_invalid", "Cannot verify the native planner attempt journal.", 3) from exc
    return doc


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, doc: dict) -> None:
    payload = {k: v for k, v in doc.items() if k != "digest"}
    data = canonical(dict(payload, digest=sha(payload))) + b"\n"
    # This is the native commit record, not a disposable workspace export.
    # Sync both bytes and directory entry before permitting the next effect.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".planner-attempt-", delete=False) as stream:
        tmp = Path(stream.name)
    try:
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        _sync_directory(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


class PlannerAttemptJournal:
    def __init__(self, path: Path, *, binding: dict, context_sha: str):
        self.path = path
        self.doc = load_attempts(path) or {
            "schema": _SCHEMA, "binding": binding, "context_sha": context_sha,
            "workflow_sha": None, "started_at": time.time(), "attempts": {},
        }
        require(
            self.doc.get("binding") == binding and self.doc.get("context_sha") == context_sha,
            "planner_attempt_context_mismatch",
            "An unfinished planner operation binds different inputs or scope; resume the original operation.",
            3,
        )
        self.new_sends = 0
        self.recovered = []
        self._resume_prefix: tuple[str, ...] = ()
        self._prefix_position = 0

    def bind_workflow(self, workflow_sha: str, budget) -> None:
        """Restore the durable prefix into a fresh budget before the first dispatch."""
        require(
            not (budget.calls_used or budget.bytes_sent or budget.bytes_received or budget.attempts),
            "planner_attempt_context_mismatch",
            "Cannot restore planner accounting over an already used budget.", 3,
        )
        prior = self.doc.get("workflow_sha")
        require(
            prior is None or prior == workflow_sha, "planner_attempt_context_mismatch",
            "An unfinished planner operation binds a different effective recipe or route.", 3,
        )
        self.doc["workflow_sha"] = workflow_sha
        # Reserve the original operation's whole recorded budget before any
        # stage can attempt a new call. Historical replay is not another charge.
        if self.path.exists():
            budget.restored_elapsed_seconds = max(0.0, time.time() - self.doc["started_at"])
        entries = self.doc["attempts"]
        sent = []
        prepared = []
        for key, record in entries.items():
            state = record.get("state")
            if state == "prepared":
                prepared.append(key)
                continue
            require(
                state in ("possibly_sent", "completed", "rejected")
                and type(record.get("call_index")) is int
                and type(record.get("request_bytes")) is int and record["request_bytes"] >= 0
                and type(record.get("response_bytes", 0)) is int and record.get("response_bytes", 0) >= 0,
                "planner_attempt_journal_invalid", "Retained planner accounting is invalid.", 3,
            )
            sent.append((record["call_index"], key, record))
        sent.sort(key=lambda occurrence: occurrence[0])
        require(
            [index for index, _, _ in sent] == list(range(1, len(sent) + 1))
            and len(prepared) <= 1,
            "planner_attempt_journal_invalid", "Retained planner accounting has an invalid order.", 3,
        )
        # Freeze precisely the occurrences loaded at this process start.
        # Fresh repairs appended later never extend this replay prefix.
        self._resume_prefix = tuple([key for _, key, _ in sent] + prepared)
        budget.calls_used = len(sent)
        budget.bytes_sent = sum(row["request_bytes"] for _, _, row in sent)
        budget.bytes_received = sum(row.get("response_bytes", 0) for _, _, row in sent)
        budget.attempts = [row["wire"] for _, _, row in sent if "wire" in row]
        # A durable send marker can outlive a lost response. Retain its
        # unsettled usage without fabricating wire evidence.
        budget.restored_unsettled_provider_attempts = sum(
            "provider_intent" in row and "wire" not in row for _, _, row in sent
        )

    def _persist(self) -> None:
        _write(self.path, self.doc)

    def invoke(self, stage, number, budget, call):
        key = f"{stage}:{number}"
        entries = self.doc["attempts"]
        if self._prefix_position < len(self._resume_prefix):
            require(
                self._resume_prefix[self._prefix_position] == key,
                "planner_attempt_context_mismatch",
                "A retained attempt no longer matches the next planner stage; no new request sent.",
                3,
            )
            self._prefix_position += 1
        else:
            require(key not in entries, "planner_attempt_context_mismatch",
                    "The planner tried to use a settled attempt twice.", 3)
        saved = entries.get(key)
        if saved is not None:
            state = saved["state"]
            require(
                state != "possibly_sent",
                "planner_attempt_uncertain",
                f"Planner stage {stage!r}, attempt {number}, may have been sent without a durable outcome; holding.",
                3,
            )
            if state in ("completed", "rejected"):
                self.recovered.append({"stage": stage, "attempt": number, "state": state})
                if state == "rejected":
                    raise Refusal(**saved["refusal"])
                require_export_clean(saved["artifact"], destination="manager:planner-cache")
                require_export_clean(saved["receipt"], destination="manager:planner-cache")
                return copy.deepcopy(saved["artifact"]), copy.deepcopy(saved["receipt"]), {}
            require(state == "prepared", "planner_attempt_journal_invalid", "Unknown planner attempt state.", 3)
        entries[key] = {"state": "prepared"}
        self._persist()
        response_seen = False

        def before_send(call_index: int, request_bytes: int):
            # Each launch starts with a fresh marker. Only this launch's
            # response callback can attach wire evidence to it.
            entries[key] = {"state": "possibly_sent", "call_index": call_index, "request_bytes": request_bytes}
            for name, binding in (("provider_intent", budget.dispatch_binding), ("checkpoint_intent", budget.evidence_binding)):
                if binding is not None:
                    entries[key][name] = copy.deepcopy(binding)
            self._persist()
            self.new_sends += 1

            def not_sent() -> None:
                # The prepared-refusal path below removes this entry durably.
                entries[key] = {"state": "prepared"}
                self.new_sends -= 1

            return not_sent

        def response_returned(evidence: dict) -> None:
            nonlocal response_seen
            for name in ("provider_intent", "checkpoint_intent"):
                require(evidence.get(name) == entries[key].get(name), "planner_attempt_journal_invalid",
                        "The planner response does not match the durable intent.", 3)
            entries[key]["wire"] = evidence
            response_seen = (
                evidence["finish_reason"] not in (
                    "interrupted_http_body", "interrupted_cli_output", "cli_input_not_delivered",
                )
                and evidence.get("process_cleanup_confirmed") is not False
            )
            # Preserve the observed wire identity before classification. A
            # durable outcome is still required to settle this possibly_sent call.
            entries[key]["response_bytes"] = evidence["response_bytes"]
            self._persist()

        budget.before_dispatch = before_send
        budget.response_returned = response_returned
        received_before = budget.bytes_received
        try:
            artifact, receipt, projected = call()
        except Refusal as exc:
            if entries[key]["state"] == "prepared":
                # A local refusal happened before the transport boundary.
                del entries[key]
                if entries:
                    self._persist()
                else:
                    self.finish()
            else:
                if not response_seen:
                    # Even timeout/connection errors can follow provider acceptance.
                    raise Refusal(
                        "planner_attempt_uncertain",
                        f"Planner stage {stage!r}, attempt {number}, lacks a durable response; holding.",
                        3,
                    ) from exc
                entries[key].update(
                    state="rejected", response_bytes=budget.bytes_received - received_before,
                    refusal={"code": exc.code, "message": exc.message, "exit_code": exc.exit_code},
                )
                self._persist()
            raise
        finally:
            budget.before_dispatch = None
            budget.response_returned = None
        require(
            response_seen and entries[key]["state"] == "possibly_sent",
            "planner_attempt_journal_invalid", "Planner returned without the recorded transport boundary.", 3,
        )
        entries[key].update(
            state="completed", response_bytes=budget.bytes_received - received_before,
            artifact=artifact, receipt=receipt,
        )
        self._persist()
        return artifact, receipt, projected

    def receipts(self) -> list[dict]:
        """Retain accounted sends after retiring the interrupted-operation log."""
        receipts = []
        for key, saved in self.doc["attempts"].items():
            state = saved["state"]
            if state not in ("completed", "rejected"):
                continue
            stage, attempt = key.rsplit(":", 1)
            row = {
                "stage": stage, "attempt": int(attempt), "state": state,
                "call_index": saved["call_index"], "request_bytes": saved["request_bytes"],
                "response_bytes": saved["response_bytes"],
            }
            if "wire" in saved:
                row.update(saved["wire"])
            if state == "completed":
                row.update(artifact_sha256=sha(saved["artifact"]), receipt_sha256=sha(saved["receipt"]))
            else:
                row["refusal_code"] = saved["refusal"]["code"]
            receipts.append(row)
        return sorted(receipts, key=lambda row: row["call_index"])

    def confirmed_rejections(self, stage: str) -> int:
        return sum(
            key.rsplit(":", 1)[0] == stage and saved["state"] == "rejected"
            for key, saved in self.doc["attempts"].items()
        )

    def assert_terminal_stage(self, stage: str) -> None:
        """Hold if a terminal refusal would silently discard a retained later attempt."""
        require(
            not any(key.rsplit(":", 1)[0] == stage for key in self._resume_prefix[self._prefix_position:]),
            "planner_attempt_context_mismatch",
            "A terminal stage refusal conflicts with a later retained attempt for that stage; holding.",
            3,
        )

    def assert_recovered(self) -> None:
        """Check only the frozen restart prefix, not the newly executed suffix."""
        require(
            self._prefix_position == len(self._resume_prefix),
            "planner_attempt_context_mismatch", "Some retained attempts no longer match the effective execution path.", 3,
        )

    def seal_projection(self, publication: dict) -> None:
        self.assert_recovered()
        self.doc["publication"] = publication
        self._persist()

    def finish(self) -> None:
        if self.path.exists():
            self.path.unlink()
            _sync_directory(self.path.parent)
