"""Narrow ReviewSensei architecture-audit adapter, separate from PR review."""
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .architecture import check, digest, request
from .architecture_cadence import qualify
from .architecture_evidence import raw_hash, validate
from .architecture_store import journal, read_run, subjects
from .core import Refusal, canonical, load_bytes, parse, require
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


def owns_reservation(row, reservation):
    return row["state"] == "reserved" and row["tool"] == reservation


def settle(path, name, rid, raw, expected, *, reservation=None):
    with journal(path) as db:
        run = read_run(db, name)
        rows = subjects(db, run)
        check(rid in rows, "Unknown subject.")
        row = rows[rid]
        # Check under the same writer lock as settlement. Another process may
        # have imported the receipt or reserved a new attempt in the meantime.
        native = reservation is not None
        if native and not owns_reservation(row, reservation):
            return
        tool = json.loads(row["tool"]) if row["tool"] else None
        if row["state"] == "complete":
            check(row["raw"] == raw and retained(row)["report_digest"] == expected,
                  "Conflicting completed receipt.")
            return
        if not native:
            tool = dict(source="operator_import", expected=expected, reservation=tool if
                        row["state"] == "reserved" else None)
        check(row["state"] != "unavailable", "Cannot assess an unpinned repository or missing ADR.")
        try:
            if native:
                expected = parse(raw).get("report_digest")
            report = validate(raw, request(run, rid), run["manifest"]["locations"], expected)
            if native and tool.get("execution"):
                execution = load_bytes(tool["execution"])
                detail = parse(execution)
                check(detail["schema"] == "architecture-execution/v1" and
                      all(digest(detail[k]) == digest(report[k]) for k in (
                          "report_digest", "request_digest", "snapshot", "baseline_digest",
                          "evaluated_at", "coverage")), "Mismatched native execution evidence.")
                tool.update(execution_sha256=raw_hash(execution), execution_detail=detail)
        except (OSError, Refusal, TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
            reason = exc.code if isinstance(exc, Refusal) else "malformed_report"
            # An invalid reconciliation cannot release an in-flight reservation.
            if not native and row["state"] in ("reserved", "partial"):
                db.execute("INSERT INTO attempt VALUES(?,?,?,?,?,?)",
                           (run["run_id"], rid, "invalid", canonical(tool), raw, reason))
            else:
                record(db, run, rid, "invalid", tool, raw, reason)
            return reason
        state = "complete" if report["execution"] == "completed" else "partial"
        # A local failure must not consume events, replace a receipt or
        # authorize another producer call. Keep the original reservation and
        # receipt available to resume, even when qualification fails midway.
        db.execute("SAVEPOINT settlement")
        try:
            record(db, run, rid, state, tool, raw)
            if state == "complete":
                for other in subjects(db, run).values():
                    retained(other)
                qualify(db, run)
        except (sqlite3.Error, Refusal, KeyError, TypeError, ValueError, AttributeError, RecursionError):
            db.execute("ROLLBACK TO settlement")
            reason = "settlement_failed"
            db.execute("INSERT INTO attempt VALUES(?,?,?,?,?,?)",
                       (run["run_id"], rid, "invalid", canonical(tool), raw, reason))
            return reason
        finally:
            db.execute("RELEASE settlement")


def capability(executable, cwd):
    path = shutil.which(executable)
    require(path, "unsupported", "ReviewSensei unavailable.", 3)
    tool = dict(path=str(Path(path).absolute()), sha256=file_digest(path))
    code, help_text = isolated_call(tool, ["architecture-audit", "--help"], cwd, timeout=15)
    require(code == 0 and all(opt in help_text for opt in (b"--request", b"--repo", b"--approved-baseline")),
            "unsupported", "Installed ReviewSensei lacks the advisory architecture operation.", 3)
    return tool | dict(capability_sha256=raw_hash(help_text), receipt_file=b"--receipt" in help_text)


def dispatch(path, name, executable, *, retry=False, cache=None):
    with journal(path, readonly=True) as db:
        run = read_run(db, name)
    m = run["manifest"]
    errors = {}

    def reconcile(rid, raw, reservation):
        problem = settle(path, name, rid, raw, None, reservation=reservation)
        if problem:
            errors[rid] = problem

    caches = {}
    if cache:
        for repo in m["locations"]:
            target = Path(cache).resolve()
            if len(m["locations"]) > 1:
                target = Path(str(target) + "." + repo).resolve()
            check(not any(target.is_relative_to(Path(root)) for root in m["locations"].values()),
                  "Review caches must stay outside audited repositories.")
            caches[repo] = str(target)
    allowed = {"ready", "unsupported"} | ({"partial", "invalid"} if retry else set())
    for rid in sorted(m["locations"]):
        with journal(path, readonly=True) as db:
            saved = subjects(db, run)[rid]
        if saved["state"] == "reserved":
            # Read only the producer's original output. A missing or unfinished
            # file cannot release a reservation or authorize a second call.
            receipt = json.loads(saved["tool"]).get("receipt")
            if receipt:
                try:
                    raw = load_bytes(receipt)
                    validate(raw, request(run, rid), m["locations"], parse(raw)["report_digest"])
                except (OSError, Refusal, KeyError, TypeError, ValueError, AttributeError, RecursionError):
                    continue
                reconcile(rid, raw, saved["tool"])
            continue
        if saved["state"] not in allowed:
            continue
        with tempfile.TemporaryDirectory(prefix="manager-architecture-") as cwd:
            with journal(path) as db:
                row = subjects(db, run)[rid]
                if row["state"] not in allowed:
                    continue
                try:
                    tool = capability(executable, cwd)
                except (OSError, Refusal, ValueError):
                    record(db, run, rid, "unsupported", None, reason="architecture_audit_unavailable")
                    continue
                source = Path(cwd) / "request.json"
                source.write_bytes(row["request"])
                args = ["architecture-audit", "--request", str(source), "--approved-baseline",
                        digest(m["baseline"]), "--format", "json"]
                for repo, root in sorted(m["locations"].items()):
                    if Path(root).is_dir():
                        args.extend(["--repo", f"{repo}={root}"])
                parent = Path(str(Path(path).resolve()) + ".runs")
                parent.mkdir(mode=0o700, exist_ok=True)
                directory = Path(tempfile.mkdtemp(dir=parent))
                tool["receipt"] = str(directory / "report.json")
                if tool["receipt_file"]:
                    tool["execution"] = str(directory / "execution.json")
                    args.extend(["--receipt", tool["execution"]])
                if run["mode"] == "full":
                    args.append("--full")
                if cache:
                    # A Review cache belongs to one subject. Never evict a
                    # sibling's history by reusing the same file across repos.
                    args.extend(["--cache", caches[rid]])
                tool.update(profile=m["profile"], request_sha256=raw_hash(row["request"]), argv=args)
                record(db, run, rid, "reserved", tool, reason="reconcile_with_original_receipt")
            # Commit every reservation before the first possible producer effect.
            try:
                code, raw = isolated_call(tool, args, cwd, timeout=900)
            except (OSError, Refusal):
                continue  # A lost outcome is never relaunched by resume.
            if code == 0:
                # --receipt is the execution sidecar. Only stdout is an R1 report.
                tmp = directory / "stdout.tmp"
                tmp.write_bytes(raw)
                os.replace(tmp, tool["receipt"])
                reconcile(rid, raw, canonical(tool))
            else:
                with journal(path) as db:
                    if owns_reservation(subjects(db, run)[rid], canonical(tool)):
                        state = "invalid" if code == 2 else "reserved"
                        record(db, run, rid, state, tool, raw, f"review_exit_{code}")
    return errors
