"""Narrow ReviewSensei architecture-audit adapter, separate from PR review."""
import json
from pathlib import Path
import shutil
import tempfile

from .architecture import check, digest, request
from .architecture_cadence import qualify
from .architecture_evidence import raw_hash, validate
from .architecture_store import journal, read_run, subjects
from .core import Refusal, canonical, parse, require
from .native import file_digest
from .review_adapter import isolated_call


def retained(row):
    if row["state"] not in ("complete", "partial"):
        return None
    check(raw_hash(row["raw"]) == row["raw_sha"], "Corrupt retained receipt.")
    report = parse(row["raw"])
    check(report["request_digest"] == raw_hash(row["request"])
          and report["report_digest"] == digest({k: v for k, v in report.items() if k != "report_digest"})
          and (report["execution"] == "completed") == (row["state"] == "complete"),
          "Changed retained report or state.")
    return report


def record(db, run, rid, state, tool, raw=None, reason=None):
    db.execute("INSERT INTO attempt VALUES(?,?,?,?,?,?)",
               (run["run_id"], rid, state, canonical(tool), raw, reason))
    db.execute("""UPDATE subject SET state=?,tool=?,raw=?,raw_sha=?,details=? WHERE run=? AND repo=?""",
               (state, canonical(tool), raw, raw_hash(raw) if raw is not None else None, canonical(reason),
                run["run_id"], rid))


def settle(path, name, rid, raw, expected, *, native=False):
    with journal(path) as db:
        run = read_run(db, name)
        rows = subjects(db, run)
        check(rid in rows, "Unknown subject.")
        row = rows[rid]
        tool = json.loads(row["tool"]) if row["tool"] else None
        if row["state"] == "complete":
            check(row["raw"] == raw and retained(row)["report_digest"] == expected,
                  "Conflicting completed receipt.")
            return
        if native:
            check(row["state"] == "reserved", "Reservation was already reconciled.")
        else:
            tool = dict(source="operator_import", expected=expected, reservation=tool if
                        row["state"] == "reserved" else None)
        check(row["state"] != "unavailable", "Cannot assess an unpinned repository or missing ADR.")
        try:
            if native:
                expected = parse(raw).get("report_digest")
            report = validate(raw, request(run, rid), run["manifest"]["locations"], expected)
        except (Refusal, TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
            reason = exc.code if isinstance(exc, Refusal) else "malformed_report"
            # An invalid reconciliation cannot release an in-flight reservation.
            if not native and row["state"] in ("reserved", "partial"):
                db.execute("INSERT INTO attempt VALUES(?,?,?,?,?,?)",
                           (run["run_id"], rid, "invalid", canonical(tool), raw, reason))
            else:
                record(db, run, rid, "invalid", tool, raw, reason)
            return reason
        state = "complete" if report["execution"] == "completed" else "partial"
        record(db, run, rid, state, tool, raw)
        if state == "complete":
            for other in subjects(db, run).values():
                retained(other)
            qualify(db, run)


def capability(executable, cwd):
    path = shutil.which(executable)
    require(path, "unsupported", "ReviewSensei unavailable.", 3)
    tool = dict(path=str(Path(path).absolute()), sha256=file_digest(path))
    code, help_text = isolated_call(tool, ["architecture-audit", "--help"], cwd, timeout=15)
    require(code == 0 and all(opt in help_text for opt in (b"--request", b"--repo", b"--approved-baseline")),
            "unsupported", "Installed ReviewSensei lacks the advisory architecture operation.", 3)
    return tool | dict(capability_sha256=raw_hash(help_text))


def dispatch(path, name, executable, *, retry=False, cache=None):
    with journal(path, readonly=True) as db:
        run = read_run(db, name)
    m = run["manifest"]
    allowed = {"ready", "unsupported"} | ({"partial", "invalid"} if retry else set())
    for rid in sorted(m["locations"]):
        with tempfile.TemporaryDirectory(prefix="manager-architecture-") as cwd:
            with journal(path) as db:
                row = subjects(db, run)[rid]
                if row["state"] not in allowed:
                    continue
                try:
                    tool = capability(executable, cwd)
                except (OSError, Refusal):
                    record(db, run, rid, "unsupported", None, reason="architecture_audit_unavailable")
                    continue
                source = Path(cwd) / "request.json"
                source.write_bytes(row["request"])
                args = ["architecture-audit", "--request", str(source), "--approved-baseline",
                        digest(m["baseline"]), "--format", "json"]
                for repo, root in sorted(m["locations"].items()):
                    if Path(root).is_dir():
                        args.extend(["--repo", f"{repo}={root}"])
                if cache:
                    args.extend(["--cache", str(Path(cache).resolve())])
                tool.update(profile=m["profile"], request_sha256=raw_hash(row["request"]), argv=args)
                record(db, run, rid, "reserved", tool, reason="reconcile_with_original_receipt")
            # Commit every reservation before the first possible producer effect.
            try:
                code, raw = isolated_call(tool, args, cwd, timeout=900)
            except (OSError, Refusal):
                continue  # A lost outcome is never relaunched by resume.
            if code == 0:
                settle(path, name, rid, raw, None, native=True)
            else:
                with journal(path) as db:
                    if subjects(db, run)[rid]["state"] == "reserved":
                        state = "invalid" if code == 2 else "reserved"
                        record(db, run, rid, state, tool, raw, f"review_exit_{code}")
