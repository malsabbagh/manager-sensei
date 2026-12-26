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
        self._consumed = set()

    def bind_workflow(self, workflow_sha: str, budget) -> None:
        prior = self.doc.get("workflow_sha")
        require(
            prior is None or prior == workflow_sha, "planner_attempt_context_mismatch",
            "An unfinished planner operation binds a different effective recipe or route.", 3,
        )
        self.doc["workflow_sha"] = workflow_sha
        # Charge prior elapsed time as well as the time spent in this process.
        # Completed-attempt budget is restored in execution order below.
        if self.path.exists():
            budget.restored_elapsed_seconds = max(0.0, time.time() - self.doc["started_at"])

    def _persist(self) -> None:
        _write(self.path, self.doc)

    def invoke(self, stage, number, budget, call):
        key = f"{stage}:{number}"
        self._consumed.add(key)
        entries = self.doc["attempts"]
        saved = entries.get(key)
        if saved is not None:
            state = saved["state"]
            require(
                state not in ("possibly_sent",),
                "planner_attempt_uncertain",
                f"Planner stage {stage!r}, attempt {number}, may have been sent without a durable outcome; holding.",
                3,
            )
            if state in ("completed", "rejected"):
                require(
                    saved["call_index"] == budget.calls_used + 1,
                    "planner_attempt_context_mismatch", "Retained planner attempts do not match execution order.", 3,
                )
                budget.calls_used += 1
                budget.bytes_sent += saved["request_bytes"]
                budget.bytes_received += saved["response_bytes"]
                self.recovered.append({"stage": stage, "attempt": number, "state": state})
                if state == "rejected":
                    raise Refusal(**saved["refusal"])
                return copy.deepcopy(saved["artifact"]), copy.deepcopy(saved["receipt"]), {}
            require(state == "prepared", "planner_attempt_journal_invalid", "Unknown planner attempt state.", 3)
        entries[key] = {"state": "prepared"}
        self._persist()
        response_seen = False

        def before_send(call_index: int, request_bytes: int) -> None:
            entries[key].update(state="possibly_sent", call_index=call_index, request_bytes=request_bytes)
            self._persist()
            self.new_sends += 1

        def response_returned() -> None:
            nonlocal response_seen
            response_seen = True

        budget.before_dispatch = before_send
        budget.response_returned = response_returned
        received_before = budget.bytes_received
        try:
            artifact, receipt, projected = call()
        except Refusal as exc:
            if entries[key]["state"] == "prepared":
                # A local refusal happened before the transport boundary.
                del entries[key]
                self._consumed.discard(key)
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

    def assert_recovered(self) -> None:
        require(
            self._consumed == self.doc["attempts"].keys(),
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
