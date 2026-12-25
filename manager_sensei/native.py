"""Single local dispatch boundary. Only fixed adapter code constructs argv."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import tempfile

from .core import (
    MAX_BYTES, KEYED_CODE_PROFILE, MUSE_CODE_PROFILE, TYPED_REVIEW_PROFILE,
    Refusal, ReviewWithheld, closed, now, require, sha,
)


def check(condition, message):
    require(condition, "native_evidence", message, 3)


def fields(value, required, where):
    check(type(value) is dict and set(required) <= value.keys(), f"Incomplete {where}.")
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path, *, dir_fd=None):
    """Validate and read the same open file, including files in a native QA bundle."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        raise Refusal("native_evidence", "A regular native input or evidence file is unavailable.", 3) from exc
    try:
        entry = os.fstat(fd)
        check(stat.S_ISREG(entry.st_mode), "Expected a regular native input or evidence file.")
        check(entry.st_size <= MAX_BYTES, "Native file exceeds the 1 MiB artifact limit.")
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_BYTES + 1)
        check(len(data) <= MAX_BYTES, "Native file exceeds the 1 MiB artifact limit.")
        return data
    finally:
        os.close(fd)


def freeze(root, name, source, expected):
    raw = read(source)
    check(digest(raw) == expected, "A selected input differs from its exact SHA-256.")
    target = root / name
    with target.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return raw


def executable(name):
    # Relative PATH entries (including the candidate checkout) cannot select a CLI.
    search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    found = shutil.which(name, path=search)
    check(found, f"The installed {name} executable is unavailable.")
    path = Path(found).resolve()
    return {"path": str(path), "sha256": file_digest(path)}


def file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


async def _read_process(program, argv, cwd, timeout, stdout_limit, env):
    loop = asyncio.get_running_loop()
    output = bytearray()
    complete = loop.create_future()
    closed = asyncio.Event()

    class Output(asyncio.SubprocessProtocol):
        def pipe_data_received(self, fd, data):
            if complete.done():
                return
            if len(output) + len(data) > stdout_limit:
                complete.set_exception(Refusal("native_evidence", "Native stdout exceeded its byte limit.", 3))
            else:
                output.extend(data)

        def connection_lost(self, error):
            if not complete.done():
                if error is None:
                    complete.set_result(None)
                else:
                    complete.set_exception(error)
            closed.set()

    grouped = os.name == "posix"
    transport, _ = await loop.subprocess_exec(Output, program, *argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=grouped)
    try:
        await asyncio.wait_for(complete, timeout)
        return transport.get_returncode(), bytes(output)
    except BaseException as exc:
        # Terminate the local invocation and any children still in its group.
        # The component's durable operation always needs its own reconciliation.
        if grouped:
            try:
                os.killpg(transport.get_pid(), signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                # On macOS, killpg() can raise EPERM after a fast child exits
                # before reaping; fall back to killing the child only if live.
                if transport.get_returncode() is None:
                    try:
                        transport.kill()
                    except ProcessLookupError:
                        pass
        if isinstance(exc, TimeoutError):
            raise Refusal("native_timeout", "The CLI deadline expired. Its effects require reconciliation.", 3) from exc
        raise
    finally:
        # Close inherited pipes and reap the direct child on every return path.
        transport.close()
        await closed.wait()


def invoke(tool, argv, cwd, *, timeout=120, max_stdout_bytes=None, env=None):
    """Bound the direct CLI's output. A process error conveys no effect certainty."""
    check(file_digest(tool["path"]) == tool["sha256"], "The reserved CLI executable changed.")
    check(isinstance(argv, (tuple, list)) and all(isinstance(arg, (str, Path)) for arg in argv),
          "Native arguments must be explicit text or paths.")
    stdout_limit = MAX_BYTES if max_stdout_bytes is None else max_stdout_bytes
    check(type(stdout_limit) is int and 0 < stdout_limit <= MAX_BYTES, "Invalid native stdout limit.")
    return asyncio.run(_read_process(tool["path"], argv, cwd, timeout, stdout_limit, env))


class Evidence:
    def __init__(self, handoff):
        self.handoff = handoff
        self.refs = []
        self.blobs = {}

    def add(self, kind, raw, path, *, media_type="application/json", ref=None):
        native = self.handoff["native"]
        key = digest(raw)
        details = {"path": str(path), "bytes": len(raw), "sha256": key, "media_type": media_type,
                   "producer": native["component"], "created_at": native["created_at"]}
        if ref is not None:
            closed(ref, details.keys(), "native artifact reference")
            producer = "qasensei" if native["component"] == "qa-sensei" else native["component"]
            check(ref["sha256"] == key and type(ref["bytes"]) is int and ref["bytes"] == len(raw)
                  and Path(ref["path"]).name == Path(path).name and ref["producer"] == producer
                  and ref["media_type"] == media_type, "Native ArtifactRef does not match the selected bytes.")
            details = ref
        self.blobs[key] = raw
        self.refs.append({"kind": kind, **details})

    def receipt(self, state, reason, *, candidate=None, criteria=None, effects="confirmed", obligations=()):
        h = self.handoff
        return {"schema": "sensei.manager.receipt/1.0", "workflow_id": h["workflow_id"],
                "task_id": h["task_id"], "handoff_operation_id": h["operation_id"],
                "component_run_ref": h["native"]["run_ref"], "candidate": candidate,
                "state": state, "effects": effects, "obligations": list(obligations),
                "criteria": criteria if criteria is not None else dict.fromkeys(h["task"]["acceptance"], "not_run"),
                "artifacts": self.refs, "reason": reason}


def adapter(role, profile=None):
    if role == "qa":
        from . import qa_adapter
        return qa_adapter
    if role == "code":
        if profile == KEYED_CODE_PROFILE:
            from . import keyed_adapter
            return keyed_adapter
        if profile == MUSE_CODE_PROFILE:
            from . import muse_adapter
            return muse_adapter
        from . import code_adapter
        return code_adapter
    if role == "review":
        from . import review_adapter
        return review_adapter
    if role == "manager":
        from . import continuity
        return continuity
    raise Refusal("unsupported_adapter", "This role has no fixed native CLI adapter.", 3)


def dispatch(journal, task_id, operation_id, revision, settings, *, submission=None):
    root = None
    receipt = None

    def prepare(h):
        nonlocal root
        impl = adapter(h["task"]["role"], h["profile_ref"])
        tool = executable(impl.COMPONENT)
        # Journal._prepare_intent invokes this after _reserve, inside
        # BEGIN IMMEDIATE for both dispatch and submit. Refusal rolls
        # the reservation back before any compatibility probe.
        preflight = getattr(impl, "preflight", None)
        typed = h["task"]["role"] == "review" and h["profile_ref"] == TYPED_REVIEW_PROFILE
        keyed = h["profile_ref"] == KEYED_CODE_PROFILE
        if keyed:
            from .code_install import qualify_installation
            code_build = qualify_installation(tool)
        if typed:
            from .review_authority import decision
            check(callable(preflight), "Typed Review requires an installation preflight.")
            authority = decision(h, journal, tool, settings)
            preflight(tool, journal.path.parent, typed=True)
        elif preflight is not None:
            preflight(tool, journal.path.parent)
        private = journal.path.with_name(journal.path.name + ".runs")
        private.mkdir(exist_ok=True, mode=0o700)
        check(private.is_dir() and not private.is_symlink(), "Select a private local run directory.")
        root = Path(tempfile.mkdtemp(prefix="run-", dir=private)).resolve()
        details = impl.prepare(h, settings, root, journal)
        intent = {"component": impl.COMPONENT, "tool": tool, "root": str(root),
                  "created_at": now(), "settings": settings, **details}
        if keyed:
            check(qualify_installation(tool) == code_build, "Code changed during inventory.")
            intent["code_installation"] = code_build
        if h["task"]["role"] == "qa" and "bundle" not in settings:
            intent["qa_admission"] = impl.admit(h | {"native": intent}, journal)
        if h["task"]["role"] == "review":
            provider = fields(details, ("provider",), "Review preparation")["provider"]
            intent.update(impl.qualify(tool, root=root, provider=provider, candidate=h["candidate"], typed=typed))
            if typed:
                from .typed_review import admit
                from .keyed_adapter import review_freeze
                frozen = review_freeze(journal, tool, settings["fixture_sha256"])
                if frozen is not None:
                    intent["code_freeze_sha256"] = frozen
                intent["review_authority"] = authority
                intent["typed"] = admit(h | {"native": intent}, journal)
        if h["profile_ref"] == MUSE_CODE_PROFILE:
            intent["verified_code_receipt_sha256"] = impl.pin_code_receipt(h | {"native": intent}, root)
        return intent

    try:
        if submission is None:
            h, launch = journal.dispatch_intent(task_id, operation_id, revision, settings, prepare)
        else:
            h, receipt = journal.reserve_submission(task_id, operation_id, revision, settings, prepare, **submission)
            launch = h is not None
    except BaseException:
        if root is not None:
            # If the transaction outcome is uncertain, keep inputs for the
            # owning operation. A failed lookup also leaves the files in place.
            intent = journal.operation(operation_id, kind="dispatch.v1")
            if not intent or intent["native"]["root"] != str(root):
                shutil.rmtree(root)
        raise
    if submission is not None:
        check(receipt is not None, "Missing native submission acknowledgement.")
    if launch:
        collect(journal, h, launch=True)
    return journal.report() if submission is None else receipt


def collect(journal, handoff, *, launch=False):
    # An already-settled intent never invokes another component process.
    before = journal.report()
    if not any(op["operation_id"] == handoff["operation_id"] for op in before["unresolved_operations"]):
        return
    evidence = Evidence(handoff)
    impl = adapter(handoff["task"]["role"], handoff["profile_ref"])
    try:
        if launch:
            impl.launch(handoff, journal)
        receipt = impl.observe(handoff, journal, evidence)
    except ReviewWithheld as exc:
        # No analysis invocation occurred. Keep the handoff and charge. This
        # is distinct from losing a one-shot response after process start.
        receipt = evidence.receipt("blocked", str(exc), effects="not_sent")
    except (OSError, Refusal, TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
        if handoff["profile_ref"] == KEYED_CODE_PROFILE and any(
                t["task_id"] == handoff["task_id"] and t["next_action"] in
                {"awaiting_independent_review", "settle_original_code"} for t in before["tasks"]):
            # A failed settlement read must never overwrite the recoverable freeze.
            raise Refusal("code_settlement_held", "Preserve the frozen run and original Review; settlement failed.", 3) from None
        # Never expose a provider diagnostic or treat a transport error as no effect.
        reason = exc.message if isinstance(exc, Refusal) else "Native evidence is missing or incompatible."
        receipt = evidence.receipt("blocked", reason, effects="unknown",
                                   obligations=["reconcile the original native operation"])
    op = "receipt." + sha(receipt)
    # Retry only the atomic write of these exact bytes if another stage advanced
    # the journal. A competing settlement must agree or return a visible refusal.
    try:
        journal.record(receipt, op, before["revision"], native_blobs=evidence.blobs)
    except Refusal as exc:
        if exc.code != "revision_conflict":
            raise
        journal.record(receipt, op, journal.report()["revision"], native_blobs=evidence.blobs)


def resume(journal):
    for pending in journal.report()["unresolved_operations"]:
        if pending["action"] == "read_existing_proposal":
            from .proposal import recover
            recover(journal, pending["operation_id"])
            continue
        h = journal.operation(pending["operation_id"])
        if h and h.get("dispatch") == "intent_committed":
            collect(journal, h)
    return journal.report()
