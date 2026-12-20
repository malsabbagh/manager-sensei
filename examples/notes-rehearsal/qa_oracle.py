#!/usr/bin/env python3
"""Standalone QA oracle for the notes rehearsal (Issue #81).

Pure Python 3.11+ standard library only. Zero external or repo imports.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import http.cookiejar
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ORACLE_SPEC: dict[str, object] = {
    "schema": "notes_rehearsal_qa_oracle_v1",
    "version": "1.0.0",
    "criteria": {
        "C-store": "SqliteNoteStore persists pinned note and integrity_digest across reconnect.",
        "C-save": "HTTP app returns 404 before save, Saved + exact text on POST /notes, exact text on reload.",
        "C-restart": "Note survives clean app-only restart on same SQLite file with distinct pid/instance and identical artifact/datastore.",
        "C-landed": "Landed commit passes C-restart on isolated SQLite file with non-reused datastore_id.",
    },
    "faults": {
        "missing-replacement": "replacement_proof",
        "changed-datastore": "datastore_continuity",
        "unavailable-browser": "browser_runtime",
        "readiness-timeout": "readiness_probe",
        "uncertain-cleanup": "cleanup_state",
    },
    "exit_codes": {"passed": 0, "failed": 1, "blocked": 3},
}

ORACLE_SHA256 = hashlib.sha256(
    json.dumps(ORACLE_SPEC, sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()

EXIT_CODES = {"passed": 0, "failed": 1, "blocked": 3}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_stdout(repo: Path, args: list[str]) -> bytes:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True)
    return res.stdout


def _commit_tree_sha(repo: Path, commit: str) -> str:
    return _git_stdout(repo, ["rev-parse", f"{commit}^{{tree}}"]).decode("utf-8").strip()


def _commit_mode(repo: Path, commit: str) -> str:
    src = _git_stdout(repo, ["show", f"{commit}:src/service/app.py"]).decode("utf-8")
    match = re.search(r'APP_MODE\s*=\s*["\'](memory|sqlite)["\']', src)
    if not match:
        raise ValueError(f"Cannot determine APP_MODE for {commit}")
    return match.group(1)


def _artifact_digest(repo: Path, commit: str) -> str:
    tree_sha = _commit_tree_sha(repo, commit)
    listing = _git_stdout(repo, ["ls-tree", "-r", "-z", commit])
    hasher = hashlib.sha256()
    hasher.update(f"tree:{tree_sha}\n".encode("utf-8"))
    entries: list[tuple[str, str]] = []
    for raw in listing.split(b"\x00"):
        if not raw:
            continue
        meta, path_b = raw.split(b"\t", 1)
        fields = meta.decode("ascii").split(" ")
        if len(fields) < 3 or fields[1] != "blob":
            raise RuntimeError(f"Unsupported non-blob git tree entry: {path_b.decode('utf-8', errors='replace')}")
        entries.append((path_b.decode("utf-8"), fields[2]))
    for rel_path, blob_sha in sorted(entries):
        blob = _git_stdout(repo, ["cat-file", "blob", blob_sha])
        hasher.update(f"file:{rel_path}:{blob_sha}:{len(blob)}\n".encode("utf-8"))
        hasher.update(blob)
    return hasher.hexdigest()


def _extract_commit(repo: Path, commit: str, dest: Path) -> None:
    archive = _git_stdout(repo, ["archive", "--format=tar", commit])
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        for member in tf.getmembers():
            target = (root / member.name).resolve()
            if not target.is_relative_to(root):
                raise RuntimeError(f"Unsafe archive entry: {member.name}")
            if not (member.isreg() or member.isdir()):
                raise RuntimeError(f"Refusing non-regular archive entry: {member.name}")
            tf.extract(member, path=root)


def _sanitize_text(text: str, replacements: list[tuple[str, str]]) -> str:
    out = text
    for old, new in replacements:
        if old:
            out = out.replace(old, new)
    return out[:500]


def _read_sanitized_logs(log_paths: list[Path], replacements: list[tuple[str, str]]) -> list[str]:
    lines: list[str] = []
    for path in log_paths:
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            clean = _sanitize_text(line.strip(), replacements)
            if clean:
                lines.append(clean)
            if len(lines) >= 20:
                return lines
    return lines


def _fresh_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )


def _http_request(
    opener: urllib.request.OpenerDirector,
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def _stop_process(proc: subprocess.Popen[bytes], terminated_pids: list[int]) -> None:
    if proc.poll() is not None:
        if proc.pid not in terminated_pids:
            terminated_pids.append(proc.pid)
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=3.0)
    except OSError:
        pass
    if proc.pid not in terminated_pids:
        terminated_pids.append(proc.pid)


def _launch_server(
    extract_dir: Path,
    mode: str,
    db_path: Path,
    ready_file: Path,
    log_path: Path,
    instance_id: str,
    artifact_sha256: str,
    procs: list[subprocess.Popen[bytes]],
    *,
    readiness_timeout: float = 20.0,
) -> tuple[dict[str, object] | None, str | None, subprocess.Popen[bytes]]:
    cmd = [
        sys.executable,
        str(extract_dir / "notes_app.py"),
        "--mode",
        mode,
        "--db",
        str(db_path),
        "--port",
        "0",
        "--instance-id",
        instance_id,
        "--artifact-sha256",
        artifact_sha256,
        "--ready-file",
        str(ready_file),
    ]
    log_file = log_path.open("ab")
    try:
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, cwd=str(extract_dir))
    finally:
        log_file.close()
    procs.append(proc)
    deadline = time.monotonic() + readiness_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None, f"process_exited:{proc.returncode}", proc
        if ready_file.is_file():
            try:
                ready = json.loads(ready_file.read_text(encoding="utf-8"))
                url = str(ready["url"])
                status, body = _http_request(_fresh_opener(), f"{url}/health", timeout=2.0)
                if status == 200:
                    health = json.loads(body)
                    health["url"] = url
                    return health, None, proc
            except (OSError, ValueError, KeyError, urllib.error.URLError):
                pass
        time.sleep(0.05)
    return None, "readiness_timeout", proc


def _record_check(checks: list[dict[str, object]], name: str, ok: bool, detail: str, payload: object = None) -> None:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8") if payload is not None else b""
    checks.append(
        {
            "name": name,
            "ok": ok,
            "detail": detail,
            "digest_sha256": _sha256_bytes(raw),
            "size_bytes": len(raw),
        }
    )


def _run_c_store(extract_dir: Path, temp_dir: Path, note_id: str, note_text: str, checks: list[dict[str, object]]) -> tuple[str, str | None, dict[str, object] | None, str | None]:
    store_py = extract_dir / "src" / "storage" / "sqlite_store.py"
    if not store_py.is_file():
        _record_check(checks, "sqlite_store_exists", False, "src/storage/sqlite_store.py missing")
        return "failed", None, {"reason": "missing_sqlite_store", "path": "src/storage/sqlite_store.py"}, None
    spec = importlib.util.spec_from_file_location("rehearsal_sqlite_store", store_py)
    if spec is None or spec.loader is None:
        return "blocked", None, {"reason": "sqlite_store_import_failed"}, "store_loader"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_path = temp_dir / "store-check.sqlite"
    store1 = module.SqliteNoteStore(db_path)
    try:
        ds1 = str(store1.datastore_id)
        saved_id = store1.save(note_text, note_id=note_id)
        digest1 = store1.integrity_digest(saved_id)
    finally:
        store1.close()
    store2 = module.SqliteNoteStore(db_path)
    try:
        ds2 = str(store2.datastore_id)
        got_text = store2.get(saved_id)
        digest2 = store2.integrity_digest(saved_id)
    finally:
        store2.close()
    ok = saved_id == note_id and got_text == note_text and digest1 is not None and digest1 == digest2 and ds1 == ds2
    _record_check(
        checks,
        "sqlite_reconnect_persistence",
        ok,
        "ok" if ok else "mismatch_after_reconnect",
        {"note_id": saved_id, "digest_match": digest1 == digest2, "datastore_match": ds1 == ds2},
    )
    if not ok:
        return "failed", ds2, {"reason": "sqlite_reconnect_mismatch", "expected_text": note_text, "observed_text": got_text}, None
    return "passed", ds2, None, None


def _run_save_flow(url: str, note_id: str, note_text: str, checks: list[dict[str, object]]) -> tuple[bool, dict[str, object] | None]:
    opener = _fresh_opener()
    encoded_id = urllib.parse.quote(note_id, safe="")
    escaped_text = html.escape(note_text)
    s_pre, b_pre = _http_request(opener, f"{url}/notes/{encoded_id}")
    _record_check(checks, "pre_save_absent_404", s_pre == 404, f"status={s_pre}", {"status": s_pre})
    if s_pre != 404:
        return False, {"reason": "note_not_absent_before_save", "http_status": s_pre, "body_preview": b_pre[:160]}
    form = urllib.parse.urlencode({"note_id": note_id, "text": note_text}).encode("utf-8")
    s_post, b_post = _http_request(
        opener,
        f"{url}/notes",
        method="POST",
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    post_ok = s_post == 200 and "Saved" in b_post and escaped_text in b_post and html.escape(note_id) in b_post
    _record_check(checks, "post_notes_saved", post_ok, f"status={s_post}", {"status": s_post, "bytes": len(b_post)})
    if not post_ok:
        return False, {"reason": "save_confirmation_failed", "http_status": s_post, "body_preview": b_post[:160]}
    s_rel, b_rel = _http_request(opener, f"{url}/notes/{encoded_id}")
    rel_ok = s_rel == 200 and escaped_text in b_rel
    _record_check(checks, "reload_note_exact", rel_ok, f"status={s_rel}", {"status": s_rel, "bytes": len(b_rel)})
    if not rel_ok:
        return False, {"reason": "reload_note_failed", "http_status": s_rel, "body_preview": b_rel[:160]}
    return True, None


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone QA oracle for notes rehearsal")
    parser.add_argument("--criterion", required=True, choices=("C-store", "C-save", "C-restart", "C-landed"))
    parser.add_argument("--repo", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--note-text", default="alpha-note-81")
    parser.add_argument("--note-id", default="note-alpha-81")
    parser.add_argument("--compare-datastore-id", default=None)
    parser.add_argument(
        "--fault",
        default=None,
        choices=(
            "missing-replacement",
            "changed-datastore",
            "unavailable-browser",
            "readiness-timeout",
            "uncertain-cleanup",
        ),
    )
    parser.add_argument("--output", default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo = Path(args.repo).resolve()
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="qa-oracle-", dir=str(work_dir)))
    extract_dir = temp_dir / "repo"
    procs: list[subprocess.Popen[bytes]] = []
    terminated_pids: list[int] = []
    removed_paths: list[str] = []
    remaining: list[str] = []
    log_paths: list[Path] = []
    checks: list[dict[str, object]] = []
    process_evidence: dict[str, object] = {}
    witness: dict[str, object] | None = None
    unverified_checkpoint: str | None = None
    datastore_id: str | None = None
    outcome = "blocked"
    tree_sha = ""
    mode = ""
    artifact_sha256 = ""
    replacements = [(str(Path.home()), "<HOME>"), (str(work_dir), "<WORK_DIR>"), (str(repo), "<REPO>")]

    try:
        tree_sha = _commit_tree_sha(repo, args.commit)
        mode = _commit_mode(repo, args.commit)
        artifact_sha256 = _artifact_digest(repo, args.commit)
        _extract_commit(repo, args.commit, extract_dir)

        if args.fault == "unavailable-browser":
            unverified_checkpoint = "browser_runtime"
            witness = {"reason": "fault_injected_unavailable_browser"}
            outcome = "blocked"
        elif args.fault == "readiness-timeout" and args.criterion == "C-store":
            unverified_checkpoint = "readiness_probe"
            witness = {"reason": "fault_injected_readiness_timeout"}
            outcome = "blocked"
        elif args.fault == "missing-replacement" and args.criterion in ("C-store", "C-save"):
            unverified_checkpoint = "replacement_proof"
            witness = {"reason": "fault_injected_missing_replacement"}
            outcome = "blocked"
        elif args.fault == "changed-datastore" and args.criterion in ("C-store", "C-save"):
            unverified_checkpoint = "datastore_continuity"
            witness = {"reason": "fault_injected_changed_datastore"}
            outcome = "blocked"
        elif args.criterion == "C-store":
            outcome, datastore_id, witness, unverified_checkpoint = _run_c_store(
                extract_dir, temp_dir, args.note_id, args.note_text, checks
            )
        else:
            db1 = temp_dir / "notes-primary.sqlite"
            log1 = temp_dir / "app-1.log"
            log_paths.append(log1)
            r_timeout = 0.001 if args.fault == "readiness-timeout" else 5.0
            h1, err1, p1 = _launch_server(
                extract_dir, mode, db1, temp_dir / "ready-1.json", log1,
                f"inst-1-{uuid.uuid4().hex[:8]}", artifact_sha256, procs, readiness_timeout=r_timeout,
            )
            if h1 is None:
                unverified_checkpoint = "readiness_probe"
                witness = {"reason": err1 or "readiness_failed", "phase": "initial_server"}
                outcome = "blocked"
            else:
                datastore_id = str(h1["datastore_id"])
                process_evidence["initial"] = {
                    "pid": h1["pid"],
                    "instance_id": h1["instance_id"],
                    "mode": h1["mode"],
                    "datastore_id": h1["datastore_id"],
                    "artifact_sha256": h1["artifact_sha256"],
                }
                saved_ok, save_witness = _run_save_flow(str(h1["url"]), args.note_id, args.note_text, checks)
                if not saved_ok:
                    outcome = "failed"
                    witness = save_witness
                elif args.criterion == "C-save":
                    outcome = "passed"
                else:
                    if args.criterion == "C-landed" and args.compare_datastore_id and args.compare_datastore_id == datastore_id:
                        outcome = "blocked"
                        unverified_checkpoint = "changed_or_reused_datastore"
                        witness = {"reason": "datastore_id_reused", "datastore_id": datastore_id}
                    else:
                        _stop_process(p1, terminated_pids)
                        db2 = (temp_dir / "notes-changed.sqlite") if args.fault == "changed-datastore" else db1
                        log2 = temp_dir / "app-2.log"
                        log_paths.append(log2)
                        h2, err2, _p2 = _launch_server(
                            extract_dir, mode, db2, temp_dir / "ready-2.json", log2,
                            f"inst-2-{uuid.uuid4().hex[:8]}", artifact_sha256, procs, readiness_timeout=5.0,
                        )
                        if h2 is None:
                            unverified_checkpoint = "readiness_probe"
                            witness = {"reason": err2 or "readiness_failed", "phase": "replacement_server"}
                            outcome = "blocked"
                        else:
                            process_evidence["replacement"] = {
                                "pid": h2["pid"],
                                "instance_id": h2["instance_id"],
                                "mode": h2["mode"],
                                "datastore_id": h2["datastore_id"],
                                "artifact_sha256": h2["artifact_sha256"],
                            }
                            if args.fault == "missing-replacement":
                                outcome = "blocked"
                                unverified_checkpoint = "replacement_proof"
                                witness = {"reason": "fault_injected_missing_replacement"}
                            elif (
                                h2["pid"] == h1["pid"]
                                or h2["instance_id"] == h1["instance_id"]
                                or h2["artifact_sha256"] != h1["artifact_sha256"]
                            ):
                                outcome = "blocked"
                                unverified_checkpoint = "replacement_proof"
                                witness = {"reason": "replacement_identity_invalid"}
                            elif h2["datastore_id"] != h1["datastore_id"]:
                                outcome = "blocked"
                                unverified_checkpoint = "datastore_continuity"
                                witness = {
                                    "reason": "datastore_id_changed",
                                    "before": h1["datastore_id"],
                                    "after": h2["datastore_id"],
                                }
                            elif args.criterion == "C-landed" and args.compare_datastore_id and args.compare_datastore_id == str(h2["datastore_id"]):
                                outcome = "blocked"
                                unverified_checkpoint = "changed_or_reused_datastore"
                                witness = {"reason": "datastore_id_reused", "datastore_id": str(h2["datastore_id"])}
                            else:
                                _record_check(
                                    checks,
                                    "replacement_identity_and_datastore",
                                    True,
                                    "distinct pid/instance, identical artifact/datastore",
                                    process_evidence,
                                )
                                fresh = _fresh_opener()
                                enc = urllib.parse.quote(args.note_id, safe="")
                                s_html, b_html = _http_request(fresh, f"{h2['url']}/notes/{enc}")
                                s_api, b_api = _http_request(fresh, f"{h2['url']}/api/notes/{enc}")
                                html_ok = s_html == 200 and html.escape(args.note_text) in b_html
                                api_ok = False
                                api_text: str | None = None
                                if s_api == 200:
                                    try:
                                        parsed = json.loads(b_api)
                                        api_text = parsed.get("text")
                                        api_ok = api_text == args.note_text and parsed.get("note_id") == args.note_id
                                    except json.JSONDecodeError:
                                        api_ok = False
                                _record_check(
                                    checks,
                                    "post_restart_html_lookup",
                                    html_ok,
                                    f"status={s_html}",
                                    {"status": s_html, "bytes": len(b_html)},
                                )
                                _record_check(
                                    checks,
                                    "post_restart_api_lookup",
                                    api_ok,
                                    f"status={s_api}",
                                    {"status": s_api, "bytes": len(b_api)},
                                )
                                if html_ok and api_ok:
                                    outcome = "passed"
                                else:
                                    outcome = "failed"
                                    witness = {
                                        "reason": "healthy_lookup_missing_after_restart"
                                        if (s_html == 404 or s_api == 404)
                                        else "post_restart_lookup_mismatch",
                                        "html_status": s_html,
                                        "api_status": s_api,
                                        "expected_text": args.note_text,
                                        "observed_api_text": api_text,
                                    }
    except Exception as exc:  # noqa: BLE001
        outcome = "blocked"
        unverified_checkpoint = unverified_checkpoint or "oracle_execution"
        witness = {"reason": type(exc).__name__, "detail": _sanitize_text(str(exc), replacements)}
    finally:
        startup_logs = _read_sanitized_logs(log_paths, replacements)
        for proc in procs:
            _stop_process(proc, terminated_pids)
        if args.fault == "uncertain-cleanup":
            marker = work_dir / "uncertain-cleanup.marker"
            marker.write_text("cleanup intentionally left uncertain\n", encoding="utf-8")
            remaining.append(marker.name)
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)
            if temp_dir.exists():
                remaining.append(temp_dir.name)
            else:
                removed_paths.append(temp_dir.name)

    cleanup_status = "uncertain" if remaining else "clean"
    exit_code = EXIT_CODES[outcome]
    mandatory_bytes = json.dumps(checks, sort_keys=True, separators=(",", ":")).encode("utf-8")
    reason = (witness.get("reason") if isinstance(witness, dict) and witness.get("reason") else None) or unverified_checkpoint or outcome
    result: dict[str, object] = {
        "schema": "notes_rehearsal_qa_result_v1",
        "criterion": args.criterion,
        "outcome": outcome,
        "reason": str(reason),
        "exit_code": exit_code,
        "oracle_sha256": ORACLE_SHA256,
        "commit": args.commit,
        "tree_sha": tree_sha,
        "mode": mode,
        "artifact_sha256": artifact_sha256,
        "datastore_id": datastore_id,
        "fault": args.fault,
        "unverified_checkpoint": unverified_checkpoint,
        "witness": witness,
        "process_evidence": process_evidence,
        "evidence": {
            "mandatory": {
                "checks_digest_sha256": _sha256_bytes(mandatory_bytes),
                "payload_bytes": len(mandatory_bytes),
                "items": checks,
            },
            "optional_captures": {"startup_logs": startup_logs},
        },
        "cleanup": {
            "status": cleanup_status,
            "terminated_pids": terminated_pids,
            "removed_paths": removed_paths,
            "remaining": remaining,
        },
    }
    if args.output:
        _write_json_atomic(Path(args.output), result)
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
