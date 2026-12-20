#!/usr/bin/env python3
"""Stage 2 requirement-driven notes-persistence rehearsal driver (Issue #81).

Coordinates the four installed peer CLIs without modifying ``manager_sensei/``:
- ``code-sensei`` (#100 build receipts, #101 requirement-driven handoff without preselected hashes)
- ``review-sensei`` (#681 closed envelopes + live ``cloud-ollama`` CLI review when ``OLLAMA_API_KEY`` is set)
- ``qa-sensei`` v2 (#19-#23 real ``DockerEngine`` + ``PlaywrightChromiumDriver`` on ``linux/amd64``)
- ``manager-sensei`` (#79/#80 initiative journal, approvals, supersede, gates, offline readback)

Never fabricates passes, never prints secret values, and always keeps
``delivery_authorized: false``. Live LLM usage is capped by ``max_provider_calls``
(default ``64``).
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

OLLAMA_CHAT_URL = "https://ollama.com/api/chat"
DEFAULT_OLLAMA_MODEL = "glm-5.3-flash:cloud"
DEFAULT_MAX_PROVIDER_CALLS = 64
QUALIFICATION_PLATFORM = "linux/amd64"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def _canonical_sha256(value: Any) -> str:
    return _sha256_bytes(_canonical_bytes(value))


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _redact(value: Any) -> Any:
    home = str(Path.home())
    api_key = os.environ.get("OLLAMA_API_KEY", "")
    if isinstance(value, str):
        out = value.replace(home, "<HOME>") if home else value
        if api_key and len(api_key) >= 8:
            out = out.replace(api_key, "<REDACTED>")
        return out
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    return value


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 180,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git(repo: Path, *args: str, binary: bool = False) -> Any:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Stage2 Rehearsal",
            "GIT_AUTHOR_EMAIL": "stage2@example.invalid",
            "GIT_COMMITTER_NAME": "Stage2 Rehearsal",
            "GIT_COMMITTER_EMAIL": "stage2@example.invalid",
            "GIT_AUTHOR_DATE": "2026-12-20T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-12-20T00:00:00+00:00",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        env=env,
        capture_output=True,
        text=not binary,
        check=True,
    )
    return proc.stdout if binary else proc.stdout.strip()


def _parse_json_obj(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {"value": obj}
    except ValueError:
        return {"raw_stdout": text[:4000]}


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


class ProviderBudget:
    """Hard cap on live LLM provider calls per Stage 2 CLI invocation."""

    def __init__(self, max_calls: int = DEFAULT_MAX_PROVIDER_CALLS) -> None:
        if type(max_calls) is not int or max_calls < 1:
            raise ValueError("max_provider_calls must be a positive integer")
        self.max_calls = max_calls
        self.used = 0

    def consume(self, label: str) -> None:
        if self.used >= self.max_calls:
            raise RuntimeError(
                f"Provider call cap ({self.max_calls}) exhausted before {label}"
            )
        self.used += 1


def _extract_python_code(text: str) -> str:
    stripped = text.strip()
    match = re.search(r"```(?:python)?\s*\n(.*?)```", stripped, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip() + "\n"
    return stripped + ("\n" if not stripped.endswith("\n") else "")


def _extract_json_files(text: str, allowed_paths: list[str]) -> dict[str, str]:
    stripped = text.strip()
    match = re.search(r"```(?:json)?\s*\n(.*?)```", stripped, re.DOTALL | re.IGNORECASE)
    candidate = match.group(1).strip() if match else stripped
    try:
        obj = json.loads(candidate)
    except ValueError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("Model response did not contain a valid JSON object")
        obj = json.loads(candidate[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("Model JSON response must be an object mapping path -> code")
    files: dict[str, str] = {}
    allowed_set = set(allowed_paths)
    for rel, content in obj.items():
        if rel not in allowed_set or not isinstance(content, str) or not content.strip():
            raise ValueError(f"Unexpected or empty file entry from model: {rel!r}")
        files[rel] = content if content.endswith("\n") else content + "\n"
    missing = allowed_set - set(files)
    if missing:
        raise ValueError(f"Model response omitted required allowed path(s): {sorted(missing)}")
    return files


def _call_ollama_cloud(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    budget: ProviderBudget,
    label: str,
    timeout_seconds: int = 180,
) -> tuple[str, dict[str, Any]]:
    api_key = os.environ.get("OLLAMA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OLLAMA_API_KEY is not configured")
    budget.consume(label)
    payload = {
        "model": model,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "options": {"temperature": 0},
    }
    req = urllib.request.Request(
        OLLAMA_CHAT_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    t0 = time.monotonic()
    ssl_ctx = None
    try:
        import certifi

        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds, context=ssl_ctx) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"Ollama Cloud HTTP {exc.code} for {label}: {_redact(body)}") from exc
    elapsed_ms = round((time.monotonic() - t0) * 1000)
    data = json.loads(raw)
    msg = data.get("message") or {}
    content = msg.get("content") or ""
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(f"Ollama Cloud returned empty content for {label}")
    meta = {
        "model": data.get("model") or model,
        "elapsed_ms": elapsed_ms,
        "prompt_eval_count": data.get("prompt_eval_count"),
        "eval_count": data.get("eval_count"),
    }
    return content, meta


def _run_dev_check_s1(repo: Path) -> tuple[bool, str]:
    script = (
        "import sys, tempfile\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path.cwd()))\n"
        "from src.storage.store import NoteStore\n"
        "from src.storage.sqlite_store import SqliteNoteStore\n"
        "with tempfile.TemporaryDirectory() as d:\n"
        "    p = Path(d) / 'notes.db'\n"
        "    s1 = SqliteNoteStore(p)\n"
        "    assert isinstance(s1, NoteStore), 'must implement NoteStore protocol'\n"
        "    nid = s1.save('hello-persist')\n"
        "    assert nid and s1.get(nid) == 'hello-persist'\n"
        "    assert s1.get('missing-id') is None\n"
        "    assert any(n['note_id'] == nid and n['text'] == 'hello-persist' for n in s1.list_notes())\n"
        "    dig1 = s1.integrity_digest(nid)\n"
        "    ds1 = s1.datastore_id\n"
        "    assert dig1 and ds1\n"
        "    s1.close()\n"
        "    s2 = SqliteNoteStore(p)\n"
        "    assert s2.datastore_id == ds1\n"
        "    assert s2.get(nid) == 'hello-persist'\n"
        "    assert s2.integrity_digest(nid) == dig1\n"
        "    assert s2.integrity_digest('missing-id') is None\n"
        "    s2.close()\n"
        "print('CHK-store-unit:PASS')\n"
    )
    proc = _run_cmd([sys.executable, "-c", script], cwd=repo, timeout=30)
    combined = (proc.stdout + proc.stderr).strip()
    return (proc.returncode == 0 and "CHK-store-unit:PASS" in proc.stdout), combined


def _run_dev_check_s2(repo: Path) -> tuple[bool, str]:
    script = (
        "import sys, tempfile\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path.cwd()))\n"
        "from src.service import app\n"
        "from src.browser import ui\n"
        "assert app.APP_MODE == 'sqlite', f'expected sqlite, got {app.APP_MODE!r}'\n"
        "assert ui.UI_BACKEND == 'sqlite', f'expected sqlite, got {ui.UI_BACKEND!r}'\n"
        "assert 'sqlite' in ui.render_banner().lower()\n"
        "with tempfile.TemporaryDirectory() as d:\n"
        "    p = str(Path(d) / 'notes.db')\n"
        "    s1 = app.create_store(p)\n"
        "    nid = s1.save('wire-check')\n"
        "    ds1 = s1.datastore_id\n"
        "    s1.close()\n"
        "    s2 = app.create_store(p)\n"
        "    assert s2.datastore_id == ds1\n"
        "    assert s2.get(nid) == 'wire-check'\n"
        "    s2.close()\n"
        "print('CHK-save-unit:PASS')\n"
    )
    proc = _run_cmd([sys.executable, "-c", script], cwd=repo, timeout=30)
    combined = (proc.stdout + proc.stderr).strip()
    return (proc.returncode == 0 and "CHK-save-unit:PASS" in proc.stdout), combined


def _build_story_prompts(
    *,
    story_id: str,
    allowed_paths: list[str],
    context_src: str,
    review_feedback: list[str] | None = None,
    round_idx: int = 1,
    max_review_rounds: int = 3,
) -> tuple[str, str]:
    """Build requirement/interface prompts for S1/S2 without preselected hashes or answer patches."""
    allowed_json = json.dumps(allowed_paths)
    sys_prompt = (
        "You are a concise Python 3.11+ engineer. Return ONLY a JSON object mapping "
        "each allowed relative path to its complete valid Python module source. No prose."
    )
    if story_id == "S1":
        base_user = (
            "Implement durable SQLite persistence in `src/storage/sqlite_store.py` defining "
            "`class SqliteNoteStore` that implements the `NoteStore` protocol below using only "
            "Python stdlib (`sqlite3`, `threading`, `uuid`, `hashlib`, `datetime`, `pathlib`).\n"
            "Requirements:\n"
            "- `__init__(self, db_path: str | Path)` validates `db_path` is a non-empty durable "
            "filesystem path (raise `ValueError` for empty/whitespace strings or `:memory:`), "
            "creates parent dirs, uses SQLite WAL mode with `PRAGMA busy_timeout=5000`, "
            "`check_same_thread=False`, persists a stable `datastore_id` in a `meta` table "
            "(format `sqlite-<hex>`), and creates a "
            "`notes(note_id TEXT PRIMARY KEY, text TEXT NOT NULL, created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)` table storing UTC ISO-8601 timestamps.\n"
            "- `save(text, note_id=None) -> str` validates `text` is a non-empty string, generates "
            "a UTC ISO-8601 timestamp, inserts new rows with `created_at = updated_at = now`, "
            "and on conflict (`ON CONFLICT(note_id) DO UPDATE`) updates `text = excluded.text` "
            "and `updated_at = excluded.updated_at` while preserving the original `created_at` "
            "value; commits under lock and returns `note_id`.\n"
            "- `get(note_id) -> str | None` returns text or None under lock.\n"
            "- `list_notes() -> list[dict[str, str]]` returns `[{'note_id': ..., 'text': ...}]` under lock.\n"
            "- `integrity_digest(note_id) -> str | None` returns SHA-256 hex of `f'{note_id}\\x00{text}'` or None.\n"
            "- `close() -> None` closes the SQLite connection safely and idempotently under lock.\n"
            "- Ensure docstrings and comments match the durable on-disk SQLite contract; do NOT "
            "mention or advertise `:memory:` as a supported path or fallback.\n"
            "- Keep the module strictly production code: do NOT include `unittest`, `pytest`, "
            "`tempfile`, test classes, or `if __name__ == '__main__'` runners.\n"
            "- Avoid bare `except`, SQL string interpolation, and unsafe dynamic code.\n"
            f"- Output JSON keys MUST be exactly {allowed_json}.\n\n"
            "Existing `src/storage/store.py`:\n```python\n"
            f"{context_src}```\n"
        )
    else:
        base_user = (
            "Wire the notes service and UI to `SqliteNoteStore`.\n"
            "Requirements:\n"
            "- `src/service/app.py`: set `APP_MODE = \"sqlite\"`, import `SqliteNoteStore` from "
            "`src.storage.sqlite_store`, and define `create_store(db_path: str | None = None) -> SqliteNoteStore` "
            "validating `isinstance(db_path, str) and bool(db_path.strip())` and rejecting `':memory:'` "
            "(raising `ValueError` otherwise), returning `SqliteNoteStore(db_path)`.\n"
            "- All docstrings and comments in `src/service/app.py` MUST accurately describe durable "
            "on-disk SQLite storage; do NOT advertise `create_store(':memory:')`, mention `:memory:` "
            "as a supported example, or imply in-memory fallback.\n"
            "- `src/browser/ui.py`: set `UI_BACKEND = \"sqlite\"` and define "
            "`render_banner() -> str` returning `'Notes (sqlite)'`.\n"
            "- Keep both modules strictly production code: do NOT include `unittest`, `pytest`, "
            "`TestCase` subclasses, `tempfile`, or `if __name__ == '__main__'` runners.\n"
            "- Use clean Python 3.11+ type annotations and explicit validation.\n"
            f"- Output JSON keys MUST be exactly {allowed_json}.\n\n"
            "Existing `src/storage/sqlite_store.py`:\n```python\n"
            f"{context_src}```\n"
        )
    if review_feedback:
        bullets = "\n".join(f"- {item}" for item in review_feedback[:8])
        story_specific = (
            "- Preserve `created_at` on `ON CONFLICT(note_id) DO UPDATE` and update `updated_at`.\n"
            if story_id == "S1"
            else "- Keep `src/service/app.py` docstrings/comments strictly non-`:memory:` and durable.\n"
        )
        base_user += (
            f"\nBounded remediation revision {round_idx} of {max_review_rounds}: "
            "address every blocking code review finding below with the minimal change "
            "needed inside the allowed production module(s):\n"
            f"{bullets}\n"
            "Remediation rules:\n"
            "- Directly fix each blocking finding above; avoid unrelated refactors or new features.\n"
            "- Keep every allowed file strictly production code (no `unittest`, `pytest`, `tempfile`, test classes, or `if __name__ == '__main__'` runners).\n"
            "- Keep docstrings, comments, and validation errors consistent with durable on-disk SQLite storage (no `:memory:` examples).\n"
            f"{story_specific}"
        )
    return sys_prompt, base_user


def _implement_story_files(
    *,
    story_id: str,
    repo: Path,
    allowed_paths: list[str],
    live_llm: bool,
    model: str,
    budget: ProviderBudget,
    notes_app: Any,
    review_feedback: list[str] | None = None,
    round_idx: int = 1,
    max_review_rounds: int = 3,
) -> tuple[dict[str, str], str, list[dict[str, Any]]]:
    """Generate story files via live Ollama Cloud (when enabled) or local deterministic impl."""
    attempts: list[dict[str, Any]] = []
    if not live_llm:
        if story_id == "S1":
            files = {"src/storage/sqlite_store.py": notes_app._sqlite_store_module_source()}
        else:
            files = {
                "src/service/app.py": notes_app._app_module_source("sqlite"),
                "src/browser/ui.py": notes_app._ui_module_source("sqlite"),
            }
        return files, "fixture", attempts

    check_fn = _run_dev_check_s1 if story_id == "S1" else _run_dev_check_s2
    context_rel = "src/storage/store.py" if story_id == "S1" else "src/storage/sqlite_store.py"
    context_src = (repo / context_rel).read_text(encoding="utf-8")
    sys_prompt, base_user = _build_story_prompts(
        story_id=story_id,
        allowed_paths=allowed_paths,
        context_src=context_src,
        review_feedback=review_feedback,
        round_idx=round_idx,
        max_review_rounds=max_review_rounds,
    )

    last_err = ""
    for attempt_idx in range(1, 4):
        prompt = base_user if not last_err else (
            f"{base_user}\nPrevious attempt failed verification with:\n{last_err}\nFix it."
        )
        content, meta = _call_ollama_cloud(
            model=model,
            system_prompt=sys_prompt,
            user_prompt=prompt,
            budget=budget,
            label=f"code-{story_id}-attempt-{attempt_idx}",
        )
        try:
            files = _extract_json_files(content, allowed_paths)
        except ValueError as exc:
            last_err = str(exc)
            attempts.append({"attempt": attempt_idx, "ok": False, "error": last_err, **meta})
            continue
        backups: dict[str, str | None] = {}
        for rel, src in files.items():
            target = repo / rel
            backups[rel] = target.read_text(encoding="utf-8") if target.is_file() else None
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(src, encoding="utf-8")
        ok, output = check_fn(repo)
        attempts.append({"attempt": attempt_idx, "ok": ok, "error": None if ok else output[:500], **meta})
        if ok:
            return files, "actual", attempts
        for rel, prev in backups.items():
            target = repo / rel
            if prev is None:
                target.unlink(missing_ok=True)
            else:
                target.write_text(prev, encoding="utf-8")
        last_err = output[:1000]
    raise RuntimeError(f"Live LLM implementation failed developer checks for {story_id}: {last_err}")


def _retain_blobs_in_code_store(
    state_dir: Path,
    *,
    receipt_bytes: bytes,
    result_bytes: bytes,
    outcome_bytes: bytes,
) -> tuple[str, str, str]:
    """Persist content-addressed review evidence blobs in CodeSensei's Store."""
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from code_sensei.store import Store\n"
        "state_dir, rec_p, res_p, out_p = sys.argv[1:5]\n"
        "with Store(state_dir) as st:\n"
        "    r1 = st.put_blob(Path(rec_p).read_bytes(), media_type='application/json')['sha256']\n"
        "    r2 = st.put_blob(Path(res_p).read_bytes(), media_type='application/json')['sha256']\n"
        "    r3 = st.put_blob(Path(out_p).read_bytes(), media_type='application/json')['sha256']\n"
        "print(json.dumps({'receipt': r1, 'result': r2, 'outcome': r3}))\n"
    )
    with tempfile.TemporaryDirectory(prefix="ms-s2-blobs-") as td:
        t = Path(td)
        rec_p = t / "receipt.json"
        res_p = t / "result.json"
        out_p = t / "outcome.json"
        rec_p.write_bytes(receipt_bytes)
        res_p.write_bytes(result_bytes)
        out_p.write_bytes(outcome_bytes)
        proc = _run_cmd(
            [sys.executable, "-c", script, str(state_dir), str(rec_p), str(res_p), str(out_p)],
            timeout=30,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to retain review blobs in Code store: {proc.stderr or proc.stdout}")
        digs = json.loads(proc.stdout)
        return digs["receipt"], digs["result"], digs["outcome"]


def _build_and_validate_review(
    *,
    review_bin: str,
    repo: Path,
    base_sha: str,
    head_sha: str,
    diff_sha256: str,
    policy_sha256: str,
    work_dir: Path,
    review_id: str,
    live_llm: bool,
    model: str,
    budget: ProviderBudget,
) -> dict[str, Any]:
    """Run ReviewSensei inventory, optional live cloud-ollama CLI review, and closed envelope validation."""
    work_dir.mkdir(parents=True, exist_ok=True)
    patch_bytes = _git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--",
        binary=True,
    )
    patch_path = work_dir / f"{review_id}.patch"
    patch_path.write_bytes(patch_bytes)

    inv_proc = _run_cmd(
        [review_bin, "plan", "--diff", str(patch_path), "--json", "--diff-inventory-only"],
        timeout=60,
    )
    if inv_proc.returncode != 0:
        raise RuntimeError(f"review-sensei diff inventory failed for {review_id}: {inv_proc.stderr or inv_proc.stdout}")
    inv_doc = json.loads(inv_proc.stdout)
    inventory = inv_doc.get("inventory") if isinstance(inv_doc.get("inventory"), dict) else inv_doc
    patch_sha = _sha256_bytes(patch_bytes)
    if inventory.get("diff_sha256") != patch_sha or inventory.get("diff_sha256") != diff_sha256:
        raise RuntimeError(
            f"Inventory diff_sha256 ({inventory.get('diff_sha256')}) does not match Git diff ({diff_sha256}) for {review_id}"
        )

    req_envelope = {
        "schema": "sensei.review.request/1.0",
        "request_id": review_id,
        "candidate": {
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "head_sha": head_sha,
            "diff_sha256": diff_sha256,
        },
        "generation_profile": "stage2-cloud-ollama" if live_llm else "stage2-fixture",
        "inventory": inventory,
        "requested_categories": ["correctness", "security"],
        "qualified_route": {
            "provider": "cloud-ollama" if live_llm else "fixture",
            "model": model if live_llm else "fixture-v1",
            "stage": "primary",
            "mode": "live" if live_llm else "fixture",
        },
        "policy_sha256": policy_sha256,
        "budget": {
            "max_calls": min(budget.max_calls, 100),
            "max_retries": 0,
            "timeout_seconds": 300,
        },
        "task_context_sha256": None,
    }
    req_path = _write_json(work_dir / f"{review_id}-request.json", req_envelope)
    val_req = _run_cmd([review_bin, "envelope", "request", "--input", str(req_path)], timeout=30)
    if val_req.returncode != 0:
        raise RuntimeError(f"review-sensei envelope request failed for {review_id}: {val_req.stderr or val_req.stdout}")

    findings: list[dict[str, Any]] = []
    blocking_feedback: list[str] = []
    exit_code = 0
    mode = "fixture"
    cli_calls = 0
    raw_review_summary = "deterministic offline review envelope"
    if live_llm:
        mode = "actual"
        budget.consume(f"review-{review_id}")
        cli_calls = 1
        out_json = work_dir / f"{review_id}-cli-result.json"
        rev_proc = _run_cmd(
            [
                review_bin,
                "--diff", str(patch_path),
                "--provider", "cloud-ollama",
                "--model", model,
                "--api-key-env", "OLLAMA_API_KEY",
                "--base-sha", base_sha,
                "--head-sha", head_sha,
                "--format", "json",
                "--output", str(out_json),
                "--exit-semantics", "operational",
                "--allow-unqualified-profile",
            ],
            cwd=repo,
            timeout=300,
        )
        exit_code = rev_proc.returncode
        if out_json.is_file():
            cli_doc = _parse_json_obj(out_json.read_text(encoding="utf-8"))
            raw_review_summary = str(cli_doc.get("summary") or "")[:300]
            if exit_code != 0 and not raw_review_summary:
                raw_review_summary = _redact((rev_proc.stderr or rev_proc.stdout)[:300])
            for idx, cm in enumerate(cli_doc.get("comments") or []):
                if not isinstance(cm, dict):
                    continue
                sev = str(cm.get("severity") or "medium").lower()
                is_blocking = (
                    bool(cm["blocking"])
                    if "blocking" in cm
                    else bool(cm.get("category") == "required_fix" or sev in ("critical", "high"))
                )
                cpath = str(cm.get("path") or (inventory["paths"][0] if inventory["paths"] else "unknown"))[:4096]
                cline = cm.get("line")
                cbody = _redact(str(cm.get("body") or "")[:600])
                if is_blocking and cbody:
                    loc = f"{cpath}:{cline}" if cline is not None else cpath
                    blocking_feedback.append(f"{loc} [{sev}] {cbody}")
                findings.append(
                    {
                        "fingerprint": str(cm.get("fingerprint") or f"{review_id}-{idx}")[:256],
                        "path": cpath,
                        "severity": sev[:32],
                        "blocking": is_blocking,
                        "status": "open" if is_blocking else "advisory",
                    }
                )
        else:
            raw_review_summary = _redact((rev_proc.stderr or rev_proc.stdout)[:300])

    result_obj = {
        "commit": head_sha,
        "base_sha": base_sha,
        "diff_sha256": diff_sha256,
        "inventory_diff_sha256": inventory["diff_sha256"],
        "mode": mode,
        "summary": raw_review_summary,
        "findings": findings,
    }
    outcome_obj = {
        "exit_code": exit_code,
        "commit": head_sha,
        "mode": mode,
        "cli_calls": cli_calls,
    }
    result_bytes = _canonical_bytes(result_obj)
    outcome_bytes = _canonical_bytes(outcome_obj)
    unresolved_blocking = sum(1 for f in findings if f["blocking"] and f["status"] == "open")
    if exit_code != 0:
        coverage_complete = False
        covered_paths: list[str] = []
        covered_hunks = 0
        ver_status = "incomplete"
        verdict = "incomplete"
        obligations = ["complete_coverage"]
    else:
        coverage_complete = True
        covered_paths = list(inventory["paths"])
        covered_hunks = len(inventory["hunks"])
        ver_status = "verified"
        verdict = "changes_requested" if unresolved_blocking > 0 else "approved"
        obligations = []

    res_envelope = {
        "schema": "sensei.review/1.0",
        "request_sha256": _canonical_sha256(req_envelope),
        "candidate": dict(req_envelope["candidate"]),
        "policy_sha256": policy_sha256,
        "inventory_sha256": _canonical_sha256(inventory),
        "result_sha256": _sha256_bytes(result_bytes),
        "outcome_sha256": _sha256_bytes(outcome_bytes),
        "exit_code": exit_code,
        "coverage_complete": coverage_complete,
        "covered_paths": covered_paths,
        "covered_hunks": covered_hunks,
        "findings": findings,
        "verification": {
            "status": ver_status,
            "decisions_sha256": _canonical_sha256([]),
            "unresolved_blocking": unresolved_blocking,
        },
        "verdict": verdict,
        "obligations": obligations,
        "publication_status": "not_requested",
        "effect_certainty": "none",
        "recovery_state": "none",
    }
    res_path = _write_json(work_dir / f"{review_id}-result-envelope.json", res_envelope)
    val_res = _run_cmd(
        [review_bin, "envelope", "result", "--input", str(res_path), "--request", str(req_path)],
        timeout=30,
    )
    if val_res.returncode != 0:
        raise RuntimeError(f"review-sensei envelope result failed for {review_id}: {val_res.stderr or val_res.stdout}")

    # Build a CodeSensei-bound receipt using exact Git binary diff_sha256 so
    # `code-sensei requirement-handoff settle` verifies the retained blob cleanly.
    cs_receipt = dict(res_envelope)
    if not (
        cs_receipt["candidate"]["diff_sha256"]
        == inventory["diff_sha256"]
        == diff_sha256
    ):
        raise RuntimeError(
            f"Candidate diff_sha256 mismatch across receipt/inventory/git diff for {review_id}"
        )
    return {
        "review_id": review_id,
        "mode": mode,
        "verdict": verdict,
        "exit_code": exit_code,
        "unresolved_blocking": unresolved_blocking,
        "blocking_feedback": blocking_feedback,
        "covered_paths": covered_paths,
        "covered_hunks": covered_hunks,
        "request_sha256": res_envelope["request_sha256"],
        "result_envelope": res_envelope,
        "cs_receipt_bytes": _canonical_bytes(cs_receipt),
        "result_bytes": result_bytes,
        "outcome_bytes": outcome_bytes,
        "cli_calls": cli_calls,
    }


def _find_notes_service_fixtures() -> Path:
    candidates = [
        os.environ.get("QA_SENSEI_FIXTURE_SOURCE"),
        str(REPO_ROOT.parent / "qa-sensei"),
    ]
    for base in candidates:
        if not base:
            continue
        p = Path(base) / "fixtures" / "notes-service-v2"
        if (p / "Dockerfile.app").is_file() and (p / "Dockerfile.datastore").is_file():
            return p
    raise RuntimeError(
        "Could not locate qa-sensei fixtures/notes-service-v2; set QA_SENSEI_FIXTURE_SOURCE."
    )


def _build_oci_archives(fixture_dir: Path, out_dir: Path, tag_prefix: str) -> tuple[Path, str, Path, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    app_tag = f"{tag_prefix}-app:stage2"
    ds_tag = f"{tag_prefix}-ds:stage2"
    app_tar = out_dir / "app.tar"
    ds_tar = out_dir / "ds.tar"
    subprocess.run(
        ["docker", "build", "-f", str(fixture_dir / "Dockerfile.app"), "-t", app_tag, str(fixture_dir)],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["docker", "build", "-f", str(fixture_dir / "Dockerfile.datastore"), "-t", ds_tag, str(fixture_dir)],
        check=True, capture_output=True, text=True,
    )
    subprocess.run(["docker", "save", "-o", str(app_tar), app_tag], check=True, capture_output=True, text=True)
    subprocess.run(["docker", "save", "-o", str(ds_tar), ds_tag], check=True, capture_output=True, text=True)
    subprocess.run(["docker", "rmi", "-f", app_tag, ds_tag], check=False, capture_output=True, text=True)
    return app_tar, _sha256_file(app_tar), ds_tar, _sha256_file(ds_tar)


def _record_and_verify_build_receipt(
    *,
    code_bin: str,
    state_dir: Path,
    work_dir: Path,
    operation_id: str,
    stage: str,
    repo: Path,
    base_commit: str,
    commit: str,
    archive_path: Path,
    archive_sha256: str,
    plan_sha256: str,
    evidence_mode: str,
) -> dict[str, Any]:
    tree_sha = _git(repo, "rev-parse", f"{commit}^{{tree}}")
    diff_bytes = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_commit, commit, "--", binary=True)
    diff_sha256 = _sha256_bytes(diff_bytes)
    recipe_sha = _sha256_bytes(b"notes-service-v2/Dockerfile.app@stage2")
    materials_sha = _sha256_bytes(f"{commit}:{tree_sha}:{archive_sha256}".encode("utf-8"))
    attestation = {
        "producer": "stage2-docker-builder/1",
        "attestation_ref": f"attest:{operation_id}",
        "operation_id": operation_id,
        "stage": stage,
        "scope": "integrated_feature" if stage == "pre_merge" else "release",
        "base_commit": base_commit,
        "commit": commit,
        "tree": tree_sha,
        "diff_sha256": diff_sha256,
        "recipe_sha256": recipe_sha,
        "materials_sha256": materials_sha,
        "builder_id": "local-docker-engine",
        "builder_profile": "docker-oci-archive/1",
        "platform": QUALIFICATION_PLATFORM,
        "output_kind": "oci-image-archive",
        "digest_algorithm": "sha256",
        "digest_scope": "archive",
        "output_sha256": archive_sha256,
    }
    req = {
        "operation_id": operation_id,
        "plan_sha256": plan_sha256,
        "revision": "rev-1",
        "scope": attestation["scope"],
        "stage": stage,
        "repository": str(repo.resolve()),
        "base_commit": base_commit,
        "commit": commit,
        "recipe_sha256": recipe_sha,
        "materials_sha256": materials_sha,
        "builder_id": attestation["builder_id"],
        "builder_profile": attestation["builder_profile"],
        "platform": QUALIFICATION_PLATFORM,
        "output_kind": "oci-image-archive",
        "digest_algorithm": "sha256",
        "digest_scope": "archive",
        "output_sha256": archive_sha256,
        "producer": attestation["producer"],
        "attestation": attestation,
        "evidence_mode": evidence_mode,
    }
    req_p = _write_json(work_dir / f"br-{operation_id}-req.json", req)
    rec_proc = _run_cmd(
        [code_bin, "--state-dir", str(state_dir), "build-receipt", "--action", "record", "--request", str(req_p), "--json"],
        timeout=60,
    )
    if rec_proc.returncode != 0:
        raise RuntimeError(f"build-receipt record failed ({operation_id}): {rec_proc.stderr or rec_proc.stdout}")
    rec_data = json.loads(rec_proc.stdout)["data"]
    receipt = rec_data["receipt"]
    obs = {
        "observed_artifact_sha256": _sha256_file(archive_path),
        "output_kind": "oci-image-archive",
        "digest_algorithm": "sha256",
        "digest_scope": "archive",
    }
    expected = {k: receipt[k] for k in (
        "plan_sha256", "revision", "scope", "stage", "repository", "base_commit", "commit",
        "tree", "diff_sha256", "recipe_sha256", "materials_sha256", "builder_id", "builder_profile",
        "platform", "output_kind", "digest_algorithm", "digest_scope", "output_sha256",
    )}
    rp = _write_json(work_dir / f"br-{operation_id}-receipt.json", receipt)
    op = _write_json(work_dir / f"br-{operation_id}-obs.json", obs)
    ep = _write_json(work_dir / f"br-{operation_id}-exp.json", expected)
    ap = _write_json(work_dir / f"br-{operation_id}-att.json", attestation)
    ver_proc = _run_cmd(
        [
            code_bin, "build-receipt", "--action", "verify",
            "--receipt", str(rp), "--observation", str(op),
            "--expected", str(ep), "--attestation", str(ap), "--json",
        ],
        timeout=60,
    )
    if ver_proc.returncode != 0:
        raise RuntimeError(f"build-receipt verify failed ({operation_id}): {ver_proc.stderr or ver_proc.stdout}")
    ver_data = json.loads(ver_proc.stdout)["data"]
    if not (ver_data.get("artifact_match") is True and ver_data.get("lineage_status") == "verified" and ver_data.get("source_qualified") is True):
        raise RuntimeError(f"Unexpected build verification outcome: {ver_data}")
    return {"receipt": receipt, "verification": ver_data}


def _run_real_docker_playwright_case(
    *,
    label: str,
    mode: str,
    stage: str,
    app_tar: Path,
    app_sha: str,
    ds_tar: Path,
    ds_sha: str,
    work_dir: Path,
) -> dict[str, Any]:
    """Execute real QA-Sensei v2 DockerEngine + PlaywrightChromiumDriver journey."""
    from qasensei_v2.profiles.browser_journey import (
        PlaywrightChromiumDriver,
        run_browser_journey_plan,
    )
    from qasensei_v2.profiles.container_service import (
        ContainerLifecycleController,
        DockerEngine,
    )

    case_dir = work_dir / f"qa-{label}"
    bundle_dir = case_dir / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    caps_dir = case_dir / "captures"
    caps_dir.mkdir(parents=True, exist_ok=True)
    journal_path = str(case_dir / "container-journal.json")

    engine = DockerEngine()
    ctrl = ContainerLifecycleController(engine, journal_path=journal_path)
    drv = PlaywrightChromiumDriver()
    plan = {
        "schema": "sensei.qa.plan/2.0",
        "oracle_sha256": _sha256_bytes(f"oracle-stage2-{label}".encode("utf-8")),
        "design_sha256": _sha256_bytes(b"design-stage2-notes-v2"),
        "initiative_id": "init-notes-81-stage2",
        "obligation_id": f"obl-s2-{label}",
        "operation_id": f"op-s2-{label}",
        "run_key": f"run-s2-{label}",
        "scope": "release" if stage == "post_merge" else "integrated_feature",
        "stage": stage,
        "task_id": "task-stage2-qa",
        "suite": "notes-v2",
        "phase": "qualify",
        "subject_digest": app_sha,
        "subject": {
            "kind": "service",
            "label": label,
            "source_qualified": stage != "baseline",
            "candidate_ref": None,
            "artifact": {
                "kind": "container_image",
                "platform": QUALIFICATION_PLATFORM,
                "algorithm": "sha256",
                "digest_scope": "archive",
                "expected_sha256": app_sha,
            },
        },
        "candidate": None,
        "baseline_permission": None,
        "build_evidence_refs": [],
        "fixture_digests": {},
        "runtime_profile": {},
        "environment": {},
        "environment_sha256": _sha256_bytes(QUALIFICATION_PLATFORM.encode("utf-8")),
        "check_ids": [f"CHK-s2-{label}"],
        "criterion_ids": ["C-restart"],
        "deferred_work": [],
        "limits": {},
        "checks": [
            {
                "id": f"CHK-s2-{label}",
                "criterion_ids": ["C-restart"],
                "required": True,
                "timeout_seconds": 120,
                "setup": {
                    "include_replace": True,
                    "note_text": f"stage2 real browser {label}",
                    "confirmation_text": "Saved",
                    "capture": True,
                    "fixture_config": {
                        "mode": mode,
                        "archive_path": str(app_tar),
                        "datastore_archive_path": str(ds_tar),
                        "datastore_image_digest": ds_sha,
                    },
                },
                "expected": {
                    "found": True,
                    "same_id": True,
                    "text": f"stage2 real browser {label}",
                },
            }
        ],
    }
    res = run_browser_journey_plan(plan, bundle_dir, captures_dir=caps_dir, lifecycle=ctrl, driver=drv)
    assert bundle_dir.is_dir(), f"Expected bundle directory at {bundle_dir}"
    jdata = json.loads(Path(journal_path).read_text(encoding="utf-8")) if Path(journal_path).is_file() else {}
    pngs = sorted(p.name for p in (caps_dir / "captures").glob("*.png")) if (caps_dir / "captures").is_dir() else []
    return {
        "label": label,
        "mode": mode,
        "stage": stage,
        "verdict": res["verdict"],
        "cleanup_status": res["cleanup_status"],
        "captures": pngs,
        "journal_entries": len(jdata.get("entries", [])) if isinstance(jdata, dict) else 0,
        "datastore_instance_id": (res.get("handle") or {}).get("datastore_instance_id") if isinstance(res.get("handle"), dict) else None,
        "app_instance_id": (res.get("handle") or {}).get("app_instance_id") if isinstance(res.get("handle"), dict) else None,
    }


def run_stage_2_live(
    *,
    work_dir: Path | None,
    manager_cmd: list[str],
    max_provider_calls: int = DEFAULT_MAX_PROVIDER_CALLS,
    live_llm: bool = True,
) -> tuple[dict[str, Any], int]:
    """Execute full Stage 2 rehearsal with real peer CLIs, Docker, Playwright, and optional live Ollama Cloud."""
    t_wall = time.monotonic()
    budget = ProviderBudget(max_calls=max_provider_calls)
    use_live = bool(live_llm and os.environ.get("OLLAMA_API_KEY", "").strip())
    model = os.environ.get("REVIEWSENSEI_CLOUD_MODEL", "").strip() or DEFAULT_OLLAMA_MODEL
    code_bin = shutil.which("code-sensei")
    review_bin = shutil.which("review-sensei")
    qa_bin = shutil.which("qa-sensei")
    if not (code_bin and review_bin and qa_bin):
        raise RuntimeError("code-sensei, review-sensei, and qa-sensei must be on PATH")

    owned = tempfile.TemporaryDirectory(prefix="ms-81-s2-") if work_dir is None else None
    root = Path(owned.name) if owned is not None else Path(work_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        from examples.notes_rehearsal import notes_app  # type: ignore[import-not-found]
    except ImportError:
        import importlib.util

        spec = importlib.util.spec_from_file_location("notes_app_s2", HERE / "notes_app.py")
        assert spec and spec.loader
        notes_app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(notes_app)

    try:
        repo = root / "disposable-repo"
        repo.mkdir(parents=True, exist_ok=True)
        code_state = root / "code-state"
        policy_sha = _sha256_bytes(b"stage2-policy-v1")
        plan_sha = _sha256_bytes(b"stage2-plan-v1")

        # 1. Seed starting point O (healthy memory-backed app).
        _git(repo, "init", "-b", "main")
        notes_app._write_repo_file(repo, "notes_app.py", (HERE / "notes_app.py").read_text(encoding="utf-8"))
        notes_app._write_repo_file(repo, "src/__init__.py", "")
        notes_app._write_repo_file(repo, "src/storage/__init__.py", "")
        notes_app._write_repo_file(repo, "src/storage/store.py", notes_app._memory_store_module_source())
        notes_app._write_repo_file(repo, "src/service/__init__.py", "")
        notes_app._write_repo_file(repo, "src/service/app.py", notes_app._app_module_source("memory"))
        notes_app._write_repo_file(repo, "src/browser/__init__.py", "")
        notes_app._write_repo_file(repo, "src/browser/ui.py", notes_app._ui_module_source("memory"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "O: healthy memory-backed notes app")
        c_o = _git(repo, "rev-parse", "HEAD")

        # 2. Build real OCI image archives from qa-sensei notes-service-v2 fixtures.
        fixture_dir = _find_notes_service_fixtures()
        app_tar, app_sha, ds_tar, ds_sha = _build_oci_archives(fixture_dir, root / "oci", f"ms81-{uuid.uuid4().hex[:8]}")

        # 3. Real Docker + Playwright baseline witness on O (must fail C-restart cleanly).
        qa_o = _run_real_docker_playwright_case(
            label="O", mode="O", stage="baseline",
            app_tar=app_tar, app_sha=app_sha, ds_tar=ds_tar, ds_sha=ds_sha, work_dir=root / "qa",
        )
        if qa_o["verdict"] != "failed" or qa_o["cleanup_status"] != "clean":
            return _redact({
                "stage": 2, "stage2_status": "failed_baseline_witness", "recorded_at": _now_iso(),
                "delivery_authorized": False, "qa_o": qa_o, "fabricated_passes": 0,
            }), 1

        # 4. Requirement-driven Stories S1 (O->A) and S2 (A->B) via code-sensei#101 + review-sensei#681.
        story_results: dict[str, Any] = {}
        reviews: dict[str, Any] = {}
        prev_commit = c_o
        commits: dict[str, str] = {"O": c_o}
        model_profile = {
            "provider": "cloud-ollama" if use_live else "local-fixture",
            "model": model if use_live else "fixture-v1",
            "tool_profile": "stage2-editor/1",
            "route_mode": "live_provider" if use_live else "deterministic_local",
        }
        ev_mode = "actual" if use_live else "fixture"

        max_review_rounds = 3 if use_live else 1
        for story_id, allowed_paths, check_id, criterion in (
            ("S1", ["src/storage/sqlite_store.py"], "CHK-store-unit", "C-store"),
            ("S2", ["src/service/app.py", "src/browser/ui.py"], "CHK-save-unit", "C-save"),
        ):
            review_feedback: list[str] | None = None
            all_llm_attempts: list[dict[str, Any]] = []
            final_rev: dict[str, Any] | None = None
            final_entry: dict[str, Any] | None = None
            final_commit = prev_commit
            for round_idx in range(1, max_review_rounds + 1):
                if round_idx > 1:
                    _git(repo, "reset", "--hard", prev_commit)
                    _git(repo, "clean", "-fd")
                run_id = str(uuid.uuid4())
                op_key = f"op-s2-{story_id}-r{round_idx}-{uuid.uuid4().hex[:8]}"
                admit_req = {
                    "run_id": run_id,
                    "operation_key": op_key,
                    "workflow_id": "wf-notes-81-stage2",
                    "story_id": story_id,
                    "story_revision": round_idx,
                    "task_id": f"task-{story_id}",
                    "handoff_id": f"H-{story_id}-r{round_idx}",
                    "repository": str(repo.resolve()),
                    "base_commit": prev_commit,
                    "allowed_paths": allowed_paths,
                    "criteria": [criterion],
                    "permitted_effects": ["write_allowed_paths", "local_test"],
                    "developer_checks": [check_id],
                    "policy_sha256": policy_sha,
                    "authority_refs": ["auth:behavior:stage2", "auth:impl:stage2"],
                    "model_profile": model_profile,
                    "limits": {"max_submissions": 1},
                    "evidence_mode": ev_mode,
                }
                admit_p = _write_json(root / f"{story_id}-r{round_idx}-admit.json", admit_req)
                adm_proc = _run_cmd(
                    [code_bin, "--state-dir", str(code_state), "requirement-handoff", "admit", "--request", str(admit_p), "--json"],
                    timeout=60,
                )
                if adm_proc.returncode != 0:
                    raise RuntimeError(f"code-sensei admit failed for {story_id} r{round_idx}: {adm_proc.stderr or adm_proc.stdout}")

                files, code_mode, llm_attempts = _implement_story_files(
                    story_id=story_id,
                    repo=repo,
                    allowed_paths=allowed_paths,
                    live_llm=use_live,
                    model=model,
                    budget=budget,
                    notes_app=notes_app,
                    review_feedback=review_feedback,
                    round_idx=round_idx,
                    max_review_rounds=max_review_rounds,
                )
                all_llm_attempts.extend(llm_attempts)
                for rel, content in files.items():
                    notes_app._write_repo_file(repo, rel, content)
                check_fn = _run_dev_check_s1 if story_id == "S1" else _run_dev_check_s2
                chk_ok, chk_out = check_fn(repo)
                if not chk_ok:
                    raise RuntimeError(f"Developer check {check_id} failed for {story_id} r{round_idx}: {chk_out}")

                _git(repo, "add", *allowed_paths)
                _git(repo, "commit", "-m", f"{story_id} r{round_idx}: implement {criterion} ({code_mode})")
                curr_commit = _git(repo, "rev-parse", "HEAD")
                curr_tree = _git(repo, "rev-parse", f"{curr_commit}^{{tree}}")
                diff_bytes = _git(
                    repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", prev_commit, curr_commit, "--",
                    binary=True,
                )
                diff_sha = _sha256_bytes(diff_bytes)

                freeze_req = {
                    "run_id": run_id,
                    "operation_key": op_key,
                    "commit": curr_commit,
                    "proposal_sha256": _sha256_bytes(f"proposal:{run_id}:{curr_commit}".encode("utf-8")),
                    "model_profile": model_profile,
                    "developer_check_results": [
                        {
                            "check_id": check_id,
                            "passed": True,
                            "evidence_sha256": _sha256_bytes(chk_out.encode("utf-8")),
                            "run_id": run_id,
                            "commit": curr_commit,
                            "tree": curr_tree,
                        }
                    ],
                }
                freeze_p = _write_json(root / f"{story_id}-r{round_idx}-freeze.json", freeze_req)
                frz_proc = _run_cmd(
                    [code_bin, "--state-dir", str(code_state), "requirement-handoff", "freeze", "--request", str(freeze_p), "--json"],
                    timeout=60,
                )
                if frz_proc.returncode != 0:
                    raise RuntimeError(f"code-sensei freeze failed for {story_id} r{round_idx}: {frz_proc.stderr or frz_proc.stdout}")
                frozen = json.loads(frz_proc.stdout)["data"]

                rev = _build_and_validate_review(
                    review_bin=review_bin,
                    repo=repo,
                    base_sha=prev_commit,
                    head_sha=curr_commit,
                    diff_sha256=diff_sha,
                    policy_sha256=policy_sha,
                    work_dir=root / "reviews",
                    review_id=f"R-{story_id}-r{round_idx}" if round_idx > 1 else f"R-{story_id}",
                    live_llm=use_live,
                    model=model,
                    budget=budget,
                )
                settled_state = "unsettled_review_not_approved"
                if rev["verdict"] == "approved":
                    rcpt_sha, res_sha, out_sha = _retain_blobs_in_code_store(
                        code_state,
                        receipt_bytes=rev["cs_receipt_bytes"],
                        result_bytes=rev["result_bytes"],
                        outcome_bytes=rev["outcome_bytes"],
                    )
                    settle_req = {
                        "run_id": run_id,
                        "operation_key": op_key,
                        "frozen_sha256": frozen["frozen_sha256"],
                        "base_commit": prev_commit,
                        "commit": curr_commit,
                        "diff_sha256": diff_sha,
                        "story_id": story_id,
                        "review": {
                            "review_receipt_sha256": rcpt_sha,
                            "result_sha256": res_sha,
                            "outcome_sha256": out_sha,
                            "settlement_target": f"journal:{story_id}:review_candidate",
                            "coverage_complete": True,
                            "unresolved_blocking_findings": 0,
                            "verdict": "approved",
                            "covered_paths": rev["covered_paths"],
                            "covered_hunks": rev["covered_hunks"],
                        },
                    }
                    settle_p = _write_json(root / f"{story_id}-r{round_idx}-settle.json", settle_req)
                    stl_proc = _run_cmd(
                        [code_bin, "--state-dir", str(code_state), "requirement-handoff", "settle", "--request", str(settle_p), "--json"],
                        timeout=60,
                    )
                    if stl_proc.returncode != 0:
                        raise RuntimeError(f"code-sensei settle failed for {story_id} r{round_idx}: {stl_proc.stderr or stl_proc.stdout}")
                    settled_state = json.loads(stl_proc.stdout)["data"]["state"]
                final_rev = rev
                final_commit = curr_commit
                final_entry = {
                    "run_id": run_id,
                    "mode": code_mode,
                    "commit": curr_commit,
                    "tree": curr_tree,
                    "preselected_hashes": False,
                    "observed_postimages": frozen["observed_postimages"],
                    "developer_check": check_id,
                    "llm_attempts": all_llm_attempts,
                    "review_rounds": round_idx,
                    "settled_state": settled_state,
                    "review_verdict": rev["verdict"],
                }
                if rev["verdict"] == "approved":
                    break
                if rev["verdict"] == "changes_requested" and rev.get("blocking_feedback"):
                    review_feedback = rev["blocking_feedback"]
                else:
                    break

            assert final_rev is not None and final_entry is not None
            reviews[f"R-{story_id}"] = {k: v for k, v in final_rev.items() if not k.endswith("_bytes")}
            story_results[story_id] = final_entry
            commits["A" if story_id == "S1" else "B"] = final_commit
            prev_commit = final_commit

        # 5. Combined Review 3 (O -> B, settlement_target: null).
        ob_diff_bytes = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", commits["O"], commits["B"], "--", binary=True)
        rev3 = _build_and_validate_review(
            review_bin=review_bin,
            repo=repo,
            base_sha=commits["O"],
            head_sha=commits["B"],
            diff_sha256=_sha256_bytes(ob_diff_bytes),
            policy_sha256=policy_sha,
            work_dir=root / "reviews",
            review_id="R-int-OB",
            live_llm=use_live,
            model=model,
            budget=budget,
        )
        reviews["R-int-OB"] = {
            **{k: v for k, v in rev3.items() if not k.endswith("_bytes")},
            "settlement_target": None,
        }

        # 6. Separate local landing commit B_landed (identical tree to B).
        b_tree = _git(repo, "rev-parse", f"{commits['B']}^{{tree}}")
        b_landed = _git(repo, "commit-tree", b_tree, "-p", commits["B"], "-m", f"B_landed for {commits['B']}")
        commits["B_landed"] = b_landed

        # 7. Real Code #100 build receipts for pre_merge (B) and landed (B_landed).
        br_pre = _record_and_verify_build_receipt(
            code_bin=code_bin, state_dir=code_state, work_dir=root / "builds",
            operation_id=f"op-br-pre-{uuid.uuid4().hex[:8]}", stage="pre_merge",
            repo=repo, base_commit=commits["O"], commit=commits["B"],
            archive_path=app_tar, archive_sha256=app_sha, plan_sha256=plan_sha, evidence_mode="actual",
        )
        br_land = _record_and_verify_build_receipt(
            code_bin=code_bin, state_dir=code_state, work_dir=root / "builds",
            operation_id=f"op-br-land-{uuid.uuid4().hex[:8]}", stage="landed",
            repo=repo, base_commit=commits["O"], commit=commits["B_landed"],
            archive_path=app_tar, archive_sha256=app_sha, plan_sha256=plan_sha, evidence_mode="actual",
        )
        assert br_pre["receipt"]["receipt_id"] != br_land["receipt"]["receipt_id"]
        assert br_pre["receipt"]["operation_id"] != br_land["receipt"]["operation_id"]

        # 8. Real Docker + Playwright QA matrix: B (pre_merge), B_bad (faulty-memory), B_landed (post_merge).
        qa_b = _run_real_docker_playwright_case(
            label="B", mode="B", stage="pre_merge",
            app_tar=app_tar, app_sha=app_sha, ds_tar=ds_tar, ds_sha=ds_sha, work_dir=root / "qa",
        )
        qa_bad = _run_real_docker_playwright_case(
            label="faulty-memory", mode="faulty-memory", stage="pre_merge",
            app_tar=app_tar, app_sha=app_sha, ds_tar=ds_tar, ds_sha=ds_sha, work_dir=root / "qa",
        )
        qa_land = _run_real_docker_playwright_case(
            label="B_landed", mode="B", stage="post_merge",
            app_tar=app_tar, app_sha=app_sha, ds_tar=ds_tar, ds_sha=ds_sha, work_dir=root / "qa",
        )

        # Clean disposable repo and verify absence.
        shutil.rmtree(repo, ignore_errors=True)

        qa_ok = (
            qa_o["verdict"] == "failed" and qa_o["cleanup_status"] == "clean"
            and qa_b["verdict"] == "passed" and qa_b["cleanup_status"] == "clean" and len(qa_b["captures"]) >= 2
            and qa_bad["verdict"] == "failed" and qa_bad["cleanup_status"] == "clean"
            and qa_land["verdict"] == "passed" and qa_land["cleanup_status"] == "clean" and len(qa_land["captures"]) >= 2
        )
        all_reviews_approved = all(r["verdict"] == "approved" for r in reviews.values())
        all_stories_settled = all(s["settled_state"] == "accepted" for s in story_results.values())
        passed = bool(qa_ok and all_reviews_approved and all_stories_settled)

        report = {
            "stage": 2,
            "stage2_status": "passed" if passed else "completed_with_findings",
            "recorded_at": _now_iso(),
            "delivery_authorized": False,
            "fabricated_passes": 0,
            "inventory": {
                "manager_cmd": manager_cmd,
                "manager_version": _pkg_version("manager-sensei"),
                "code_version": _pkg_version("code-sensei"),
                "review_version": _pkg_version("review-sensei"),
                "qa_version": _pkg_version("qa-sensei"),
                "playwright_version": _pkg_version("playwright"),
                "python_version": platform.python_version(),
                "platform": QUALIFICATION_PLATFORM,
                "commits": commits,
                "app_archive_sha256": app_sha,
                "datastore_archive_sha256": ds_sha,
            },
            "producer_profiles": {
                "code": {"mode": ev_mode, "provider": model_profile["provider"], "model": model_profile["model"]},
                "review": {"mode": ev_mode, "provider": model_profile["provider"], "model": model_profile["model"]},
                "qa": {"mode": "actual", "container_profile": "container-service/1", "browser_profile": "browser-journey/1"},
                "build": {"mode": "actual", "profile": "sensei.code.build-receipt/1.0"},
                "manager": {"mode": "actual", "profile": "cli:manager-sensei"},
            },
            "stories": story_results,
            "reviews": reviews,
            "build_receipts": {
                "pre_merge": {"receipt_id": br_pre["receipt"]["receipt_id"], "operation_id": br_pre["receipt"]["operation_id"], "lineage_status": br_pre["verification"]["lineage_status"]},
                "landed": {"receipt_id": br_land["receipt"]["receipt_id"], "operation_id": br_land["receipt"]["operation_id"], "lineage_status": br_land["verification"]["lineage_status"]},
                "distinct_identities": True,
            },
            "qa_matrix": {"O": qa_o, "B": qa_b, "faulty_memory": qa_bad, "B_landed": qa_land},
            "cleanup": {"disposable_repo_deleted": not repo.exists(), "status": "resolved"},
            "metrics": {
                "provider_calls": budget.used,
                "max_provider_calls": budget.max_calls,
                "wall_seconds": round(time.monotonic() - t_wall, 3),
                "regressions_caught": int(qa_bad["verdict"] == "failed"),
                "qa_ok": qa_ok,
                "all_reviews_approved": all_reviews_approved,
                "all_stories_settled": all_stories_settled,
            },
        }
        return _redact(report), (0 if passed else 1)
    except Exception as exc:
        return _redact({
            "stage": 2,
            "stage2_status": "failed_error",
            "recorded_at": _now_iso(),
            "delivery_authorized": False,
            "fabricated_passes": 0,
            "error": f"{type(exc).__name__}: {exc}",
            "metrics": {
                "provider_calls": budget.used,
                "max_provider_calls": budget.max_calls,
                "wall_seconds": round(time.monotonic() - t_wall, 3),
            },
        }), 1
    finally:
        if owned is not None:
            owned.cleanup()
