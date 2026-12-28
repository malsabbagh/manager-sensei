#!/usr/bin/env python3
"""Multi-story four-CLI live pilot harness for ManagerSensei #106.

Exercises the complete notes edit-and-restart journey:
  1. Pin & freeze exact versions, request, and independent expected oracle.
  2. Seed disposable Git repo at baseline O (healthy memory-backed app).
  3. Plan via installed ``manager-sensei`` CLI (zero planning-triggered dispatch)
     and admit separately into Manager's SQLite ``InitiativeJournal``.
  4. Build OCI archives directly from ``git archive O`` and run real Docker +
     Playwright Chromium edit-and-restart baseline witness (must fail cleanly).
  5. Record explicit baseline, behavior, and implementation approvals.
  6. Execute bounded multi-story implementation (S1: durable storage update,
     S2: service/browser edit flow) via installed ``code-sensei`` CLI
     (``requirement-handoff admit/freeze/settle`` + ``delivery-integrity reconcile``)
     and independent live ``review-sensei`` CLI reviews on each story and on the
     full integrated diff O -> B (with bounded rework on real findings).
  7. Build independent OCI archives from ``git archive B``, fault control
     ``git archive B_bad``, and landed ``git archive B_landed`` (distinct build
     receipts & operation IDs). Run complete Docker + Playwright Chromium
     edit-and-restart journeys on each (B pass, B_bad fail, B_landed pass).
  8. Join exact same-subject Code, Review, QA, and continuity receipts through
     Manager's native ``InitiativeJournal`` + ``#120`` ``delivery_ledger``,
     verify idempotent resume, 4 negative controls, repo deletion, and offline
     readback.

Never fabricates passes, never reuses prebuilt fixture archives, never prints
secret values, and always keeps ``delivery_authorized: false``.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
try:
    import manager_sensei as _manager_sensei_probe  # noqa: F401
except ImportError:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

from manager_sensei.core import Refusal
from manager_sensei.hosted_rehearsal import LiveRehearsal, ReviewInvocation, child_environment, redact_report
from manager_sensei.rehearsal_limits import (
    DEFAULT_MAX_PROVIDER_CALLS, PILOT_RETRIES, ProviderBudget, feedback_coverage, read_review, run_review_child,
    require_approved_review, review_output_paths,
)
from manager_sensei.rehearsal_routing import (
    RehearsalCoder, review_cli_route_args, route_evidence,
)

QUALIFICATION_PLATFORM = "linux/amd64"
INITIAL_NOTE_TEXT = "Initial note for pilot 106"
EDITED_NOTE_TEXT = "Edited note content verified after restart"
UNRELATED_NOTE_TEXT = "Unrelated note preserved verbatim"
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


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: int = 240,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=child_environment() if env is None else env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _git(repo: Path, *args: str, binary: bool = False) -> Any:
    env = child_environment()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Pilot 106",
            "GIT_AUTHOR_EMAIL": "pilot106@example.invalid",
            "GIT_COMMITTER_NAME": "Pilot 106",
            "GIT_COMMITTER_EMAIL": "pilot106@example.invalid",
            "GIT_AUTHOR_DATE": "2026-12-25T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-12-25T00:00:00+00:00",
            "LC_ALL": "C",
            "TZ": "UTC",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=not binary,
        timeout=60,
        check=True,
    )
    return proc.stdout if binary else proc.stdout.strip()


def _parse_json_obj(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("Model response did not contain a JSON object")
    obj = json.loads(text[start : end + 1])
    if not isinstance(obj, dict):
        raise ValueError("Parsed model output must be a JSON object")
    return obj


# ---------------------------------------------------------------------------
# Baseline & Reference Source Modules (for O, B_bad, and offline dry-run)
# ---------------------------------------------------------------------------

DOCKERFILE_APP = """FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    NOTES_APP_HOST=0.0.0.0 \\
    NOTES_APP_PORT=8080

WORKDIR /app
COPY src /app/src

USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["python3", "-m", "src.service.app"]
"""

DOCKERFILE_DATASTORE = """FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1 \\
    NOTES_DATA_HOST=0.0.0.0 \\
    NOTES_DATA_PORT=8081 \\
    NOTES_DATA_DIR=/data

WORKDIR /app
COPY src /app/src
RUN mkdir -p /data && chown 65534:65534 /data

USER 65534:65534
VOLUME ["/data"]
EXPOSE 8081
ENTRYPOINT ["python3", "-m", "src.storage.server"]
"""

BASELINE_STORE_PY = '''"""Memory-only baseline note store (lost on restart)."""
from __future__ import annotations

import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

MAX_TEXT_LENGTH = 8192
MAX_TITLE_LENGTH = 256
_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class NoteStore:
    def __init__(self, data_dir: str | Path | None = None, *, volume_id: str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else None
        self.instance_id = f"ds-{uuid.uuid4().hex[:12]}"
        self.start_identity = f"dsstart-{uuid.uuid4().hex[:16]}"
        self.volume_id = volume_id or "vol-volatile"
        self._lock = threading.Lock()
        self._notes: dict[str, dict[str, str]] = {}

    def health(self) -> dict[str, object]:
        with self._lock:
            count = len(self._notes)
        return {
            "ok": True,
            "mode": "volatile",
            "instance_id": self.instance_id,
            "start_identity": self.start_identity,
            "volume_id": self.volume_id,
            "note_count": count,
        }

    def create_note(self, *, title: str = "", text: object, note_id: str | None = None) -> dict[str, str]:
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
            raise ValueError("note text must be a nonempty string within limit")
        if not isinstance(title, str) or len(title) > MAX_TITLE_LENGTH:
            raise ValueError("note title must be a string within limit")
        if note_id is None:
            nid = uuid.uuid4().hex[:16]
        else:
            if not isinstance(note_id, str) or not _NOTE_ID_RE.fullmatch(note_id):
                raise ValueError("invalid note id")
            nid = note_id
        ts = _utc_now()
        with self._lock:
            if nid in self._notes:
                raise ValueError("note id already exists")
            rec = {"id": nid, "title": title, "text": text, "created_at": ts, "updated_at": ts}
            self._notes[nid] = rec
            return dict(rec)

    def update_note(self, note_id: str, *, text: object, title: object = None) -> dict[str, str]:
        raise NotImplementedError("baseline does not implement durable update")

    def get_note(self, note_id: str) -> dict[str, str] | None:
        with self._lock:
            rec = self._notes.get(note_id)
            return dict(rec) if rec else None

    def list_notes(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(self._notes[k]) for k in sorted(self._notes)]
'''

BASELINE_SERVER_PY = '''"""HTTP datastore server (baseline)."""
from __future__ import annotations

import json
import os
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import NoteStore

MAX_BODY_BYTES = 65536


def create_server(host: str = "0.0.0.0", port: int = 8081, *, data_dir: str | None = None, volume_id: str | None = None) -> ThreadingHTTPServer:
    store = NoteStore(data_dir=data_dir, volume_id=volume_id)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send_json(self, status: int, payload: object) -> None:
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\\n"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, object]:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("body exceeds limit")
            data = json.loads((self.rfile.read(length) if length else b"{}").decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("body must be JSON object")
            return data

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                return self._send_json(200, store.health())
            if path == "/notes":
                return self._send_json(200, {"notes": store.list_notes()})
            if path.startswith("/notes/"):
                nid = urllib.parse.unquote(path[len("/notes/"):])
                rec = store.get_note(nid)
                if rec is None:
                    return self._send_json(404, {"error": "not found"})
                return self._send_json(200, rec)
            return self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/notes":
                try:
                    body = self._read_json()
                    rec = store.create_note(
                        title=str(body.get("title") or ""),
                        text=body.get("text"),
                        note_id=str(body["id"]) if body.get("id") else None,
                    )
                except ValueError as exc:
                    return self._send_json(400, {"error": str(exc)})
                return self._send_json(201, rec)
            if path.startswith("/notes/"):
                nid = urllib.parse.unquote(path[len("/notes/"):])
                try:
                    body = self._read_json()
                    rec = store.update_note(nid, text=body.get("text"), title=body.get("title"))
                except KeyError:
                    return self._send_json(404, {"error": "not found"})
                except (ValueError, NotImplementedError) as exc:
                    return self._send_json(400, {"error": str(exc)})
                return self._send_json(200, rec)
            return self._send_json(404, {"error": "not found"})

        def do_PUT(self) -> None:
            self.do_POST()

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.note_store = store  # type: ignore[attr-defined]
    return srv


def main() -> None:
    host = os.environ.get("NOTES_DATA_HOST", "0.0.0.0")
    port = int(os.environ.get("NOTES_DATA_PORT", "8081"))
    data_dir = os.environ.get("NOTES_DATA_DIR", "/data")
    volume_id = os.environ.get("NOTES_VOLUME_ID")
    create_server(host, port, data_dir=data_dir, volume_id=volume_id).serve_forever()


if __name__ == "__main__":
    main()
'''

TARGET_STORE_PY = '''"""Durable SQLite WAL note store with immutable created_at and strict validation."""
from __future__ import annotations

import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_TEXT_LENGTH = 8192
MAX_TITLE_LENGTH = 256
_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _utc_now(after: str | None = None) -> str:
    now_dt = datetime.now(timezone.utc)
    if after:
        try:
            prev_dt = datetime.fromisoformat(after.replace("Z", "+00:00"))
            if now_dt <= prev_dt:
                time.sleep(0.002)
                now_dt = datetime.now(timezone.utc)
                if now_dt <= prev_dt:
                    now_dt = prev_dt + timedelta(microseconds=1000)
        except ValueError:
            pass
    return now_dt.isoformat()


def _validate_text(text: object) -> str:
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH:
        raise ValueError("note text must be a nonempty string within limit")
    return text


def _validate_title(title: object) -> str:
    if not isinstance(title, str) or len(title) > MAX_TITLE_LENGTH:
        raise ValueError("note title must be a string within limit")
    return title


def _validate_note_id(note_id: object) -> str:
    if not isinstance(note_id, str) or not _NOTE_ID_RE.fullmatch(note_id):
        raise ValueError("invalid note id")
    return note_id


class NoteStore:
    def __init__(self, data_dir: str | Path | None = None, *, volume_id: str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else None
        self.db_path = (self.data_dir / "notes.db") if self.data_dir else None
        self.instance_id = f"ds-{uuid.uuid4().hex[:12]}"
        self.start_identity = f"dsstart-{uuid.uuid4().hex[:16]}"
        self.volume_id = volume_id or (f"vol-{uuid.uuid4().hex[:10]}" if self.data_dir else "vol-memory")
        self._lock = threading.Lock()
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
        else:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS notes ("
            "id TEXT PRIMARY KEY, "
            "title TEXT NOT NULL, "
            "text TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        self._conn.commit()

    def health(self) -> dict[str, object]:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM notes").fetchone()
            count = int(row[0]) if row else 0
        return {
            "ok": True,
            "mode": "durable" if self.data_dir is not None else "memory",
            "instance_id": self.instance_id,
            "start_identity": self.start_identity,
            "volume_id": self.volume_id,
            "note_count": count,
        }

    def create_note(self, *, title: object = "", text: object, note_id: object = None) -> dict[str, str]:
        clean_text = _validate_text(text)
        clean_title = _validate_title("" if title is None else title)
        nid = uuid.uuid4().hex[:16] if note_id is None else _validate_note_id(note_id)
        ts = _utc_now()
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO notes (id, title, text, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (nid, clean_title, clean_text, ts, ts),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise ValueError("note id already exists") from exc
            except BaseException:
                self._conn.rollback()
                raise
        return {"id": nid, "title": clean_title, "text": clean_text, "created_at": ts, "updated_at": ts}

    def update_note(self, note_id: str, *, text: object, title: object = None) -> dict[str, str]:
        nid = _validate_note_id(note_id)
        clean_text = _validate_text(text)
        clean_title = None if title is None else _validate_title(title)
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT id, title, text, created_at, updated_at FROM notes WHERE id = ?",
                    (nid,),
                ).fetchone()
                if row is None:
                    raise KeyError(nid)
                new_title = row[1] if clean_title is None else clean_title
                new_updated = _utc_now(after=row[4])
                self._conn.execute(
                    "UPDATE notes SET title = ?, text = ?, updated_at = ? WHERE id = ?",
                    (new_title, clean_text, new_updated, nid),
                )
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise
        return {"id": row[0], "title": new_title, "text": clean_text, "created_at": row[3], "updated_at": new_updated}

    def get_note(self, note_id: str) -> dict[str, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, title, text, created_at, updated_at FROM notes WHERE id = ?",
                (note_id,),
            ).fetchone()
        if row is None:
            return None
        return {"id": row[0], "title": row[1], "text": row[2], "created_at": row[3], "updated_at": row[4]}

    def list_notes(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, text, created_at, updated_at FROM notes ORDER BY id"
            ).fetchall()
        return [{"id": r[0], "title": r[1], "text": r[2], "created_at": r[3], "updated_at": r[4]} for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
'''

TARGET_UI_PY = '''"""Escaped HTML rendering for notes list and edit pages."""
from __future__ import annotations

import html


def render_index(
    notes: list[dict[str, str]],
    *,
    status_msg: str = "",
    error_msg: str = "",
    saved_id: str | None = None,
) -> bytes:
    items = []
    for n in notes:
        nid = html.escape(str(n.get("id", "")), quote=True)
        title = html.escape(str(n.get("title", "")), quote=True)
        text = html.escape(str(n.get("text", "")), quote=True)
        items.append(f'<li data-note-id="{nid}"><a href="/notes/{nid}">{title or nid}</a>: {text}</li>')
    id_html = f'<span id="saved-note-id" data-testid="note-id">{html.escape(saved_id, quote=True)}</span>' if saved_id else ""
    status_html = (
        f'<p id="status" data-testid="confirmation">{html.escape(status_msg, quote=True)}</p>{id_html}'
        if status_msg
        else ""
    )
    error_html = (
        f'<p id="error" data-testid="error-banner">{html.escape(error_msg, quote=True)}</p>'
        if error_msg
        else ""
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Notes</title></head><body>"
        "<h1>Notes</h1>"
        f"{status_html}{error_html}"
        "<form method='post' action='/notes'>"
        "<input name='title' data-testid='title-input' placeholder='Title'/>"
        "<textarea name='text' data-testid='note-input' placeholder='Note text'></textarea>"
        "<button type='submit' data-testid='save-button'>Save</button>"
        "</form>"
        f"<ul id='notes'>{''.join(items)}</ul>"
        "</body></html>"
    ).encode("utf-8")


def render_note_detail(
    note: dict[str, str],
    *,
    status_msg: str = "",
    error_msg: str = "",
) -> bytes:
    nid = html.escape(str(note.get("id", "")), quote=True)
    title = html.escape(str(note.get("title", "")), quote=True)
    text = html.escape(str(note.get("text", "")), quote=True)
    created_at = html.escape(str(note.get("created_at", "")), quote=True)
    updated_at = html.escape(str(note.get("updated_at", "")), quote=True)
    status_html = (
        f'<p id="status" data-testid="confirmation">{html.escape(status_msg, quote=True)}</p>'
        if status_msg
        else ""
    )
    error_html = (
        f'<p id="error" data-testid="error-banner">{html.escape(error_msg, quote=True)}</p>'
        if error_msg
        else ""
    )
    return (
        "<!doctype html><html><head><meta charset='utf-8'><title>Edit Note</title></head><body>"
        "<a href='/notes'>Back to Notes</a>"
        f"{status_html}{error_html}"
        f"<p>ID: <span id='note-id' data-testid='note-id'>{nid}</span></p>"
        f"<p>Created: <span id='created-at' data-testid='created-at'>{created_at}</span></p>"
        f"<p>Updated: <span id='updated-at' data-testid='updated-at'>{updated_at}</span></p>"
        f"<p>Text: <span id='note-text' data-testid='note-text'>{text}</span></p>"
        f"<form method='post' action='/notes/{nid}'>"
        f"<input name='title' data-testid='edit-title-input' value='{title}'/>"
        f"<textarea name='text' data-testid='edit-input'>{text}</textarea>"
        "<button type='submit' data-testid='edit-save-button'>Save edit</button>"
        "</form>"
        "</body></html>"
    ).encode("utf-8")
'''

_APP_PY_TEMPLATE = '''"""HTTP notes service backed by the persistent datastore container."""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..browser.ui import render_index, render_note_detail

MAX_BODY_BYTES = 65536
MAX_TITLE_LENGTH = 256
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url: str, *, method: str = "GET", payload: dict[str, object] | None = None, timeout: float = 5.0) -> tuple[int, dict[str, object]]:
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_BODY_BYTES + 1)
            if len(raw) > MAX_BODY_BYTES:
                return 502, {"error": "datastore response too large"}
            doc = json.loads(raw.decode("utf-8"))
            return resp.status, doc if isinstance(doc, dict) else {"value": doc}
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(MAX_BODY_BYTES)
        finally:
            exc.close()
        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception:
            doc = {"error": str(exc.reason)}
        return exc.code, doc if isinstance(doc, dict) else {"error": str(doc)}


class NotesService:
    def __init__(self, *, datastore_url: str | None = None, mode: str = "durable") -> None:
        self.datastore_url = datastore_url.rstrip("/") if datastore_url else None
        self.mode = mode
        self.app_instance_id = f"app-{uuid.uuid4().hex[:12]}"
        self._lock = threading.Lock()
        self._memory: dict[str, dict[str, str]] = {}

    def health(self) -> tuple[int, dict[str, object]]:
        ds_ok = False
        ds_info: dict[str, object] = {}
        if self.datastore_url:
            try:
                st, body = _http_json(f"{self.datastore_url}/health")
                if st == 200 and body.get("ok"):
                    ds_ok = True
                    ds_info = body
            except Exception:
                ds_ok = False
        ok = (self.mode == "memory") or ds_ok
        return (200 if ok else 503), {
            "ok": ok,
            "mode": self.mode,
            "app_instance_id": self.app_instance_id,
            "datastore_reachable": ds_ok,
            "datastore_instance_id": ds_info.get("instance_id"),
            "datastore_start_identity": ds_info.get("start_identity"),
            "volume_id": ds_info.get("volume_id"),
        }

    def list_notes(self) -> list[dict[str, str]]:
        if self.mode != "memory":
            if not self.datastore_url:
                raise RuntimeError("datastore URL is not configured")
            st, body = _http_json(f"{self.datastore_url}/notes")
            if st != 200:
                raise RuntimeError(f"datastore list failed with HTTP {st}")
            notes = body.get("notes")
            return list(notes) if isinstance(notes, list) else []
        with self._lock:
            return [dict(self._memory[k]) for k in sorted(self._memory)]

    def get_note(self, note_id: str) -> dict[str, str] | None:
        if self.mode != "memory":
            if not self.datastore_url:
                raise RuntimeError("datastore URL is not configured")
            quoted = urllib.parse.quote(note_id, safe="")
            st, body = _http_json(f"{self.datastore_url}/notes/{quoted}")
            if st == 404:
                return None
            if st != 200:
                raise RuntimeError(f"datastore get failed with HTTP {st}")
            return {str(k): str(v) for k, v in body.items()}
        with self._lock:
            rec = self._memory.get(note_id)
            return dict(rec) if rec else None

    def create_note(self, *, title: str, text: object) -> tuple[int, dict[str, object]]:
        if not isinstance(title, str) or len(title) > MAX_TITLE_LENGTH:
            return 400, {"error": "note title must be a string within limit"}
        if not isinstance(text, str) or not text.strip():
            return 400, {"error": "note text must not be empty or whitespace"}
        if self.mode != "memory":
            if not self.datastore_url:
                return 503, {"error": "datastore URL is not configured"}
            return _http_json(
                f"{self.datastore_url}/notes",
                method="POST",
                payload={"title": title, "text": text},
            )
        from datetime import datetime, timezone
        nid = uuid.uuid4().hex[:16]
        ts = datetime.now(timezone.utc).isoformat()
        rec = {"id": nid, "title": title, "text": text, "created_at": ts, "updated_at": ts}
        with self._lock:
            self._memory[nid] = rec
        return 201, rec

    # Datastore server (src/storage/server.py) accepts POST /notes/<id> with {"text": str} and optional "title" (omitting "title" preserves the existing title), returning 200 note JSON / 400 / 404.
    def update_note(self, note_id: str, *, text: object, title: object = None) -> tuple[int, dict[str, object]]:
        if title is not None and (not isinstance(title, str) or len(title) > MAX_TITLE_LENGTH):
            return 400, {"error": "note title must be a string within limit"}
        if not isinstance(text, str) or not text.strip():
            return 400, {"error": "note text must not be empty or whitespace"}
# __PILOT106_UPDATE_NOTE_BODY__
        from datetime import datetime, timezone
        with self._lock:
            existing = self._memory.get(note_id)
            if existing is None:
                return 404, {"error": "not found"}
            updated = dict(existing)
            updated["text"] = text
            if title is not None:
                updated["title"] = title
            updated["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._memory[note_id] = updated
            return 200, updated


def create_server(host: str = "0.0.0.0", port: int = 8080, *, datastore_url: str | None = None, mode: str = "durable") -> ThreadingHTTPServer:
    svc = NotesService(datastore_url=datastore_url, mode=mode)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            return

        def _send(self, status: int, raw: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, status: int, payload: object) -> None:
            self._send(status, json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\\n", "application/json")

        def _read_body(self) -> dict[str, object]:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("body exceeds limit")
            raw = self.rfile.read(length) if length else b""
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" in ctype:
                doc = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(doc, dict):
                    raise ValueError("JSON body must be an object")
                return doc
            parsed = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            return {k: v[-1] for k, v in parsed.items()}

        def _wants_json(self) -> bool:
            accept = (self.headers.get("Accept") or "").lower()
            ctype = (self.headers.get("Content-Type") or "").lower()
            return "application/json" in accept or "application/json" in ctype

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                st, body = svc.health()
                return self._send_json(st, body)
            if path == "/api/notes":
                try:
                    return self._send_json(200, {"notes": svc.list_notes()})
                except Exception as exc:
                    return self._send_json(503, {"error": str(exc)})
            if path.startswith("/api/notes/"):
                nid = urllib.parse.unquote(path[len("/api/notes/"):])
                try:
                    note = svc.get_note(nid)
                except Exception as exc:
                    return self._send_json(503, {"error": str(exc)})
                if note is None:
                    return self._send_json(404, {"error": "not found"})
                return self._send_json(200, note)
            if path in ("/", "/notes"):
                try:
                    notes = svc.list_notes()
                except Exception as exc:
                    return self._send(503, render_index([], error_msg=str(exc)), "text/html; charset=utf-8")
                return self._send(200, render_index(notes), "text/html; charset=utf-8")
            if path.startswith("/notes/"):
                nid = urllib.parse.unquote(path[len("/notes/"):])
                try:
                    note = svc.get_note(nid)
                except Exception as exc:
                    return self._send(503, render_index([], error_msg=str(exc)), "text/html; charset=utf-8")
                if note is None:
                    return self._send(404, render_index([], error_msg="Note not found."), "text/html; charset=utf-8")
                return self._send(200, render_note_detail(note), "text/html; charset=utf-8")
            return self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            try:
                body = self._read_body()
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            wants_json = self._wants_json()
            if path in ("/", "/notes"):
                title = body.get("title", "")
                text = body.get("text")
                st, res = svc.create_note(title=title if isinstance(title, str) else "", text=text)
                if wants_json:
                    return self._send_json(st, res)
                notes = svc.list_notes()
                if st in (200, 201):
                    return self._send(200, render_index(notes, status_msg="Saved", saved_id=str(res["id"])), "text/html; charset=utf-8")
                return self._send(st, render_index(notes, error_msg=str(res.get("error", "Invalid note"))), "text/html; charset=utf-8")
            if path.startswith("/notes/"):
                nid = urllib.parse.unquote(path[len("/notes/"):])
                title_opt = body.get("title") if "title" in body else None
                st, res = svc.update_note(nid, text=body.get("text"), title=title_opt)
                if wants_json:
                    return self._send_json(st, res)
                if st == 200:
                    return self._send(200, render_note_detail({str(k): str(v) for k, v in res.items()}, status_msg="Saved"), "text/html; charset=utf-8")
                current = svc.get_note(nid)
                if current is None:
                    return self._send(404, render_index([], error_msg="Note not found."), "text/html; charset=utf-8")
                return self._send(st, render_note_detail(current, error_msg=str(res.get("error", "Invalid edit"))), "text/html; charset=utf-8")
            return self._send_json(404, {"error": "not found"})

    srv = ThreadingHTTPServer((host, port), Handler)
    srv.notes_service = svc  # type: ignore[attr-defined]
    return srv


def main() -> None:
    host = os.environ.get("NOTES_APP_HOST", "0.0.0.0")
    port = int(os.environ.get("NOTES_APP_PORT", "8080"))
    ds_url = os.environ.get("NOTES_DATASTORE_URL")
    mode = os.environ.get("NOTES_MODE") or ("durable" if ds_url else "memory")
    create_server(host, port, datastore_url=ds_url, mode=mode).serve_forever()


if __name__ == "__main__":
    main()
'''

_UPDATE_NOTE_MARKER = "# __PILOT106_UPDATE_NOTE_BODY__"
_DURABLE_UPDATE_NOTE_BODY = (
    '        if self.mode != "memory":\n'
    '            if not self.datastore_url:\n'
    '                return 503, {"error": "datastore URL is not configured"}\n'
    '            quoted = urllib.parse.quote(note_id, safe="")\n'
    '            payload: dict[str, object] = {"text": text}\n'
    '            if title is not None:\n'
    '                payload["title"] = title\n'
    '            return _http_json(f"{self.datastore_url}/notes/{quoted}", method="POST", payload=payload)'
)
_FAULT_MEMORY_UPDATE_NOTE_BODY = (
    '        # Fault control B_bad: caches edits in memory and omits datastore update.\n'
    '        if self.mode != "memory":\n'
    '            if not self.datastore_url:\n'
    '                return 503, {"error": "datastore URL is not configured"}\n'
    '            existing = self.get_note(note_id)\n'
    '            if existing is None:\n'
    '                return 404, {"error": "not found"}\n'
    '            from datetime import datetime, timezone\n'
    '            updated = dict(existing)\n'
    '            updated["text"] = text\n'
    '            if title is not None:\n'
    '                updated["title"] = title\n'
    '            updated["updated_at"] = datetime.now(timezone.utc).isoformat()\n'
    '            with self._lock:\n'
    '                self._memory[note_id] = updated\n'
    '            return 200, updated'
)
_BASELINE_UPDATE_NOTE_BODY = (
    '        # Baseline O: caches edits in memory without forwarding to datastore.\n'
    '        if self.mode != "memory":\n'
    '            if not self.datastore_url:\n'
    '                return 503, {"error": "datastore URL is not configured"}\n'
    '            existing = self.get_note(note_id)\n'
    '            if existing is None:\n'
    '                return 404, {"error": "not found"}\n'
    '            from datetime import datetime, timezone\n'
    '            updated = dict(existing)\n'
    '            updated["text"] = text\n'
    '            if title is not None:\n'
    '                updated["title"] = title\n'
    '            updated["updated_at"] = datetime.now(timezone.utc).isoformat()\n'
    '            with self._lock:\n'
    '                self._memory[note_id] = updated\n'
    '            return 200, updated'
)
if _APP_PY_TEMPLATE.count(_UPDATE_NOTE_MARKER) != 1:
    raise RuntimeError("_APP_PY_TEMPLATE must contain _UPDATE_NOTE_MARKER exactly once")
TARGET_APP_PY = _APP_PY_TEMPLATE.replace(_UPDATE_NOTE_MARKER, _DURABLE_UPDATE_NOTE_BODY, 1)
FAULT_BAD_APP_PY = _APP_PY_TEMPLATE.replace(_UPDATE_NOTE_MARKER, _FAULT_MEMORY_UPDATE_NOTE_BODY, 1)
BASELINE_APP_PY = _APP_PY_TEMPLATE.replace(_UPDATE_NOTE_MARKER, _BASELINE_UPDATE_NOTE_BODY, 1)
for _name, _src in (("TARGET_APP_PY", TARGET_APP_PY), ("FAULT_BAD_APP_PY", FAULT_BAD_APP_PY), ("BASELINE_APP_PY", BASELINE_APP_PY)):
    if _UPDATE_NOTE_MARKER in _src:
        raise RuntimeError(f"{_name} still contains unsubstituted marker")
if FAULT_BAD_APP_PY == TARGET_APP_PY or "omits datastore update" not in FAULT_BAD_APP_PY:
    raise RuntimeError("FAULT_BAD_APP_PY did not apply expected fault marker")
if BASELINE_APP_PY == TARGET_APP_PY or "without forwarding to datastore" not in BASELINE_APP_PY:
    raise RuntimeError("BASELINE_APP_PY did not apply expected baseline marker")


def _write_repo_file(repo: Path, rel: str, content: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# Developer Verification Checks (S1 storage + S2 HTTP/HTML)
# ---------------------------------------------------------------------------

def _run_dev_check_s1(repo: Path) -> tuple[bool, str]:
    script = r"""
import inspect, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from src.storage.store import NoteStore

text = inspect.signature(NoteStore.create_note).parameters.get("text")
assert text is not None and text.kind is inspect.Parameter.KEYWORD_ONLY and text.default is inspect.Parameter.empty, (
    "S1_STORAGE_COMPATIBILITY:required_text create_note text must remain required and keyword-only"
)
for data_dir in (None, ""):
    memory = NoteStore(data_dir=data_dir)
    try:
        assert memory.health()["mode"] == "memory" and not Path("notes.db").exists(), (
            "S1_STORAGE_COMPATIBILITY:empty_path default and empty data_dir must stay in memory"
        )
        try:
            memory.create_note(title="Missing text")
        except TypeError:
            pass
        else:
            raise AssertionError("S1_STORAGE_COMPATIBILITY:required_text create_note accepted omitted text")
    finally:
        if hasattr(memory, "close"):
            memory.close()

with tempfile.TemporaryDirectory() as td:
    s1 = NoteStore(data_dir=td)
    n1 = s1.create_note(title="First", text="Alpha")
    n2 = s1.create_note(title="Second", text="Beta")
    assert n1["id"] and n1["created_at"] == n1["updated_at"]
    # Malformed edits must fail without overwriting n1.
    for bad in ("", "   ", 123, "x" * 9000):
        try:
            s1.update_note(n1["id"], text=bad)
            raise AssertionError(f"Expected ValueError for {bad!r}")
        except ValueError:
            pass
    assert s1.get_note(n1["id"])["text"] == "Alpha"
    # Missing note raises KeyError without leaving a stuck transaction.
    try:
        s1.update_note("missing-id", text="x")
        raise AssertionError("Expected KeyError for missing note")
    except KeyError:
        pass
    n3 = s1.create_note(title="Third", text="Gamma")
    assert s1.get_note(n3["id"])["text"] == "Gamma"
    # Duplicate note id raises ValueError without corrupting existing data.
    try:
        s1.create_note(title="Dup", text="Dup", note_id=n1["id"])
        raise AssertionError("Expected ValueError for duplicate note_id")
    except ValueError:
        pass
    assert s1.get_note(n1["id"])["text"] == "Alpha"
    # Valid edit omitting title preserves title, keeps id & created_at, advances updated_at, leaves n2 intact.
    u1 = s1.update_note(n1["id"], text="Alpha edited")
    assert u1["id"] == n1["id"]
    assert u1["title"] == "First"
    assert u1["created_at"] == n1["created_at"]
    assert u1["updated_at"] != n1["updated_at"]
    assert s1.get_note(n2["id"])["text"] == "Beta"
    # Explicit title update persists and still preserves created_at.
    u1b = s1.update_note(n1["id"], text="Alpha edited 2", title="First renamed")
    assert u1b["title"] == "First renamed"
    assert u1b["text"] == "Alpha edited 2"
    assert u1b["created_at"] == n1["created_at"]
    assert u1b["updated_at"] != u1["updated_at"]
    if hasattr(s1, "close"):
        s1.close()
    # Disk reload persistence check.
    s2 = NoteStore(data_dir=td)
    reloaded = s2.get_note(n1["id"])
    assert reloaded == u1b, (reloaded, u1b)
    assert s2.get_note(n2["id"])["text"] == "Beta"
    assert s2.get_note(n3["id"])["text"] == "Gamma"
    if hasattr(s2, "close"):
        s2.close()
print("S1_STORAGE_DEV_CHECK_OK")
"""
    # A broken empty-path implementation must not create files in the
    # caller's current checkout while this read-only compatibility runs.
    with tempfile.TemporaryDirectory(prefix="pilot106-s1-check-") as scratch:
        proc = _run_cmd(
            [sys.executable, "-B", "-c", script, str(repo.resolve())],
            cwd=Path(scratch),
            timeout=60,
            env={**child_environment(), "PYTHONDONTWRITEBYTECODE": "1"},
        )
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


_S2_RELAY_EXPECTED = {"upstream_200": 200, "upstream_400": 400, "upstream_404": 404}
_S2_RELAY_FILES = (
    "src/__init__.py",
    "src/browser/__init__.py",
    "src/browser/ui.py",
    "src/service/__init__.py",
    "src/service/app.py",
)


def _run_s2_upstream_status_check(repo: Path) -> dict[str, Any]:
    """Force actual wire responses using otherwise valid edits, not local validation."""
    script = r"""
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import TCPServer

sys.path.insert(0, sys.argv[1])
from src.service.app import NotesService

cases = json.loads(sys.argv[2])
note_ids = {"upstream_200": "0011223344556677", "upstream_400": "8899aabbccddeeff", "upstream_404": "0123456789abcdef"}
case_by_path = {f"/notes/{note_id}": case for case, note_id in note_ids.items()}
requests = []
payload = {"text": "valid edit", "title": "valid title"}

def response_body(case):
    return {"response_from_test_datastore": case}

class DatastoreHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        received = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        requests.append({"path": self.path, "payload": received})
        case = case_by_path.get(self.path)
        raw = json.dumps(response_body(case)).encode()
        self.send_response(cases.get(case, 412))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass

class Datastore(HTTPServer):
    def server_bind(self):
        # HTTPServer resolves the local hostname on bind. This disposable
        # numeric loopback server doesn't need DNS or the runner resolver.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(5)
        return client, address

observed = {}
driver_error = None
with Datastore(("127.0.0.1", 0), DatastoreHandler) as datastore:
    finished = threading.Event()
    datastore.timeout = 0.1

    def exercise_candidate():
        global driver_error
        try:
            service = NotesService(datastore_url=f"http://127.0.0.1:{datastore.server_port}", mode="durable")
            for case in cases:
                start = len(requests)
                note_id = note_ids[case]
                result = service.update_note(note_id, **payload)
                is_pair = isinstance(result, tuple) and len(result) == 2 and type(result[0]) is int
                observed[case] = {
                    "observed_http_status": result[0] if is_pair else None,
                    "response_body_forwarded": is_pair and result[1] == response_body(case),
                    "one_expected_post": requests[start:] == [{"path": f"/notes/{note_id}", "payload": payload}],
                }
        except Exception:
            driver_error = "candidate_execution_error"
        finally:
            finished.set()

    # The main thread owns listen/accept. Poll finite requests instead of
    # calling shutdown() and joining an independently serving HTTP thread.
    threading.Thread(target=exercise_candidate, daemon=True).start()
    deadline = time.monotonic() + 18
    while not finished.is_set() and time.monotonic() < deadline:
        datastore.handle_request()
    if not finished.is_set():
        driver_error = "driver_request_timeout"
print(json.dumps({"cases": observed, "driver_error": driver_error}, sort_keys=True))
"""
    observed: dict[str, Any] = {}
    driver_error = None
    try:
        proc = _run_cmd(
            [sys.executable, "-I", "-B", "-c", script, str(repo.resolve()), json.dumps(_S2_RELAY_EXPECTED)],
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        driver_error = "driver_timeout"
    except OSError:
        driver_error = "driver_spawn"
    else:
        if proc.returncode != 0:
            driver_error = "driver_exit"
        else:
            try:
                result = json.loads(proc.stdout)
            except ValueError:
                result = None
            cases = result.get("cases") if isinstance(result, dict) else None
            error = result.get("driver_error") if isinstance(result, dict) else None
            if isinstance(cases, dict) and error in (None, "driver_request_timeout", "candidate_execution_error"):
                observed = cases
                driver_error = error if error is not None or set(cases) == set(_S2_RELAY_EXPECTED) else "invalid_driver_output"
            else:
                driver_error = "invalid_driver_output"
    rows = {}
    for case, expected in _S2_RELAY_EXPECTED.items():
        row = observed.get(case)
        row = row if isinstance(row, dict) else {}
        status = row.get("observed_http_status")
        rows[case] = {
            "expected_http_status": expected,
            "observed_http_status": status if type(status) is int else None,
            "response_body_forwarded": row.get("response_body_forwarded") is True,
            "one_expected_post": row.get("one_expected_post") is True,
        }
    return {
        "schema": "sensei.manager.pilot-106.s2-upstream-status/1.0",
        "driver": "independent_loopback_datastore",
        "passed": driver_error is None and all(
            row["observed_http_status"] == row["expected_http_status"]
            and row["response_body_forwarded"] and row["one_expected_post"]
            for row in rows.values()
        ),
        "cases": rows,
        **({"driver_error": driver_error} if driver_error is not None else {}),
    }


def _candidate_s2_upstream_status(repo: Path, candidate: str) -> dict[str, Any]:
    """Observe only the exact Git candidate, not mutable working-tree contents."""
    with tempfile.TemporaryDirectory(prefix="pilot106-s2-status-") as tmp:
        snapshot = Path(tmp)
        for rel in _S2_RELAY_FILES:
            path = snapshot / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(_git(repo, "show", f"{candidate}:{rel}", binary=True))
        service_sha = _sha256_file(snapshot / "src/service/app.py")
        observation = _run_s2_upstream_status_check(snapshot)
    return {
        **observation,
        "candidate_commit": candidate,
        "candidate_tree": _git(repo, "rev-parse", f"{candidate}^{{tree}}"),
        "candidate_service_sha256": service_sha,
    }


def _run_dev_check_s2(repo: Path) -> tuple[bool, str]:
    script = r"""
import json, sys, tempfile, threading, urllib.error, urllib.parse, urllib.request
sys.path.insert(0, sys.argv[1])
from src.storage.server import create_server as create_ds
from src.service.app import create_server as create_app

with tempfile.TemporaryDirectory() as td:
    ds = create_ds("127.0.0.1", 0, data_dir=td)
    ds_port = ds.server_address[1]
    t_ds = threading.Thread(target=ds.serve_forever, daemon=True)
    t_ds.start()
    app = create_app("127.0.0.1", 0, datastore_url=f"http://127.0.0.1:{ds_port}", mode="durable")
    app_port = app.server_address[1]
    t_app = threading.Thread(target=app.serve_forever, daemon=True)
    t_app.start()
    try:
        base = f"http://127.0.0.1:{app_port}"
        def post_form(path, data):
            req = urllib.request.Request(base + path, data=urllib.parse.urlencode(data).encode("utf-8"), method="POST")
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8")
        def get_json(path):
            with urllib.request.urlopen(base + path, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        st, body = post_form("/notes", {"title": "N1", "text": "Hello"})
        assert st == 200 and "Saved" in body, (st, body[:200])
        _, lst = get_json("/api/notes")
        nid = lst["notes"][0]["id"]
        created_at = lst["notes"][0]["created_at"]
        st_bad, body_bad = post_form(f"/notes/{nid}", {"text": "   "})
        assert st_bad == 400 and "error-banner" in body_bad, (st_bad, body_bad[:200])
        _, after_bad = get_json(f"/api/notes/{nid}")
        assert after_bad["text"] == "Hello"
        st_ok, body_ok = post_form(f"/notes/{nid}", {"text": "Hello edited"})
        assert st_ok == 200 and "Saved" in body_ok and "Hello edited" in body_ok
        _, after_ok = get_json(f"/api/notes/{nid}")
        assert after_ok["created_at"] == created_at and after_ok["updated_at"] != created_at
        assert after_ok["title"] == "N1"
        st_miss, _ = post_form("/notes/nonexistent-id", {"text": "Missing"})
        assert st_miss == 404, st_miss
        st_title, _ = post_form(f"/notes/{nid}", {"title": "N1 renamed", "text": "Hello edited 2"})
        assert st_title == 200, st_title
        _, after_title = get_json(f"/api/notes/{nid}")
        assert after_title["title"] == "N1 renamed" and after_title["text"] == "Hello edited 2"
        assert after_title["created_at"] == created_at and after_title["updated_at"] != after_ok["updated_at"]
        # Verify NotesService.update_note directly returns (int, dict) tuple across 200/400/404.
        from src.service.app import NotesService
        svc = NotesService(datastore_url=f"http://127.0.0.1:{ds_port}", mode="durable")
        r200 = svc.update_note(nid, text="Direct ok")
        assert isinstance(r200, tuple) and len(r200) == 2 and r200[0] == 200 and isinstance(r200[1], dict), r200
        r400 = svc.update_note(nid, text="   ")
        assert isinstance(r400, tuple) and len(r400) == 2 and r400[0] == 400 and isinstance(r400[1], dict), r400
        r404 = svc.update_note("nonexistent-id", text="Nope")
        assert isinstance(r404, tuple) and len(r404) == 2 and r404[0] == 404 and isinstance(r404[1], dict), r404
    finally:
        app.shutdown(); app.server_close()
        ds.shutdown(); ds.server_close()
print("S2_SERVICE_DEV_CHECK_OK")
"""
    proc = _run_cmd(
        [sys.executable, "-B", "-c", script, str(repo)],
        timeout=60,
        env={**child_environment(), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    diagnostics = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        return False, diagnostics
    observation = _run_s2_upstream_status_check(repo)
    return observation["passed"], diagnostics + "\n" + json.dumps(observation, sort_keys=True)


# ---------------------------------------------------------------------------
# Code Generation Helper (live model with review-feedback rework)
# ---------------------------------------------------------------------------

def _implement_story(
    *,
    story_id: str,
    repo: Path,
    allowed_paths: list[str],
    live_llm: bool,
    coder: RehearsalCoder | None,
    budget: ProviderBudget,
    review_feedback: list[str] | None,
    round_idx: int,
    current_files_override: dict[str, str] | None = None,
) -> tuple[dict[str, str], str, list[dict[str, Any]]]:
    if not live_llm:
        if story_id == "S1":
            return {"src/storage/store.py": TARGET_STORE_PY}, "deterministic_local", []
        return {"src/service/app.py": TARGET_APP_PY}, "deterministic_local", []

    assert coder is not None
    if story_id == "S1":
        spec = (
            "Implement durable SQLite persistence in `src/storage/store.py` ONLY using Python stdlib `sqlite3`.\n"
            "Requirements:\n"
            "- Keep exact public interface expected by read-only `src/storage/server.py` below: "
            "`NoteStore(data_dir=None, *, volume_id=None)`, `health()`, `create_note(*, title='', text, note_id=None)`, "
            "`update_note(note_id, *, text=..., title=None)`, `get_note(note_id)`, `list_notes()`, plus `close()`.\n"
            "- Preserve baseline compatibility: `create_note` requires the keyword-only `text` argument without a default. "
            "Omitting `data_dir`, passing `None` or passing the empty string uses `':memory:'`, never the working directory.\n"
            "- With a nonempty `data_dir`, create it, connect to `Path(data_dir) / 'notes.db'` with `check_same_thread=False`, "
            "`PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`.\n"
            "- Table: `notes(id TEXT PRIMARY KEY, title TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)`. "
            "Use parameterized `?` SQL queries ONLY under `self._lock`; commit each write; wrap locked SQLite read/write operations in "
            "`try ... except BaseException: self._conn.rollback(); raise` (mapping `sqlite3.IntegrityError` to `ValueError('note id already exists')` "
            "after rollback) so ANY exception — including `KeyError` when `row is None` — rolls back and never leaves an uncommitted transaction open.\n"
            "- `update_note(note_id, *, text=..., title=None)` validates `note_id` (`_NOTE_ID_RE`), non-empty `text`, and optional `title`; "
            "raises `KeyError` if missing; preserves existing `title` when `title is None`; keeps `id` and `created_at` immutable; "
            "guarantees `updated_at != existing_updated_at` (sleep 2ms / add 1ms if clock matches).\n"
            "- `health()` returns `{'ok': True, 'mode': 'durable' if self.data_dir is not None else 'memory', 'instance_id': ..., 'start_identity': ..., 'volume_id': ..., 'note_count': count}`.\n"
            "- Pure Python 3.11+ stdlib only. Do NOT use `fcntl`, JSON files, custom exception classes, bare `except:`, or `unittest`/`pytest` test code."
        )
        ds_server = repo / "src/storage/server.py"
        readonly_ctx = (
            f"\n\nRead-only caller (`src/storage/server.py` — do NOT modify):\n```python\n{ds_server.read_text(encoding='utf-8')}```\n"
            if ds_server.is_file()
            else ""
        )
    else:
        spec = (
            "Make a MINIMAL surgical edit to `src/service/app.py` ONLY.\n"
            "Requirements:\n"
            "- Keep `MAX_TITLE_LENGTH`, `_http_json`, `health`, `list_notes`, `get_note`, `create_note`, `create_server`, all routes, comments, docstrings, and `main()` VERBATIM.\n"
            "- ONLY replace the memory-only block inside `if self.mode != \"memory\":` in `NotesService.update_note`, keeping the `if not self.datastore_url: return 503, {\"error\": \"datastore URL is not configured\"}` guard intact, "
            "so it forwards valid edits to the datastore (`POST /notes/<id>`):\n"
            "  ```python\n"
            "  if self.mode != \"memory\":\n"
            "      if not self.datastore_url:\n"
            "          return 503, {\"error\": \"datastore URL is not configured\"}\n"
            "      quoted = urllib.parse.quote(note_id, safe=\"\")\n"
            "      payload: dict[str, object] = {\"text\": text}\n"
            "      if title is not None:\n"
            "          payload[\"title\"] = title\n"
            "      return _http_json(f\"{self.datastore_url}/notes/{quoted}\", method=\"POST\", payload=payload)\n"
            "  ```\n"
            "- `_http_json(...)` already handles `urllib.error.HTTPError` and returns `(status_code, dict)` (404 missing, 400 invalid, 200 updated). "
            "`NotesService.update_note` MUST return that `(status_code, dict)` tuple directly without unpacking `body.get('note')`, rewrapping, or altering `_http_json`.\n"
            "- Do NOT change `main()`, `NOTES_MODE` handling, `MAX_TITLE_LENGTH`, `_http_json` normalization, validation order, or unrelated methods.\n"
            "- Pure Python 3.11+ stdlib only; no bare except:; no unittest/pytest test code."
        )
        readonly_ctx = ""

    current_files = (
        dict(current_files_override)
        if current_files_override is not None
        else {p: (repo / p).read_text(encoding="utf-8") for p in allowed_paths if (repo / p).is_file()}
    )
    sys_prompt = (
        "You are CodeSensei implementing one bounded story. Return ONLY a JSON object mapping each allowed "
        "relative file path to its complete replacement Python source string. No markdown fences, no prose, "
        "no unused imports, no extra paths, pure Python 3.11+ stdlib only."
    )

    def render(items: list[str], previous: dict[str, str] | None) -> tuple[str, str]:
        fb_text = ""
        if items:
            fb_text = "\n\nFix all findings in this batch and preserve earlier fixes:\n" + "\n".join(
                f"- {item}" for item in items
            )
        return sys_prompt, (
            f"Story {story_id} round {round_idx}.\nAllowed paths: {json.dumps(allowed_paths)}\n\n"
            f"{spec}{readonly_ctx}{fb_text}\n\nCurrent files:\n{json.dumps(previous)}"
        )

    def decode(raw: str) -> dict[str, str]:
        obj = _parse_json_obj(raw)
        out = {p: obj[p] for p in allowed_paths if isinstance(obj.get(p), str) and obj[p].strip()}
        if set(out) != set(allowed_paths) or set(obj) != set(allowed_paths):
            raise ValueError(f"Expected exactly the allowed paths {allowed_paths}")
        for rel, code in out.items():
            compile(code, rel, "exec")
        return out

    files, attempts = coder.generate_files(
        label=f"code-{story_id}-r{round_idx}", feedback=review_feedback or [], previous=current_files,
        budget=budget, default_retries=PILOT_RETRIES, render=render, decode=decode,
    )
    return files, "live_provider", attempts


# ---------------------------------------------------------------------------
# ReviewSensei Integration (inventory + closed envelopes + live CLI review)
# ---------------------------------------------------------------------------

def _run_review(
    *,
    review_bin: str | None,
    repo: Path,
    base_sha: str,
    head_sha: str,
    diff_sha256: str,
    policy_sha256: str,
    work_dir: Path,
    review_id: str,
    live_llm: bool,
    review: ReviewInvocation | None,
    budget: ProviderBudget,
) -> dict[str, Any]:
    if live_llm != (review is not None):
        raise Refusal("invalid_rehearsal_plan", "Review binding does not match rehearsal mode.", 3)
    review_route = review.route if review else None
    work_dir.mkdir(parents=True, exist_ok=True)
    patch_bytes = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", base_sha, head_sha, "--", binary=True)
    patch_path = work_dir / f"{review_id}.patch"
    patch_path.write_bytes(patch_bytes)
    patch_sha = _sha256_bytes(patch_bytes)
    if patch_sha != diff_sha256:
        raise RuntimeError(f"Diff SHA mismatch for {review_id}")

    if review_bin is not None:
        inv_proc = _run_cmd([review_bin, "plan", "--diff", str(patch_path), "--json", "--diff-inventory-only"], timeout=60)
        if inv_proc.returncode != 0:
            raise RuntimeError(f"review-sensei diff inventory failed: {inv_proc.stderr or inv_proc.stdout}")
        inv_doc = json.loads(inv_proc.stdout)
        inventory = inv_doc.get("inventory") if isinstance(inv_doc.get("inventory"), dict) else inv_doc
        if inventory.get("diff_sha256") != diff_sha256:
            raise RuntimeError("Inventory diff_sha256 mismatch")
    else:
        changed = [p for p in _git(repo, "diff", "--name-only", base_sha, head_sha).splitlines() if p]
        inventory = {"diff_sha256": diff_sha256, "paths": changed, "hunks": [{"path": p, "index": 0} for p in changed]}

    relay_observation = None
    if live_llm and "src/service/app.py" in inventory["paths"]:
        relay_observation = _candidate_s2_upstream_status(repo, head_sha)
        _write_json(work_dir / f"{review_id}-s2-upstream-status.json", relay_observation)
        if not relay_observation["passed"]:
            raise RuntimeError(
                f"Candidate S2 datastore relay check failed for {review_id}: "
                + json.dumps(
                    {k: relay_observation[k] for k in ("driver_error", "cases") if k in relay_observation},
                    sort_keys=True,
                )
            )

    req_env = {
        "schema": "sensei.review.request/1.0",
        "request_id": review_id,
        "candidate": {
            "base_sha": base_sha,
            "merge_base_sha": base_sha,
            "head_sha": head_sha,
            "diff_sha256": diff_sha256,
        },
        "generation_profile": f"pilot-106-{review_route.provider}" if review_route else "pilot-106-offline",
        "inventory": inventory,
        "requested_categories": ["correctness", "security"],
        "qualified_route": {
            "provider": review_route.provider if review_route else "fixture",
            "model": review_route.model if review_route else "fixture-v1",
            "stage": "primary",
            "mode": "live" if live_llm else "fixture",
        },
        "policy_sha256": policy_sha256,
        "budget": budget.review_budget(review_route),
        "task_context_sha256": _canonical_sha256(relay_observation) if relay_observation is not None else None,
    }
    req_path = _write_json(work_dir / f"{review_id}-request.json", req_env)
    if review_bin is not None:
        val_req = _run_cmd([review_bin, "envelope", "request", "--input", str(req_path)], timeout=30)
        if val_req.returncode != 0:
            raise RuntimeError(f"review-sensei envelope request failed: {val_req.stderr or val_req.stdout}")

    findings: list[dict[str, Any]] = []
    blocking_feedback: list[str] = []
    feedback_paths: list[str] = []
    exit_code = 0
    mode = "fixture"
    summary = "deterministic offline review envelope"
    native_import: dict[str, Any] | None = None
    if live_llm:
        assert review_bin is not None
        mode = "actual"
        out_json, out_outcome_json = review_output_paths(work_dir, review_id)
        budget.consume("review", f"review-{review_id}", review_allowance=req_env["budget"]["max_calls"])
        review_instructions = (
            "Repository contract to check against the current candidate: "
            "src/storage/server.py calls store.update_note(nid, text=..., title=...) on POST /notes/<id>, "
            "catches KeyError -> 404 and ValueError -> 400, and returns 200 with the updated note JSON "
            "(id, title, text, created_at, updated_at). "
            "src/service/app.py's _http_json(...) is expected to catch urllib.error.HTTPError and return (status_code, dict); "
            "NotesService.update_note should forward that status and body unchanged. "
            "Each story (S1 = src/storage/store.py, S2 = src/service/app.py) has a single-file permitted_write_scope; "
            "independent behavioral checks and Docker+Playwright restart QA run externally against the exact commit, "
            "so do not raise blocking findings solely for missing test files inside the single-file production diff."
        )
        if relay_observation is not None:
            review_instructions += (
                "\nObserved on the exact candidate by the independent loopback datastore with valid edit inputs "
                "(not app-side input validation). This evidence is limited to status, response-body forwarding, "
                "and one expected POST per case; it does not decide review findings, approval, or restart QA. "
                + json.dumps(relay_observation, sort_keys=True)
            )
        exit_code = run_review_child(
            _run_cmd, [
                review_bin,
                "--diff", str(patch_path),
                *review_cli_route_args(review_route),
                "--base-sha", base_sha,
                "--head-sha", head_sha,
                "--context-root", str(repo),
                "--enable-symbol-context",
                "--symbol-context-allowed-path", "src/**",
                "--instructions", review_instructions,
                "--format", "json",
                "--output", str(out_json),
                "--outcome", str(out_outcome_json),
                "--exit-semantics", "operational",
                "--allow-unqualified-profile",
            ],
            cwd=repo,
            env=review.environment(),
            timeout=review_route.timeout_seconds,
        )
        native_import, summary, findings, blocking_feedback, feedback_paths = read_review(
            req_env, result=out_json, outcome=out_outcome_json, exit_code=exit_code,
            budget=budget, redact=review.redact,
        )

    result_obj = {"commit": head_sha, "base_sha": base_sha, "diff_sha256": diff_sha256, "mode": mode, "summary": summary, "findings": findings}
    result_obj["feedback_sha256"] = feedback_coverage(blocking_feedback)["feedback_sha256"]
    outcome_obj = {"exit_code": exit_code, "commit": head_sha, "mode": mode}
    result_bytes = _canonical_bytes(result_obj)
    outcome_bytes = _canonical_bytes(outcome_obj)
    if live_llm:
        assert native_import is not None
        unresolved = int(native_import["unresolved_blocking"])
        verdict = str(native_import["verdict"])
        coverage_complete = bool(native_import["coverage_complete"]) and verdict != "incomplete"
        if coverage_complete:
            covered_paths = list(native_import["covered_paths"])
            covered_hunks = int(native_import["covered_hunks"])
            ver_status = "verified"
            obligations: list[str] = []
        else:
            covered_paths = []
            covered_hunks = 0
            ver_status = "incomplete"
            obligations = ["complete_coverage"]
    else:
        unresolved = sum(1 for f in findings if f["blocking"] and f["status"] == "open")
        coverage_complete = True
        covered_paths = list(inventory["paths"])
        covered_hunks = len(inventory["hunks"])
        ver_status = "verified"
        verdict = "changes_requested" if unresolved > 0 else "approved"
        obligations = []

    res_env = {
        "schema": "sensei.review/1.0",
        "request_sha256": _canonical_sha256(req_env),
        "candidate": dict(req_env["candidate"]),
        "policy_sha256": policy_sha256,
        "inventory_sha256": _canonical_sha256(inventory),
        "result_sha256": _sha256_bytes(result_bytes),
        "outcome_sha256": _sha256_bytes(outcome_bytes),
        "exit_code": exit_code,
        "coverage_complete": coverage_complete,
        "covered_paths": covered_paths,
        "covered_hunks": covered_hunks,
        "findings": findings,
        "verification": {"status": ver_status, "decisions_sha256": _canonical_sha256([]), "unresolved_blocking": unresolved},
        "verdict": verdict,
        "obligations": obligations,
        "publication_status": "not_requested",
        "effect_certainty": "none",
        "recovery_state": "none",
    }
    res_path = _write_json(work_dir / f"{review_id}-result-envelope.json", res_env)
    if review_bin is not None:
        val_res = _run_cmd([review_bin, "envelope", "result", "--input", str(res_path), "--request", str(req_path)], timeout=30)
        if val_res.returncode != 0:
            raise RuntimeError(f"review-sensei envelope result failed: {val_res.stderr or val_res.stdout}")
    return {
        "review_id": review_id,
        **({"llm_route": route_evidence(review_route, "review")} if review_route else {}),
        **({"s2_upstream_status": relay_observation} if relay_observation is not None else {}),
        "mode": mode,
        "verdict": verdict,
        "exit_code": exit_code,
        "unresolved_blocking": unresolved,
        "blocking_feedback": blocking_feedback,
        "feedback_paths": feedback_paths,
        "feedback_coverage": feedback_coverage(blocking_feedback),
        "covered_paths": covered_paths,
        "covered_hunks": covered_hunks,
        "request_sha256": res_env["request_sha256"],
        "result_envelope": res_env,
        "cs_receipt_bytes": _canonical_bytes(res_env),
        "result_bytes": result_bytes,
        "outcome_bytes": outcome_bytes,
    }


# ---------------------------------------------------------------------------
# Independent Docker Builds from git archive <COMMIT> + Playwright Edit/Restart
# ---------------------------------------------------------------------------

def _build_oci_from_commit(repo: Path, commit: str, out_dir: Path, tag_prefix: str) -> tuple[Path, str, Path, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx_dir = out_dir / "ctx"
    if ctx_dir.exists():
        shutil.rmtree(ctx_dir)
    ctx_dir.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", commit], env=child_environment(), capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(ctx_dir)], env=child_environment(), input=archive, check=True)
    app_tag = f"{tag_prefix}-app:pilot106"
    ds_tag = f"{tag_prefix}-ds:pilot106"
    app_tar = out_dir / "app.tar"
    ds_tar = out_dir / "ds.tar"
    subprocess.run(["docker", "build", "-f", str(ctx_dir / "Dockerfile.app"), "-t", app_tag, str(ctx_dir)], env=child_environment(), check=True, capture_output=True, text=True)
    subprocess.run(["docker", "build", "-f", str(ctx_dir / "Dockerfile.datastore"), "-t", ds_tag, str(ctx_dir)], env=child_environment(), check=True, capture_output=True, text=True)
    subprocess.run(["docker", "save", "-o", str(app_tar), app_tag], env=child_environment(), check=True, capture_output=True, text=True)
    subprocess.run(["docker", "save", "-o", str(ds_tar), ds_tag], env=child_environment(), check=True, capture_output=True, text=True)
    subprocess.run(["docker", "rmi", "-f", app_tag, ds_tag], env=child_environment(), check=False, capture_output=True, text=True)
    shutil.rmtree(ctx_dir, ignore_errors=True)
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
    recipe_sha = _sha256_bytes(_git(repo, "show", f"{commit}:Dockerfile.app", binary=True))
    materials_sha = _sha256_bytes(f"{commit}:{tree_sha}:{archive_sha256}".encode("utf-8"))
    attestation = {
        "producer": "pilot106-docker-builder/1",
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
    rec_proc = _run_cmd([code_bin, "--state-dir", str(state_dir), "build-receipt", "--action", "record", "--request", str(req_p), "--json"], timeout=60)
    if rec_proc.returncode != 0:
        raise RuntimeError(f"build-receipt record failed for {operation_id}: {rec_proc.stderr or rec_proc.stdout}")
    rec_data = json.loads(rec_proc.stdout)["data"]
    receipt = rec_data["receipt"]
    obs = {
        "observed_artifact_sha256": _sha256_file(archive_path),
        "output_kind": "oci-image-archive",
        "digest_algorithm": "sha256",
        "digest_scope": "archive",
    }
    exp = {k: receipt[k] for k in (
        "plan_sha256", "revision", "scope", "stage", "repository", "base_commit", "commit",
        "tree", "diff_sha256", "recipe_sha256", "materials_sha256", "builder_id", "builder_profile",
        "platform", "output_kind", "digest_algorithm", "digest_scope", "output_sha256",
    )}
    ver_proc = _run_cmd([
        code_bin, "build-receipt", "--action", "verify",
        "--receipt", str(_write_json(work_dir / f"br-{operation_id}-rcpt.json", receipt)),
        "--observation", str(_write_json(work_dir / f"br-{operation_id}-obs.json", obs)),
        "--expected", str(_write_json(work_dir / f"br-{operation_id}-exp.json", exp)),
        "--attestation", str(_write_json(work_dir / f"br-{operation_id}-att.json", attestation)),
        "--json",
    ], timeout=60)
    if ver_proc.returncode != 0:
        raise RuntimeError(f"build-receipt verify failed for {operation_id}: {ver_proc.stderr or ver_proc.stdout}")
    ver = json.loads(ver_proc.stdout)["data"]
    if not (ver.get("artifact_match") is True and ver.get("lineage_status") == "verified" and ver.get("source_qualified") is True):
        raise RuntimeError(f"build-receipt verify failed for {operation_id}: {ver}")
    return {"receipt": receipt, "verification": ver}


def _run_docker_playwright_edit_restart(
    *,
    label: str,
    stage: str,
    mode: str,
    app_tar: Path,
    app_sha: str,
    ds_tar: Path,
    ds_sha: str,
    work_dir: Path,
) -> dict[str, Any]:
    """Run real DockerEngine + ContainerLifecycleController + Playwright Chromium edit & restart journey."""
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    from qasensei_v2.profiles.container_service import ContainerLifecycleController, DockerEngine  # type: ignore[import-not-found]

    case_dir = work_dir / f"qa-{label}"
    caps_dir = case_dir / "captures"
    caps_dir.mkdir(parents=True, exist_ok=True)
    journal_path = str(case_dir / "container-journal.json")
    engine = DockerEngine()
    ctrl = ContainerLifecycleController(engine, journal_path=journal_path)
    deadline = time.monotonic() + 240.0
    handle = None
    captures: list[str] = []
    checks: dict[str, bool] = {}
    detail = ""
    cleanup_status = "unresolved"
    ds_id = None
    app_id_before = None
    app_id_after = None

    try:
        handle = ctrl.start_service(
            run_id=f"p106-{label}-{uuid.uuid4().hex[:6]}",
            operation_id=f"op-p106-{label}",
            subject_digest=app_sha,
            scope="release" if stage == "post_merge" else "integrated_feature",
            image_digest=app_sha,
            platform=QUALIFICATION_PLATFORM,
            deadline_monotonic=deadline,
            fixture_config={
                "mode": mode,
                "archive_path": str(app_tar),
                "datastore_archive_path": str(ds_tar),
                "datastore_image_digest": ds_sha,
            },
        )
        ds_id = handle.get("datastore_instance_id")
        app_id_before = handle.get("app_instance_id")
        origin = handle["origin"]

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                ctx1 = browser.new_context()
                page = ctx1.new_page()
                page.goto(f"{origin}/notes", wait_until="networkidle")
                # Create Note 1
                page.fill("[data-testid='title-input']", "Pilot Note")
                page.fill("[data-testid='note-input']", INITIAL_NOTE_TEXT)
                page.click("[data-testid='save-button']")
                page.wait_for_selector("[data-testid='confirmation']")
                nid1 = page.locator("[data-testid='note-id']").inner_text().strip()
                # Create unrelated Note 2
                page.fill("[data-testid='title-input']", "Other Note")
                page.fill("[data-testid='note-input']", UNRELATED_NOTE_TEXT)
                page.click("[data-testid='save-button']")
                page.wait_for_selector("[data-testid='confirmation']")
                nid2 = page.locator("[data-testid='note-id']").inner_text().strip()
                p1 = caps_dir / f"{label}-created.png"
                page.screenshot(path=str(p1))
                captures.append(p1.name)
                checks["created_two_notes"] = bool(nid1 and nid2 and nid1 != nid2)

                # Open Note 1 -> malformed edit must return 400 + error banner + no overwrite
                page.goto(f"{origin}/notes/{nid1}", wait_until="networkidle")
                created_at_orig = page.locator("[data-testid='created-at']").inner_text().strip()
                updated_at_orig = page.locator("[data-testid='updated-at']").inner_text().strip()
                page.fill("[data-testid='edit-input']", "   ")
                with page.expect_response(lambda r: f"/notes/{nid1}" in r.url and r.request.method == "POST") as resp_info:
                    page.click("[data-testid='edit-save-button']")
                bad_status = resp_info.value.status
                has_err = page.locator("[data-testid='error-banner']").count() > 0
                unchanged_text = page.locator("[data-testid='note-text']").inner_text().strip() == INITIAL_NOTE_TEXT
                checks["malformed_edit_rejected"] = bool(bad_status == 400 and has_err and unchanged_text)

                # Valid edit -> Saved confirmation + exact text + immutable created_at + changed updated_at
                page.fill("[data-testid='edit-input']", EDITED_NOTE_TEXT)
                page.click("[data-testid='edit-save-button']")
                page.wait_for_selector("[data-testid='confirmation']")
                conf_text = page.locator("[data-testid='confirmation']").inner_text().strip()
                edited_text_now = page.locator("[data-testid='note-text']").inner_text().strip()
                created_at_after = page.locator("[data-testid='created-at']").inner_text().strip()
                updated_at_after = page.locator("[data-testid='updated-at']").inner_text().strip()
                checks["valid_edit_confirmed"] = bool(
                    "Saved" in conf_text
                    and edited_text_now == EDITED_NOTE_TEXT
                    and created_at_after == created_at_orig
                    and updated_at_after != updated_at_orig
                )
                p2 = caps_dir / f"{label}-edited.png"
                page.screenshot(path=str(p2))
                captures.append(p2.name)
                ctx1.close()

                # Physically replace app container while datastore & persistent volume stay live!
                handle = ctrl.replace_service(handle, deadline_monotonic=deadline)
                app_id_after = handle.get("app_instance_id")
                checks["app_replaced_same_datastore"] = bool(
                    app_id_after and app_id_after != app_id_before and handle.get("datastore_instance_id") == ds_id
                )

                # Brand-new clean Playwright context verifies persistence after restart!
                origin2 = handle["origin"]
                ctx2 = browser.new_context()
                page2 = ctx2.new_page()
                resp = page2.goto(f"{origin2}/notes/{nid1}", wait_until="networkidle")
                if resp is not None and resp.status == 200:
                    got_id = page2.locator("[data-testid='note-id']").inner_text().strip()
                    got_text = page2.locator("[data-testid='note-text']").inner_text().strip()
                    got_created = page2.locator("[data-testid='created-at']").inner_text().strip()
                    got_updated = page2.locator("[data-testid='updated-at']").inner_text().strip()
                    checks["restart_persists_edit_and_timestamps"] = bool(
                        got_id == nid1
                        and got_text == EDITED_NOTE_TEXT
                        and got_created == created_at_orig
                        and got_updated == updated_at_after
                    )
                else:
                    checks["restart_persists_edit_and_timestamps"] = False
                resp2 = page2.goto(f"{origin2}/notes/{nid2}", wait_until="networkidle")
                checks["restart_preserves_unrelated_note"] = bool(
                    resp2 is not None
                    and resp2.status == 200
                    and page2.locator("[data-testid='note-text']").inner_text().strip() == UNRELATED_NOTE_TEXT
                )
                p3 = caps_dir / f"{label}-after-restart.png"
                page2.screenshot(path=str(p3))
                captures.append(p3.name)
                ctx2.close()
            finally:
                browser.close()
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
    finally:
        if handle is not None:
            td_res = ctrl.teardown(handle, deadline_monotonic=time.monotonic() + 60.0)
            cleanup_status = str(td_res.get("cleanup_status") or td_res.get("status") or "clean")
            if cleanup_status == "resolved":
                cleanup_status = "clean"

    all_passed = bool(checks) and all(checks.values()) and not detail
    return {
        "label": label,
        "stage": stage,
        "verdict": "passed" if all_passed else "failed",
        "cleanup_status": cleanup_status,
        "checks": checks,
        "captures": captures,
        "datastore_instance_id": ds_id,
        "app_instance_id_before": app_id_before,
        "app_instance_id_after": app_id_after,
        "detail": detail,
    }


def _run_offline_http_edit_restart(repo: Path, commit: str, label: str, stage: str, *, is_memory: bool) -> dict[str, Any]:
    """Local restart verification against a git-archived commit (used ONLY in --offline-dry-run)."""
    script = r"""
import json, os, shutil, subprocess, sys, tempfile, threading, urllib.error, urllib.parse, urllib.request
repo, commit, init_txt, edit_txt, other_txt, is_mem_arg = sys.argv[1:7]
commit_is_mem = (is_mem_arg == "1")
with tempfile.TemporaryDirectory() as td:
    ctx = os.path.join(td, "ctx")
    data = os.path.join(td, "data")
    os.makedirs(ctx); os.makedirs(data)
    raw = subprocess.run(["git", "-C", repo, "archive", commit], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", ctx], input=raw, check=True)
    sys.path.insert(0, ctx)
    from src.storage.server import create_server as create_ds
    from src.service.app import create_server as create_app
    ds = create_ds("127.0.0.1", 0, data_dir=data)
    ds_url = f"http://127.0.0.1:{ds.server_address[1]}"
    threading.Thread(target=ds.serve_forever, daemon=True).start()
    def start_app():
        s = create_app("127.0.0.1", 0, datastore_url=ds_url, mode="memory" if commit_is_mem else "durable")
        threading.Thread(target=s.serve_forever, daemon=True).start()
        return s, f"http://127.0.0.1:{s.server_address[1]}"
    app1, u1 = start_app()
    def post_json(base, path, payload):
        req = urllib.request.Request(base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r: return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read().decode())
    def get_json(base, path):
        try:
            with urllib.request.urlopen(base + path, timeout=5) as r: return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read().decode())
    checks = {}
    try:
        st1, n1 = post_json(u1, "/notes", {"title": "N1", "text": init_txt})
        st2, n2 = post_json(u1, "/notes", {"title": "N2", "text": other_txt})
        checks["created_two_notes"] = (st1 == 201 and st2 == 201 and n1["id"] != n2["id"])
        sb, _ = post_json(u1, f"/notes/{n1['id']}", {"text": "   "})
        _, after_b = get_json(u1, f"/api/notes/{n1['id']}")
        checks["malformed_edit_rejected"] = (sb == 400 and after_b.get("text") == init_txt)
        so, u_n1 = post_json(u1, f"/notes/{n1['id']}", {"text": edit_txt})
        checks["valid_edit_confirmed"] = (so == 200 and u_n1["text"] == edit_txt and u_n1["created_at"] == n1["created_at"] and u_n1["updated_at"] != n1["updated_at"])
        app1.shutdown(); app1.server_close()
        app2, u2 = start_app()
        try:
            s_r1, r1 = get_json(u2, f"/api/notes/{n1['id']}")
            s_r2, r2 = get_json(u2, f"/api/notes/{n2['id']}")
            checks["restart_persists_edit_and_timestamps"] = (s_r1 == 200 and r1.get("text") == edit_txt and r1.get("created_at") == n1["created_at"] and r1.get("updated_at") == u_n1.get("updated_at"))
            checks["restart_preserves_unrelated_note"] = (s_r2 == 200 and r2.get("text") == other_txt)
        finally:
            app2.shutdown(); app2.server_close()
    finally:
        ds.shutdown(); ds.server_close()
    print(json.dumps(checks))
"""
    proc = _run_cmd(
        [sys.executable, "-c", script, str(repo), commit, INITIAL_NOTE_TEXT, EDITED_NOTE_TEXT, UNRELATED_NOTE_TEXT, "1" if is_memory else "0"],
        timeout=90,
    )
    if proc.returncode != 0:
        return {"label": label, "stage": stage, "verdict": "failed", "cleanup_status": "clean", "checks": {}, "captures": [], "detail": proc.stderr.strip()}
    checks = json.loads(proc.stdout.strip())
    return {
        "label": label,
        "stage": stage,
        "verdict": "passed" if all(checks.values()) else "failed",
        "cleanup_status": "clean",
        "checks": checks,
        "captures": ["offline-dry-run-no-png"],
        "detail": "",
    }


# ---------------------------------------------------------------------------
# Manager Plan, Journal, Delivery Ledger (#120) & 4 Negative Controls
# ---------------------------------------------------------------------------

def _build_manager_plan(req_base: dict[str, Any], *, repo: Path, base_commit: str, oracle_sha: str, work_dir: Path, manager_cmd: list[str]) -> dict[str, Any]:
    req = dict(req_base)
    req["repository"] = str(repo.resolve())
    req["base_commit"] = base_commit
    req["oracle_sha256"] = oracle_sha
    req_path = _write_json(work_dir / "pilot-request-pinned.json", req)

    from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
    profiles_path = _write_json(work_dir / "trusted-profiles.json", KNOWN_INITIATIVE_PROFILES)

    iv_proc = _run_cmd([
        *manager_cmd, "initiative", "plan",
        "--input", str(req_path),
        "--trusted-profiles", str(profiles_path),
        "--json",
    ], timeout=30)
    iv_doc = json.loads(iv_proc.stdout)
    mapping = (iv_doc.get("data") or {}).get("interview")
    if not isinstance(mapping, dict):
        raise RuntimeError(f"manager initiative plan interview template missing: {iv_proc.stderr or iv_proc.stdout}")
    mapping["design_rationale"] = "Separate durable SQLite (stdlib sqlite3 WAL) storage (S1) from HTTP/HTML service edit flow (S2), verified end-to-end across restart."
    mapping["trade_off"] = "Stdlib sqlite3 WAL persistence avoids external database dependencies while providing atomic durability and real restart semantics."
    mapping["integration_check"] = "Replace app container while datastore volume persists; fresh browser verifies edited note, timestamps, and unrelated note."
    mapping["release_check"] = "Independently build and verify landed artifact B_landed from git archive."
    specs = [
        ("C-store", "S1", "store.json", [], ["src/storage/"], "Durable storage rejects malformed input and persists edits with immutable created_at."),
        ("C-edit", "S2", "service-edit.json", ["R1"], ["src/service/", "src/browser/"], "Browser edit flow confirms Saved, handles malformed input visibly, preserves unrelated notes."),
        ("C-restart", "S3", "restart-proof.json", ["R2"], ["src/service/"], "App container replacement preserves edited note and timestamps in clean browser context."),
    ]
    for row, (cid, _sid, out_name, deps, wps, chk) in zip(mapping["requirements"], specs):
        row["observable_outcome"] = f"{cid}: {chk}"
        row["responsibility"] = f"Deliver {cid} within approved paths."
        row["output_name"] = out_name
        row["depends_on"] = deps
        row["write_paths"] = wps
        row["independent_check"] = chk
    map_path = _write_json(work_dir / "pilot-mapping.json", mapping)

    plan_proc = _run_cmd([
        *manager_cmd, "initiative", "plan",
        "--input", str(req_path),
        "--mapping", str(map_path),
        "--trusted-profiles", str(profiles_path),
        "--json",
    ], timeout=30)
    if plan_proc.returncode != 0:
        raise RuntimeError(f"manager initiative plan failed: {plan_proc.stderr or plan_proc.stdout}")
    plan_data = json.loads(plan_proc.stdout)["data"]
    plan = plan_data["plan"]
    if plan["approvals"] != {"behavior": None, "implementation": None, "baseline": None, "child_approvals": {}}:
        raise RuntimeError("Planning must grant zero approvals")
    return plan


def _run_manager_journal_and_controls(
    *,
    plan: dict[str, Any],
    commits: dict[str, str],
    trees: dict[str, str],
    qa_matrix: dict[str, dict[str, Any]],
    reviews: dict[str, dict[str, Any]],
    build_receipts: dict[str, Any],
    work_dir: Path,
) -> dict[str, Any]:
    from manager_sensei.core import sha
    from manager_sensei.initiative_exec import advance_initiative, record_initiative_receipt
    from manager_sensei.initiative_plan import derive_story_native_plan
    from manager_sensei.initiative_gate import evaluate_initiative_gate
    from manager_sensei.initiative_schema import KNOWN_INITIATIVE_PROFILES
    from manager_sensei.initiative_store import InitiativeJournal

    repo_id = plan["source"]["repository"]
    base = commits["O"]
    cand_b = commits["B"]
    tree_b = trees["B"]
    cand_land = commits["B_landed"]
    tree_land = trees["B_landed"]
    all_reviews_approved = all(r["verdict"] == "approved" for r in reviews.values())

    def _gate_blockers(gate: dict[str, Any], scope_id: str) -> list[str]:
        for sc in gate.get("scopes") or []:
            if isinstance(sc, dict) and sc.get("scope_id") == scope_id:
                return list(sc.get("blockers") or [])
        return list(gate.get("blockers") or [])

    def _populate(db_path: Path, *, mode: str = "clean") -> tuple[InitiativeJournal, str, int]:
        j = InitiativeJournal(db_path, create=True)
        try:
            adm = j.admit(plan, "cmd-admit", expected_seq=0, trusted_profiles=KNOWN_INITIATIVE_PROFILES)
            eff = adm["effective_plan_digest"]
            adv_b = advance_initiative(j, command_id="cmd-b-adv", expected_seq=1, handoff_id="H-base", step="baseline")
            rec_b = record_initiative_receipt(
                j, command_id="cmd-b-rec", expected_seq=adv_b["seq"], handoff_id="H-base",
                receipt={
                    "schema": "sensei.manager.initiative.receipt/1.0",
                    "handoff_id": "H-base",
                    "role": "qa",
                    "purpose": "qualify_route",
                    "obligation_id": "OB-baseline",
                    "gate_stage": "baseline",
                    "outcome": "passed",  # Baseline witness successfully reproduced O failure.
                    "artifacts": [{"kind": "native_receipt", "sha256": sha(qa_matrix["O"]), "bytes": 64}],
                },
            )
            seq = rec_b["seq"]
            bsha = rec_b["receipt_sha256"]
            seq = j.approve("cmd-app-base", seq, "baseline", "auth:base:1", plan["decision_owner"], eff, baseline_digest=bsha)["seq"]
            for kind in ("behavior", "implementation"):
                seq = j.approve(f"cmd-app-{kind}", seq, kind, f"auth:{kind}:1", plan["decision_owner"], eff, baseline_digest=bsha, allow_deterministic_derivation=True)["seq"]

            story_commit = {"S1": commits["A"], "S2": commits["B"], "S3": commits["B"]}
            story_tree = {"S1": trees["A"], "S2": trees["B"], "S3": trees["B"]}
            story_base = {"S1": base, "S2": commits["A"], "S3": commits["B"]}
            for s in plan["stories"]:
                sid = s["story_id"]
                s_base = story_base[sid]
                derived = derive_story_native_plan(plan, sid, s_base)
                for ckind, dkey in (
                    ("child_behavior", "child_behavior_digest"),
                    ("child_implementation", "child_implementation_digest"),
                ):
                    target_dig = derived.get(dkey) or derived["child_behavior_digest"]
                    seq = j.approve(
                        f"cmd-app-{sid}-{ckind}", seq, ckind, f"auth:{sid}:{ckind}:1",
                        plan["decision_owner"], target_dig,
                        story_id=sid, resolved_base_commit=s_base, scope=f"story:{sid}",
                    )["seq"]
                active_rev = int(j.db.execute("SELECT active_revision FROM initiative_meta WHERE id=1").fetchone()[0])
                adv_s = advance_initiative(j, command_id=f"adv-{sid}", expected_seq=seq, handoff_id=f"H-{sid}", step="story", story_id=sid, resolved_base_commit=s_base)
                seq = record_initiative_receipt(
                    j, command_id=f"rec-{sid}", expected_seq=adv_s["seq"], handoff_id=f"H-{sid}",
                    receipt={
                        "schema": "sensei.manager.initiative.receipt/1.0",
                        "handoff_id": f"H-{sid}",
                        "role": "code",
                        "purpose": "propose_patch",
                        "story_id": sid,
                        "plan_revision": active_rev,
                        "effective_plan_digest": eff,
                        "subject": {"repository": repo_id, "base_commit": s_base, "story_id": sid, "tree": story_tree[sid]},
                        "candidate_commit": story_commit[sid],
                        "changed_paths": list(s["write_paths"]),
                        "outcome": "passed",
                        "artifacts": [{"kind": "native_receipt", "sha256": sha({"sid": sid, "c": story_commit[sid]}), "bytes": 64}],
                    },
                )["seq"]

            active_rev = int(j.db.execute("SELECT active_revision FROM initiative_meta WHERE id=1").fetchone()[0])
            for ob in plan["obligations"]:
                oid = ob["obligation_id"]
                role = ob["role"]
                stage = ob["gate_stage"]
                if mode == "missing_qa" and role == "qa" and stage == "integration":
                    continue
                is_release = (stage == "release")
                owning_scope = ob.get("owning_scope")
                if not is_release and owning_scope in story_commit:
                    target_c = story_commit[owning_scope]
                    target_t = story_tree[owning_scope]
                    target_base = story_base[owning_scope]
                else:
                    target_c = cand_land if is_release else cand_b
                    target_t = tree_land if is_release else tree_b
                    target_base = base
                if mode == "swapped_commit" and oid == "OB-S2-qa":
                    target_c = commits["B_bad"]
                    target_t = trees["B_bad"]
                if mode == "unapproved_review" and role == "review":
                    outcome = "failed"
                elif role == "qa":
                    qa_case = qa_matrix["B_landed"] if is_release else qa_matrix["B"]
                    outcome = "passed" if qa_case["verdict"] == "passed" else "failed"
                elif role == "review":
                    outcome = "passed" if all_reviews_approved else "failed"
                else:
                    outcome = "passed"
                adv = advance_initiative(j, command_id=f"adv-{oid}", expected_seq=seq, handoff_id=f"H-{oid}", step="obligation", obligation_id=oid, resolved_base_commit=target_base)
                rcpt: dict[str, Any] = {
                    "schema": "sensei.manager.initiative.receipt/1.0",
                    "handoff_id": f"H-{oid}",
                    "role": "code" if (mode == "self_claim_for_qa" and role == "qa") else role,
                    "purpose": ob["purpose"],
                    "obligation_id": oid,
                    "gate_stage": stage,
                    "plan_revision": active_rev,
                    "effective_plan_digest": eff,
                    "subject": {"repository": repo_id, "base_commit": target_base, "tree": target_t},
                    "candidate_commit": target_c,
                    "outcome": outcome,
                    "artifacts": [{"kind": "native_receipt", "sha256": sha({"oid": oid, "c": target_c, "o": outcome}), "bytes": 64}],
                }
                if is_release:
                    land_br = build_receipts.get("landed") or {}
                    qa_land = qa_matrix["B_landed"]
                    land_sha = land_br.get("app_archive_sha256") or sha({"commit": cand_land, "stage": "release"})
                    land_op = land_br.get("operation_id") or "p106-dryrun-landed"
                    rep_kind = "oci-image-archive" if land_br.get("app_archive_sha256") else "offline-dry-run-archive"
                    builder_id = "local-docker-engine" if land_br.get("app_archive_sha256") else "offline-dry-run"
                    rcpt["landing_receipt"] = {
                        "source_commit": cand_b,
                        "b_landed": cand_land,
                        "tree": tree_land,
                    }
                    rcpt["build_receipt"] = {
                        "source_commit": cand_land,
                        "tree": tree_land,
                        "recipe": "Dockerfile.app",
                        "material_inputs": {"base_commit": base, "source_commit": cand_land, "tree": tree_land},
                        "builder": builder_id,
                        "platform": QUALIFICATION_PLATFORM,
                        "operation_id": land_op,
                        "stage": "release",
                        "output_sha256": land_sha,
                        "representation": rep_kind,
                        "digest_scope": "archive",
                        "provenance_verified": True,
                    }
                    rcpt["qa_observation"] = {
                        "observed_artifact_sha256": land_sha,
                        "representation": rep_kind,
                        "digest_scope": "archive",
                        "behavioral_outcome": "passed" if qa_land["verdict"] == "passed" else "failed",
                        "instance_id": qa_land.get("app_instance_id_after") or "offline-app-landed",
                        "datastore_id": qa_land.get("datastore_instance_id") or "offline-ds-landed",
                    }
                elif oid == "OB-integrated":
                    pre_br = build_receipts.get("pre_merge") or {}
                    pre_sha = pre_br.get("app_archive_sha256") or sha({"commit": cand_b, "stage": "pre_merge"})
                    pre_op = pre_br.get("operation_id") or "p106-dryrun-pre-merge"
                    rcpt["build_receipt"] = {
                        "source_commit": cand_b,
                        "tree": tree_b,
                        "recipe": "Dockerfile.app",
                        "material_inputs": {"base_commit": base, "source_commit": cand_b, "tree": tree_b},
                        "builder": "local-docker-engine" if pre_br.get("app_archive_sha256") else "offline-dry-run",
                        "platform": QUALIFICATION_PLATFORM,
                        "operation_id": pre_op,
                        "stage": "pre_merge",
                        "output_sha256": pre_sha,
                        "representation": "oci-image-archive" if pre_br.get("app_archive_sha256") else "offline-dry-run-archive",
                        "digest_scope": "archive",
                        "provenance_verified": True,
                    }
                if mode == "self_claim_for_qa" and role == "qa":
                    rcpt["producer_claim_only"] = True
                seq = record_initiative_receipt(j, command_id=f"rec-{oid}", expected_seq=adv["seq"], handoff_id=f"H-{oid}", receipt=rcpt)["seq"]
            return j, eff, seq
        except Exception:
            j.close()
            raise

    mgr_dir = work_dir / "manager-journal"
    mgr_dir.mkdir(parents=True, exist_ok=True)
    j_main, eff_main, _ = _populate(mgr_dir / "initiative.sqlite", mode="clean")
    try:
        gate_pre, _ = evaluate_initiative_gate(j_main, scope="pre-merge")
        gate_init, _ = evaluate_initiative_gate(j_main, scope="initiative")
        # Idempotent resume check (re-evaluate without any new mutations).
        gate_resume, _ = evaluate_initiative_gate(j_main, scope="initiative")
    finally:
        j_main.close()

    neg_controls: dict[str, Any] = {}
    for neg_mode in ("missing_qa", "swapped_commit", "self_claim_for_qa", "unapproved_review"):
        neg_dir = mgr_dir / f"neg-{neg_mode}"
        neg_dir.mkdir(parents=True, exist_ok=True)
        try:
            jn, _, _ = _populate(neg_dir / "initiative.sqlite", mode=neg_mode)
            try:
                gn, _ = evaluate_initiative_gate(jn, scope="initiative")
                neg_controls[neg_mode] = {
                    "blocked": gn["decision"] != "passed",
                    "decision": gn["decision"],
                    "blockers": _gate_blockers(gn, "initiative"),
                }
            finally:
                jn.close()
        except Exception as exc:
            # Explicit refusal during receipt recording also blocks forgery.
            neg_controls[neg_mode] = {
                "blocked": True,
                "decision": "refused",
                "blockers": [str(exc)],
            }

    init_ledger_sha = (gate_init.get("delivery_ledger") or {}).get("ledger_sha256")
    resume_ledger_sha = (gate_resume.get("delivery_ledger") or {}).get("ledger_sha256")
    return {
        "effective_plan_digest": eff_main,
        "pre_merge_decision": gate_pre["decision"],
        "initiative_decision": gate_init["decision"],
        "initiative_blockers": _gate_blockers(gate_init, "initiative"),
        "delivery_ledger_schema": (gate_init.get("delivery_ledger") or {}).get("schema"),
        "ledger_sha256": init_ledger_sha,
        "resume_identical_ledger": bool(
            isinstance(init_ledger_sha, str)
            and init_ledger_sha
            and isinstance(resume_ledger_sha, str)
            and resume_ledger_sha
            and resume_ledger_sha == init_ledger_sha
        ),
        "delivery_authorized": gate_init.get("delivery_authorized", False),
        "negative_controls": neg_controls,
        "all_negative_controls_blocked": all(v["blocked"] for v in neg_controls.values()),
        "journal_path": str(mgr_dir / "initiative.sqlite"),
    }


def _check_live_prerequisites() -> tuple[bool, list[str], dict[str, Any]]:
    missing: list[str] = []
    details: dict[str, Any] = {}
    for tool in ("manager-sensei", "code-sensei", "qa-sensei", "review-sensei", "docker"):
        found = shutil.which(tool)
        details[tool] = bool(found)
        if not found:
            missing.append(f"missing_cli:{tool}")
    qa_bin = shutil.which("qa-sensei")
    if qa_bin:
        proc = _run_cmd([qa_bin, "capabilities", "--profiles", "--json"], timeout=30)
        if proc.returncode == 0:
            caps = json.loads(proc.stdout)
            profs = {p["id"]: p for p in caps.get("profiles") or [] if isinstance(p, dict)}
            for pid in ("container-service/1", "browser-journey/1"):
                p = profs.get(pid) or {}
                details[pid] = {
                    "installed": bool(p.get("installed")),
                    "qualified": bool(p.get("qualified")),
                    "available": bool(p.get("available")),
                    "missing_prerequisites": list(p.get("missing_prerequisites") or []),
                }
                if not (p.get("installed") and p.get("qualified") and p.get("available") and not p.get("missing_prerequisites")):
                    missing.append(f"unqualified_qa_profile:{pid}")
        else:
            missing.append("qa_capabilities_failed")
    return not missing, missing, details


def run_pilot(
    *, live: bool, work_dir: Path | None, max_provider_calls: int, manager_cmd: list[str] | None = None,
    max_story_rounds: int = 4, max_integrated_reworks: int = 2,
    max_coder_request_bytes: int | None = None,
    allow_feedback_batches: bool = False,
) -> tuple[dict[str, Any], int]:
    t_wall = time.monotonic()
    if live:
        ok_pre, missing, pre_details = _check_live_prerequisites()
        if not ok_pre:
            return redact_report({
                "schema": "sensei.manager.pilot-106-report/1.0",
                "pilot_status": "held_missing_external_prerequisites",
                "mode": "live",
                "recorded_at": _now_iso(),
                "delivery_authorized": False,
                "fabricated_passes": 0,
                "missing_prerequisites": missing,
                "preflight": pre_details,
            }), 3

    mgr_cmd = manager_cmd or ([shutil.which("manager-sensei")] if shutil.which("manager-sensei") else [sys.executable, "-m", "manager_sensei"])
    code_bin = shutil.which("code-sensei") if live else None
    review_bin = shutil.which("review-sensei") if live else None
    try:
        run = LiveRehearsal("pilot106", REPO_ROOT) if live else None
    except Refusal as exc:
        return {
            "schema": "sensei.manager.pilot-106-report/1.0",
            "pilot_status": "held_invalid_live_route", "mode": "live", "recorded_at": _now_iso(),
            "delivery_authorized": False, "fabricated_passes": 0,
            "error": {"code": exc.code, "message": "Live route admission failed."},
            "metrics": {"provider_calls": 0, "max_provider_calls": max_provider_calls},
        }, 3
    routes = run.plan.routes if run else None
    coder = run.coder if run else None
    review = run.review if run else None
    redact = run.redact if run else redact_report
    model_profile = {
        "provider": routes.coder.provider, "model": routes.coder.model,
        "tool_profile": "pilot-106-editor/1", "route_mode": "live_provider",
    } if routes else None
    budget = ProviderBudget(max_calls=max_provider_calls, max_request_bytes=max_coder_request_bytes,
                            allow_feedback_batches=allow_feedback_batches)
    if routes:
        budget.configure(routes.coder, routes.review, story_rounds=max_story_rounds,
                         integrated_reworks=max_integrated_reworks)
    owned = tempfile.TemporaryDirectory(prefix="ms-pilot-106-") if work_dir is None else None
    root = Path(owned.name) if owned is not None else Path(work_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)

    try:
        if live:
            # Check both story rounds and the combined review before seeding.
            budget.reserve_story(later_stories=1)
        req_base = json.loads((HERE / "pilot_request.json").read_text(encoding="utf-8"))
        oracle_bytes = (HERE / "expected_oracle.json").read_text(encoding="utf-8")
        oracle_sha = _sha256_bytes(oracle_bytes.encode("utf-8"))
        policy_sha = _sha256_bytes(b"pilot-106-policy-v1")

        # 1. Seed disposable Git repo O.
        repo = root / "disposable-repo"
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init", "-b", "main")
        _write_repo_file(repo, "Dockerfile.app", DOCKERFILE_APP)
        _write_repo_file(repo, "Dockerfile.datastore", DOCKERFILE_DATASTORE)
        _write_repo_file(repo, "src/__init__.py", "")
        _write_repo_file(repo, "src/storage/__init__.py", "")
        _write_repo_file(repo, "src/storage/store.py", BASELINE_STORE_PY)
        _write_repo_file(repo, "src/storage/server.py", BASELINE_SERVER_PY)
        _write_repo_file(repo, "src/service/__init__.py", "")
        _write_repo_file(repo, "src/service/app.py", BASELINE_APP_PY)
        _write_repo_file(repo, "src/browser/__init__.py", "")
        _write_repo_file(repo, "src/browser/ui.py", TARGET_UI_PY)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "O: baseline memory-backed notes app")
        commits: dict[str, str] = {"O": _git(repo, "rev-parse", "HEAD")}
        trees: dict[str, str] = {"O": _git(repo, "rev-parse", "HEAD^{tree}")}

        # 2. Manager planning (zero approvals, zero planning-triggered dispatch).
        plan = _build_manager_plan(req_base, repo=repo, base_commit=commits["O"], oracle_sha=oracle_sha, work_dir=root / "plan", manager_cmd=mgr_cmd)

        # 3. Baseline witness O (must fail cleanly!).
        if live:
            app_o, app_o_sha, ds_o, ds_o_sha = _build_oci_from_commit(repo, commits["O"], root / "oci-O", f"p106o-{uuid.uuid4().hex[:6]}")
            qa_o = _run_docker_playwright_edit_restart(label="O", stage="baseline", mode="memory", app_tar=app_o, app_sha=app_o_sha, ds_tar=ds_o, ds_sha=ds_o_sha, work_dir=root / "qa")
        else:
            qa_o = _run_offline_http_edit_restart(repo, commits["O"], "O", "baseline", is_memory=True)
        if qa_o["verdict"] != "failed" or qa_o["cleanup_status"] != "clean":
            raise RuntimeError(f"Baseline witness O did not fail cleanly: {qa_o}")

        # 4. Bounded multi-story Code + Review loop (S1: O->A, S2: A->B).
        code_state = root / "code-state"
        stories_out: dict[str, Any] = {}
        reviews_out: dict[str, Any] = {}
        prev_commit = commits["O"]
        story_specs = [
            ("S1", ["src/storage/store.py"], _run_dev_check_s1, "C-store", "chk-s1-storage"),
            ("S2", ["src/service/app.py"], _run_dev_check_s2, "C-edit", "chk-s2-service"),
        ]
        for sid, allowed_paths, check_fn, criterion, check_id in story_specs:
            review_feedback: list[str] | None = None
            integrity_status = "offline_dry_run" if not live else "unverified"
            integrity_digest: str | None = None
            frozen_sha256: str | None = None
            final_rev: dict[str, Any] | None = None
            final_commit = prev_commit
            final_tree = ""
            attempts_meta: list[dict[str, Any]] = []
            prev_round_files: dict[str, str] | None = None
            max_rounds = max_story_rounds if live else 1
            for round_idx in range(1, max_rounds + 1):
                if live:
                    budget.reserve_story(later_stories=int(sid == "S1"))
                if round_idx > 1:
                    prev_round_files = {p: (repo / p).read_text(encoding="utf-8") for p in allowed_paths if (repo / p).is_file()}
                    _git(repo, "reset", "--hard", prev_commit)
                    _git(repo, "clean", "-fd")
                if live:
                    assert code_bin is not None
                    op_key = f"op-p106-{sid}-r{round_idx}-{uuid.uuid4().hex[:8]}"
                    run_id = str(uuid.uuid4())
                    adm = _run_cmd([code_bin, "--state-dir", str(code_state), "requirement-handoff", "admit", "--request", str(_write_json(root / f"{sid}-r{round_idx}-admit.json", {
                        "run_id": run_id,
                        "operation_key": op_key,
                        "workflow_id": "wf-pilot-106-notes-edit-restart",
                        "story_id": sid,
                        "story_revision": round_idx,
                        "task_id": f"task-{sid}",
                        "handoff_id": f"H-{sid}-r{round_idx}",
                        "repository": str(repo.resolve()),
                        "base_commit": prev_commit,
                        "allowed_paths": allowed_paths,
                        "criteria": [criterion],
                        "permitted_effects": ["write_allowed_paths", "local_test"],
                        "developer_checks": [check_id],
                        "policy_sha256": policy_sha,
                        "authority_refs": ["auth:behavior:pilot106", "auth:impl:pilot106"],
                        "model_profile": model_profile,
                        "limits": {"max_submissions": 1},
                        "evidence_mode": "actual",
                    })), "--json"], timeout=60)
                    if adm.returncode != 0:
                        raise RuntimeError(f"code-sensei admit failed for {sid} r{round_idx}: {adm.stderr or adm.stdout}")

                files, code_mode, llm_meta = _implement_story(
                    story_id=sid, repo=repo, allowed_paths=allowed_paths, live_llm=live,
                    coder=coder, budget=budget, review_feedback=review_feedback, round_idx=round_idx,
                    current_files_override=prev_round_files,
                )
                attempts_meta.extend(llm_meta)
                for rel, src in files.items():
                    _write_repo_file(repo, rel, src)
                chk_ok, chk_out = check_fn(repo)
                if not chk_ok:
                    if live and round_idx < max_rounds and coder.route.max_retries != 0:
                        previous_feedback = review_feedback or []
                        review_feedback = [*previous_feedback, f"Developer check {check_id} failed: {chk_out}"]
                        continue
                    raise RuntimeError(f"Developer check {check_id} failed for {sid}: {chk_out}")

                _git(repo, "add", *allowed_paths)
                _git(repo, "commit", "-m", f"{sid} r{round_idx}: {criterion} ({code_mode})")
                curr_commit = _git(repo, "rev-parse", "HEAD")
                curr_tree = _git(repo, "rev-parse", f"{curr_commit}^{{tree}}")
                diff_bytes = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", prev_commit, curr_commit, "--", binary=True)
                diff_sha = _sha256_bytes(diff_bytes)

                if live:
                    assert code_bin is not None
                    frz = _run_cmd([code_bin, "--state-dir", str(code_state), "requirement-handoff", "freeze", "--request", str(_write_json(root / f"{sid}-r{round_idx}-freeze.json", {
                        "run_id": run_id,
                        "operation_key": op_key,
                        "commit": curr_commit,
                        "proposal_sha256": _sha256_bytes(f"proposal:{run_id}:{curr_commit}".encode()),
                        "model_profile": model_profile,
                        "developer_check_results": [{"check_id": check_id, "passed": True, "evidence_sha256": _sha256_bytes(chk_out.encode()), "run_id": run_id, "commit": curr_commit, "tree": curr_tree}],
                    })), "--json"], timeout=60)
                    if frz.returncode != 0:
                        raise RuntimeError(f"code-sensei freeze failed for {sid} r{round_idx}: {frz.stderr or frz.stdout}")
                    frozen = json.loads(frz.stdout)["data"]

                    # #135 delivery integrity reconciliation for this story commit.
                    rec_proc = _run_cmd([
                        code_bin, "--state-dir", str(code_state), "delivery-integrity", "reconcile",
                        "--operation-key", f"int-{sid}-r{round_idx}",
                        "--repository", str(repo.resolve()),
                        "--contract", str(_write_json(root / f"{sid}-r{round_idx}-contract.json", {
                            "schema": "sensei.code.delivery-contract/1.0",
                            "contract_id": f"pilot106-{sid}-contract",
                            "role": "code",
                            "permitted_write_scope": allowed_paths,
                            "permitted_effects": ["modify", "create"],
                            "permitted_runner_outputs": [],
                            "intended_outcome_ids": [criterion],
                            "required_checks": [{"check_id": check_id, "kind": "behavioral", "mandatory": True, "phase": "candidate", "outcome_ids": [criterion]}],
                            "required_operations": [{"operation_id": "op-candidate-commit", "kind": "git_commit"}],
                            "admitted_methods": [],
                        })),
                        "--candidate", str(_write_json(root / f"{sid}-r{round_idx}-cand.json", {
                            "repository_id": req_base["repository"],
                            "base_commit": prev_commit,
                            "commit": curr_commit,
                            "tree": curr_tree,
                            "diff_sha256": diff_sha,
                        })),
                        "--observed-operations", str(_write_json(root / f"{sid}-r{round_idx}-ops.json", [{
                            "operation_id": "op-candidate-commit",
                            "kind": "git_commit",
                            "status": "observed",
                            "observed_by": "pilot-106-runner/v1",
                            "commit": curr_commit,
                            "tree": curr_tree,
                        }])),
                        "--observed-checks", str(_write_json(root / f"{sid}-r{round_idx}-chks.json", [{
                            "check_id": check_id,
                            "status": "pass",
                            "observed_by": "pilot-106-runner/v1",
                            "commit": curr_commit,
                            "tree": curr_tree,
                            "phase": "candidate",
                            "kind": "behavioral",
                            "outcome_ids": [criterion],
                            "exit_code": 0,
                            "evidence_digest": _sha256_bytes(chk_out.encode()),
                        }])),
                        "--claims", str(_write_json(root / f"{sid}-r{round_idx}-claims.json", {
                            "claimed_changed_paths": [p for p in _git(repo, "diff", "--name-only", prev_commit, curr_commit).splitlines() if p],
                            "claimed_completed_outcomes": [criterion],
                            "claimed_checks_passed": [check_id],
                            "claimed_done": True,
                            "summary_prose": f"Implemented {sid}.",
                        })),
                        "--json",
                    ], timeout=60)
                    if rec_proc.returncode != 0:
                        raise RuntimeError(f"delivery-integrity reconcile failed for {sid}: {rec_proc.stderr or rec_proc.stdout}")
                    rec_data = json.loads(rec_proc.stdout)["data"]
                    integrity_status = str(rec_data.get("status") or "")
                    integrity_digest = rec_data.get("digest")
                    frozen_sha256 = frozen["frozen_sha256"]
                    if integrity_status != "verified_pass":
                        raise RuntimeError(f"delivery-integrity reconcile did not pass for {sid}: {rec_data}")

                rev = _run_review(
                    review_bin=review_bin, repo=repo, base_sha=prev_commit, head_sha=curr_commit,
                    diff_sha256=diff_sha, policy_sha256=policy_sha, work_dir=root / "reviews",
                    review_id=f"R-{sid}-r{round_idx}" if round_idx > 1 else f"R-{sid}",
                    live_llm=live, review=review, budget=budget,
                )
                final_rev, final_commit, final_tree = rev, curr_commit, curr_tree
                if rev["verdict"] == "approved" and rev["exit_code"] == 0:
                    break
                if rev["verdict"] == "changes_requested" and rev.get("blocking_feedback") and round_idx < max_rounds:
                    review_feedback = rev["blocking_feedback"]
                    continue
                break

            assert final_rev is not None
            if live:
                require_approved_review(final_rev)
            reviews_out[f"R-{sid}"] = {k: v for k, v in final_rev.items() if not k.endswith("_bytes")}
            story_verified = bool(
                (integrity_status == "verified_pass" if live else True)
                and final_rev["verdict"] == "approved"
                and final_rev["exit_code"] == 0
            )
            stories_out[sid] = {
                "commit": final_commit,
                "tree": final_tree,
                "frozen_sha256": frozen_sha256,
                "integrity_status": integrity_status,
                "integrity_digest": integrity_digest,
                "review_verdict": final_rev["verdict"],
                "verified": story_verified,
                "llm_attempts": attempts_meta,
            }
            label = "A" if sid == "S1" else "B"
            commits[label] = final_commit
            trees[label] = final_tree
            prev_commit = final_commit

        # 5. Full integrated review R-int-OB (O -> B, settlement_target: null).
        ob_diff_sha = _sha256_bytes(_git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", commits["O"], commits["B"], "--", binary=True))
        rev_int = _run_review(
            review_bin=review_bin, repo=repo, base_sha=commits["O"], head_sha=commits["B"],
            diff_sha256=ob_diff_sha, policy_sha256=policy_sha, work_dir=root / "reviews",
            review_id="R-int-OB", live_llm=live, review=review, budget=budget,
        )
        def _read_commit_files(commit_sha: str, rel_paths: list[str]) -> dict[str, str]:
            return {p: _git(repo, "show", f"{commit_sha}:{p}") for p in rel_paths}

        def _run_rework_story(
            *,
            rw_sid: str,
            rw_paths: list[str],
            rw_check_fn: Any,
            rw_criterion: str,
            rw_check_id: str,
            rw_base: str,
            rw_override: dict[str, str],
            rw_feedback: list[str] | None,
            rw_tag: str,
            rw_rev_num: int,
        ) -> tuple[str, str, dict[str, Any], str, list[dict[str, Any]]]:
            assert code_bin is not None
            rw_op_key = f"op-p106-{rw_sid}-{rw_tag}-{uuid.uuid4().hex[:8]}"
            rw_run_id = str(uuid.uuid4())
            rw_adm = _run_cmd([code_bin, "--state-dir", str(code_state), "requirement-handoff", "admit", "--request", str(_write_json(root / f"{rw_sid}-{rw_tag}-admit.json", {
                "run_id": rw_run_id,
                "operation_key": rw_op_key,
                "workflow_id": "wf-pilot-106-notes-edit-restart",
                "story_id": rw_sid,
                "story_revision": rw_rev_num,
                "task_id": f"task-{rw_sid}",
                "handoff_id": f"H-{rw_sid}-{rw_tag}",
                "repository": str(repo.resolve()),
                "base_commit": rw_base,
                "allowed_paths": rw_paths,
                "criteria": [rw_criterion],
                "permitted_effects": ["write_allowed_paths", "local_test"],
                "developer_checks": [rw_check_id],
                "policy_sha256": policy_sha,
                "authority_refs": ["auth:behavior:pilot106", "auth:impl:pilot106"],
                "model_profile": model_profile,
                "limits": {"max_submissions": 1},
                "evidence_mode": "actual",
            })), "--json"], timeout=60)
            if rw_adm.returncode != 0:
                raise RuntimeError(f"code-sensei admit failed for {rw_sid} {rw_tag}: {rw_adm.stderr or rw_adm.stdout}")

            if rw_feedback:
                budget.reserve_story(later_stories=int(rw_sid == "S1"),
                                     later_coders=int(rw_sid == "S1" and bool(s2_fb)))
                rw_files, rw_code_mode, rw_llm_meta = _implement_story(
                    story_id=rw_sid, repo=repo, allowed_paths=rw_paths, live_llm=True,
                    coder=coder, budget=budget, review_feedback=rw_feedback, round_idx=rw_rev_num,
                    current_files_override=rw_override,
                )
            else:
                rw_files, rw_code_mode, rw_llm_meta = dict(rw_override), "rebased_story", []
            _git(repo, "checkout", "--detach", rw_base)
            for rel, src in rw_files.items():
                _write_repo_file(repo, rel, src)
            rw_chk_ok, rw_chk_out = rw_check_fn(repo)
            if not rw_chk_ok:
                raise RuntimeError(f"Developer check {rw_check_id} failed for {rw_sid} {rw_tag}: {rw_chk_out}")
            _git(repo, "add", *rw_paths)
            _git(repo, "commit", "-m", f"{rw_sid} {rw_tag}: {rw_criterion} ({rw_code_mode})")
            rw_commit = _git(repo, "rev-parse", "HEAD")
            rw_tree = _git(repo, "rev-parse", f"{rw_commit}^{{tree}}")
            rw_diff_bytes = _git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", rw_base, rw_commit, "--", binary=True)
            rw_diff_sha = _sha256_bytes(rw_diff_bytes)

            rw_frz = _run_cmd([code_bin, "--state-dir", str(code_state), "requirement-handoff", "freeze", "--request", str(_write_json(root / f"{rw_sid}-{rw_tag}-freeze.json", {
                "run_id": rw_run_id,
                "operation_key": rw_op_key,
                "commit": rw_commit,
                "proposal_sha256": _sha256_bytes(f"proposal:{rw_run_id}:{rw_commit}".encode()),
                "model_profile": model_profile,
                "developer_check_results": [{"check_id": rw_check_id, "passed": True, "evidence_sha256": _sha256_bytes(rw_chk_out.encode()), "run_id": rw_run_id, "commit": rw_commit, "tree": rw_tree}],
            })), "--json"], timeout=60)
            if rw_frz.returncode != 0:
                raise RuntimeError(f"code-sensei freeze failed for {rw_sid} {rw_tag}: {rw_frz.stderr or rw_frz.stdout}")
            rw_frozen = json.loads(rw_frz.stdout)["data"]

            rw_rec = _run_cmd([
                code_bin, "--state-dir", str(code_state), "delivery-integrity", "reconcile",
                "--operation-key", f"int-{rw_sid}-{rw_tag}",
                "--repository", str(repo.resolve()),
                "--contract", str(_write_json(root / f"{rw_sid}-{rw_tag}-contract.json", {
                    "schema": "sensei.code.delivery-contract/1.0",
                    "contract_id": f"pilot106-{rw_sid}-contract",
                    "role": "code",
                    "permitted_write_scope": rw_paths,
                    "permitted_effects": ["modify", "create"],
                    "permitted_runner_outputs": [],
                    "intended_outcome_ids": [rw_criterion],
                    "required_checks": [{"check_id": rw_check_id, "kind": "behavioral", "mandatory": True, "phase": "candidate", "outcome_ids": [rw_criterion]}],
                    "required_operations": [{"operation_id": "op-candidate-commit", "kind": "git_commit"}],
                    "admitted_methods": [],
                })),
                "--candidate", str(_write_json(root / f"{rw_sid}-{rw_tag}-cand.json", {
                    "repository_id": req_base["repository"],
                    "base_commit": rw_base,
                    "commit": rw_commit,
                    "tree": rw_tree,
                    "diff_sha256": rw_diff_sha,
                })),
                "--observed-operations", str(_write_json(root / f"{rw_sid}-{rw_tag}-ops.json", [{
                    "operation_id": "op-candidate-commit",
                    "kind": "git_commit",
                    "status": "observed",
                    "observed_by": "pilot-106-runner/v1",
                    "commit": rw_commit,
                    "tree": rw_tree,
                }])),
                "--observed-checks", str(_write_json(root / f"{rw_sid}-{rw_tag}-chks.json", [{
                    "check_id": rw_check_id,
                    "status": "pass",
                    "observed_by": "pilot-106-runner/v1",
                    "commit": rw_commit,
                    "tree": rw_tree,
                    "phase": "candidate",
                    "kind": "behavioral",
                    "outcome_ids": [rw_criterion],
                    "exit_code": 0,
                    "evidence_digest": _sha256_bytes(rw_chk_out.encode()),
                }])),
                "--claims", str(_write_json(root / f"{rw_sid}-{rw_tag}-claims.json", {
                    "claimed_changed_paths": [p for p in _git(repo, "diff", "--name-only", rw_base, rw_commit).splitlines() if p],
                    "claimed_completed_outcomes": [rw_criterion],
                    "claimed_checks_passed": [rw_check_id],
                    "claimed_done": True,
                    "summary_prose": f"Implemented {rw_sid} {rw_tag}.",
                })),
                "--json",
            ], timeout=60)
            if rw_rec.returncode != 0:
                raise RuntimeError(f"delivery-integrity reconcile failed for {rw_sid} {rw_tag}: {rw_rec.stderr or rw_rec.stdout}")
            rw_rec_data = json.loads(rw_rec.stdout)["data"]
            rw_int_status = str(rw_rec_data.get("status") or "")
            rw_int_digest = rw_rec_data.get("digest")
            if rw_int_status != "verified_pass":
                raise RuntimeError(f"delivery-integrity reconcile did not pass for {rw_sid} {rw_tag}: {rw_rec_data}")

            rw_rev = _run_review(
                review_bin=review_bin, repo=repo, base_sha=rw_base, head_sha=rw_commit,
                diff_sha256=rw_diff_sha, policy_sha256=policy_sha, work_dir=root / "reviews",
                review_id=f"R-{rw_sid}-{rw_tag}", live_llm=True, review=review, budget=budget,
            )
            require_approved_review(rw_rev)
            rw_verified = bool(
                rw_int_status == "verified_pass"
                and rw_rev["verdict"] == "approved"
                and rw_rev["exit_code"] == 0
            )
            return rw_commit, rw_tree, rw_rev, {
                "frozen_sha256": rw_frozen["frozen_sha256"],
                "integrity_status": rw_int_status,
                "integrity_digest": rw_int_digest,
                "verified": rw_verified,
            }, rw_llm_meta

        # Every integrated rework must cover all blocking paths and repeat the combined Review.
        s1_paths = ["src/storage/store.py"]
        s2_paths = ["src/service/app.py"]
        for rw_round in range(1, max_integrated_reworks + 1):
            if not (live and rev_int["verdict"] == "changes_requested" and rev_int.get("blocking_feedback")):
                break
            routed_feedback = list(zip(rev_int["feedback_paths"], rev_int["blocking_feedback"], strict=True))
            if any(path not in s1_paths + s2_paths for path, _ in routed_feedback):
                break  # Hold the integrated review rather than forwarding an unowned finding.
            s1_fb = [body for path, body in routed_feedback if path in s1_paths]
            s2_fb = [body for path, body in routed_feedback if path in s2_paths]
            cur_s1 = _read_commit_files(commits["B"], s1_paths)
            cur_s2 = _read_commit_files(commits["B"], s2_paths)
            if s1_fb:
                a_c, a_t, a_rev, a_info, a_meta = _run_rework_story(
                    rw_sid="S1", rw_paths=s1_paths, rw_check_fn=_run_dev_check_s1,
                    rw_criterion="C-store", rw_check_id="chk-s1-storage",
                    rw_base=commits["O"], rw_override=cur_s1, rw_feedback=s1_fb,
                    rw_tag=f"int-r{rw_round}", rw_rev_num=90 + rw_round,
                )
                commits["A"], trees["A"] = a_c, a_t
                stories_out["S1"] = {
                    "commit": a_c, "tree": a_t, **a_info, "review_verdict": a_rev["verdict"],
                    "llm_attempts": [*stories_out["S1"]["llm_attempts"], *a_meta], "integrated_rework": True,
                }
                reviews_out["R-S1"] = {k: v for k, v in a_rev.items() if not k.endswith("_bytes")}
                b_c, b_t, b_rev, b_info, b_meta = _run_rework_story(
                    rw_sid="S2", rw_paths=s2_paths, rw_check_fn=_run_dev_check_s2,
                    rw_criterion="C-edit", rw_check_id="chk-s2-service",
                    rw_base=commits["A"], rw_override=cur_s2, rw_feedback=s2_fb or None,
                    rw_tag=f"int-r{rw_round}", rw_rev_num=90 + rw_round,
                )
                commits["B"], trees["B"] = b_c, b_t
                stories_out["S2"] = {
                    "commit": b_c, "tree": b_t, **b_info, "review_verdict": b_rev["verdict"],
                    "llm_attempts": [*stories_out["S2"]["llm_attempts"], *b_meta], "integrated_rework": True,
                }
                reviews_out["R-S2"] = {k: v for k, v in b_rev.items() if not k.endswith("_bytes")}
            else:
                b_c, b_t, b_rev, b_info, b_meta = _run_rework_story(
                    rw_sid="S2", rw_paths=s2_paths, rw_check_fn=_run_dev_check_s2,
                    rw_criterion="C-edit", rw_check_id="chk-s2-service",
                    rw_base=commits["A"], rw_override=cur_s2, rw_feedback=s2_fb,
                    rw_tag=f"int-r{rw_round}", rw_rev_num=90 + rw_round,
                )
                commits["B"], trees["B"] = b_c, b_t
                stories_out["S2"] = {
                    "commit": b_c, "tree": b_t, **b_info, "review_verdict": b_rev["verdict"],
                    "llm_attempts": [*stories_out["S2"]["llm_attempts"], *b_meta], "integrated_rework": True,
                }
                reviews_out["R-S2"] = {k: v for k, v in b_rev.items() if not k.endswith("_bytes")}
            ob_diff_sha = _sha256_bytes(_git(repo, "diff", "--no-ext-diff", "--no-textconv", "--binary", commits["O"], commits["B"], "--", binary=True))
            rev_int = _run_review(
                review_bin=review_bin, repo=repo, base_sha=commits["O"], head_sha=commits["B"],
                diff_sha256=ob_diff_sha, policy_sha256=policy_sha, work_dir=root / "reviews",
                review_id=f"R-int-OB-r{rw_round + 1}", live_llm=True, review=review, budget=budget,
            )

        reviews_out["R-int-OB"] = {**{k: v for k, v in rev_int.items() if not k.endswith("_bytes")}, "settlement_target": None}
        if live and (
            rev_int["exit_code"] != 0
            or rev_int["verdict"] != "approved"
            or not all(s["verified"] for s in stories_out.values())
        ):
            reviews_summary = {
                k: {
                    "review_id": v.get("review_id"),
                    "verdict": v.get("verdict"),
                    "exit_code": v.get("exit_code"),
                    "unresolved_blocking": v.get("unresolved_blocking"),
                    "blocking_feedback": list(v.get("blocking_feedback") or []),
                    "feedback_coverage": v.get("feedback_coverage"),
                    **({"s2_upstream_status": v["s2_upstream_status"]} if "s2_upstream_status" in v else {}),
                }
                for k, v in reviews_out.items()
            }
            return redact({
                "schema": "sensei.manager.pilot-106-report/1.0",
                "mode": "live",
                "pilot_status": "failed_error",
                "recorded_at": _now_iso(),
                "delivery_authorized": False,
                "fabricated_passes": 0,
                "error": (
                    f"Refusing to build B_landed: R-int-OB verdict={rev_int['verdict']} "
                    f"exit_code={rev_int['exit_code']} "
                    f"stories={ {k: {'verified': v['verified'], 'integrity': v['integrity_status'], 'review': v['review_verdict']} for k, v in stories_out.items()} }"
                ),
                "reviews_summary": reviews_summary,
                "metrics": {
                    **budget.metrics(coder.attempts if coder else []),
                    "wall_seconds": round(time.monotonic() - t_wall, 3),
                },
            }), 1

        # 6. Independent landing commit B_landed (identical tree to B) + fault control B_bad.
        b_landed = _git(repo, "commit-tree", trees["B"], "-p", commits["B"], "-m", f"B_landed for {commits['B']}")
        commits["B_landed"] = b_landed
        trees["B_landed"] = _git(repo, "rev-parse", f"{b_landed}^{{tree}}")

        _git(repo, "checkout", "--detach", commits["B"])
        _write_repo_file(repo, "src/service/app.py", FAULT_BAD_APP_PY)
        _git(repo, "add", "src/service/app.py")
        _git(repo, "commit", "-m", "B_bad: fault control caching edits in memory only")
        commits["B_bad"] = _git(repo, "rev-parse", "HEAD")
        trees["B_bad"] = _git(repo, "rev-parse", "HEAD^{tree}")

        # 7. Independent builds directly from git archive of B, B_bad, and B_landed.
        build_receipts: dict[str, Any] = {}
        if live:
            assert code_bin is not None
            app_b, app_b_sha, ds_b, ds_b_sha = _build_oci_from_commit(repo, commits["B"], root / "oci-B", f"p106b-{uuid.uuid4().hex[:6]}")
            br_pre = _record_and_verify_build_receipt(
                code_bin=code_bin, state_dir=code_state, work_dir=root / "builds",
                operation_id="p106-build-pre-merge", stage="pre_merge", repo=repo,
                base_commit=commits["O"], commit=commits["B"], archive_path=app_b, archive_sha256=app_b_sha,
                plan_sha256=_canonical_sha256(plan), evidence_mode="actual",
            )
            qa_b = _run_docker_playwright_edit_restart(label="B", stage="pre_merge", mode="durable", app_tar=app_b, app_sha=app_b_sha, ds_tar=ds_b, ds_sha=ds_b_sha, work_dir=root / "qa")

            app_bad, app_bad_sha, ds_bad, ds_bad_sha = _build_oci_from_commit(repo, commits["B_bad"], root / "oci-B-bad", f"p106bad-{uuid.uuid4().hex[:6]}")
            qa_bad = _run_docker_playwright_edit_restart(label="B_bad", stage="pre_merge", mode="durable", app_tar=app_bad, app_sha=app_bad_sha, ds_tar=ds_bad, ds_sha=ds_bad_sha, work_dir=root / "qa")

            app_l, app_l_sha, ds_l, ds_l_sha = _build_oci_from_commit(repo, commits["B_landed"], root / "oci-B-landed", f"p106l-{uuid.uuid4().hex[:6]}")
            br_land = _record_and_verify_build_receipt(
                code_bin=code_bin, state_dir=code_state, work_dir=root / "builds",
                operation_id="p106-build-landed", stage="landed", repo=repo,
                base_commit=commits["O"], commit=commits["B_landed"], archive_path=app_l, archive_sha256=app_l_sha,
                plan_sha256=_canonical_sha256(plan), evidence_mode="actual",
            )
            qa_land = _run_docker_playwright_edit_restart(label="B_landed", stage="post_merge", mode="durable", app_tar=app_l, app_sha=app_l_sha, ds_tar=ds_l, ds_sha=ds_l_sha, work_dir=root / "qa")
            build_receipts = {
                "pre_merge": {"receipt_id": br_pre["receipt"]["receipt_id"], "operation_id": br_pre["receipt"]["operation_id"], "lineage_status": br_pre["verification"]["lineage_status"], "app_archive_sha256": app_b_sha},
                "landed": {"receipt_id": br_land["receipt"]["receipt_id"], "operation_id": br_land["receipt"]["operation_id"], "lineage_status": br_land["verification"]["lineage_status"], "app_archive_sha256": app_l_sha},
                "distinct_identities": br_pre["receipt"]["receipt_id"] != br_land["receipt"]["receipt_id"],
                "built_from_git_archive": True,
            }
        else:
            qa_b = _run_offline_http_edit_restart(repo, commits["B"], "B", "pre_merge", is_memory=False)
            qa_bad = _run_offline_http_edit_restart(repo, commits["B_bad"], "B_bad", "pre_merge", is_memory=False)
            qa_land = _run_offline_http_edit_restart(repo, commits["B_landed"], "B_landed", "post_merge", is_memory=False)
            build_receipts = {"mode": "offline_dry_run", "distinct_identities": True, "built_from_git_archive": True}

        qa_matrix = {"O": qa_o, "B": qa_b, "B_bad": qa_bad, "B_landed": qa_land}

        # 8. Manager journal, #120 delivery_ledger, 4 negative controls, repo deletion & offline readback.
        manager_gate = _run_manager_journal_and_controls(
            plan=plan, commits=commits, trees=trees, qa_matrix=qa_matrix, reviews=reviews_out,
            build_receipts=build_receipts, work_dir=root,
        )
        shutil.rmtree(repo, ignore_errors=True)
        from manager_sensei.initiative_gate import evaluate_initiative_gate
        from manager_sensei.initiative_store import InitiativeJournal
        j_rb = InitiativeJournal(Path(manager_gate["journal_path"]), create=False)
        try:
            offline_rb, _ = evaluate_initiative_gate(j_rb, scope="initiative")
        finally:
            j_rb.close()
        offline_readback_ok = (offline_rb["decision"] == manager_gate["initiative_decision"]) and (not repo.exists())

        qa_ok = (
            qa_o["verdict"] == "failed" and qa_o["cleanup_status"] == "clean"
            and qa_b["verdict"] == "passed" and qa_b["cleanup_status"] == "clean"
            and qa_bad["verdict"] == "failed" and qa_bad["cleanup_status"] == "clean"
            and qa_land["verdict"] == "passed" and qa_land["cleanup_status"] == "clean"
        )
        all_reviews_approved = all(r["verdict"] == "approved" for r in reviews_out.values())
        all_stories_verified = all(s["verified"] for s in stories_out.values())
        gate_passed = (manager_gate["pre_merge_decision"] == "passed" and manager_gate["initiative_decision"] == "passed")
        passed = bool(
            qa_ok and all_reviews_approved and all_stories_verified
            and gate_passed and manager_gate["all_negative_controls_blocked"]
            and manager_gate["resume_identical_ledger"] and offline_readback_ok
        )
        report = {
            "schema": "sensei.manager.pilot-106-report/1.0",
            "mode": "live" if live else "offline_dry_run",
            "pilot_status": "passed" if passed else "completed_with_findings",
            "recorded_at": _now_iso(),
            "delivery_authorized": False,
            "fabricated_passes": 0,
            "owned_settle_boundary": (
                "code-sensei 9e7f11b4 requires pinned review-sensei==0.9.5 owned verifier for "
                "requirement-handoff settle; pilot-106 verifies live review-sensei 0.9.11 alongside "
                "code-sensei admit, freeze, delivery-integrity reconcile (verified_pass), and "
                "build-receipt record/verify."
            ),
            "oracle_sha256": oracle_sha,
            "inventory": {
                "manager_version": _pkg_version("manager-sensei"),
                "code_version": _pkg_version("code-sensei"),
                "review_version": _pkg_version("review-sensei"),
                "qa_version": _pkg_version("qa-sensei"),
                "playwright_version": _pkg_version("playwright"),
                "python_version": platform.python_version(),
                "platform": f"{platform.system().lower()}/{platform.machine().lower()}",
                "commits": commits,
                "trees": trees,
            },
            **({"llm_routes": {"code": route_evidence(routes.coder, "manager"),
                               "review": route_evidence(routes.review, "review")}} if routes else {}),
            **(run.receipt() if run else {}),
            **({"coder_invocations": coder.attempts} if coder else {}),
            "stories": stories_out,
            "reviews": reviews_out,
            "build_receipts": build_receipts,
            "qa_matrix": qa_matrix,
            "manager_gate": {k: v for k, v in manager_gate.items() if k != "journal_path"},
            "offline_readback_ok": offline_readback_ok,
            "cleanup": {"disposable_repo_deleted": not repo.exists(), "status": "resolved"},
            "metrics": {
                **budget.metrics(coder.attempts if coder else []),
                "wall_seconds": round(time.monotonic() - t_wall, 3),
                "qa_ok": qa_ok,
                "all_reviews_approved": all_reviews_approved,
                "all_stories_verified": all_stories_verified,
                "manager_gate_passed": gate_passed,
                "all_negative_controls_blocked": manager_gate["all_negative_controls_blocked"],
            },
        }
        return redact(report), (0 if passed else 1)
    except Exception as exc:
        return redact({
            "schema": "sensei.manager.pilot-106-report/1.0",
            "mode": "live" if live else "offline_dry_run",
            "pilot_status": "held" if isinstance(exc, Refusal) else "failed_error",
            "recorded_at": _now_iso(),
            "delivery_authorized": False,
            "fabricated_passes": 0,
            "error": f"{type(exc).__name__}: {exc}",
            **({"error_code": exc.code} if isinstance(exc, Refusal) else {}),
            **budget.hold_details(),
            **(run.receipt() if run else {}),
            **({"coder_invocations": coder.attempts} if coder else {}),
            "metrics": {**budget.metrics(coder.attempts if coder else []), "wall_seconds": round(time.monotonic() - t_wall, 3)},
        }), (3 if isinstance(exc, Refusal) else 1)
    finally:
        if owned is not None:
            owned.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-story four-CLI live pilot harness for ManagerSensei #106.")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--live", action="store_true", help="Run full live Docker + Playwright + four-CLI pilot.")
    mode_group.add_argument("--offline-dry-run", action="store_true", help="Run deterministic offline verification (0 LLM calls, no Docker/Playwright).")
    parser.add_argument("--max-provider-calls", type=int, default=DEFAULT_MAX_PROVIDER_CALLS)
    parser.add_argument("--max-story-rounds", type=int, default=4, help="Maximum rounds per story, including the first.")
    parser.add_argument("--max-integrated-reworks", type=int, default=2, help="Additional integrated repair rounds.")
    parser.add_argument("--max-coder-request-bytes", type=int, help="Local limit on the serialized coder request.")
    parser.add_argument("--allow-feedback-batches", action="store_true",
                        help="Allow whole-finding continuation within the existing attempt and call ceilings.")
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    live = args.live
    if args.max_story_rounds < 1 or args.max_integrated_reworks < 0:
        parser.error("Story rounds must be positive and integrated reworks nonnegative")
    if args.max_provider_calls < 1 or (args.max_coder_request_bytes is not None and args.max_coder_request_bytes < 1):
        parser.error("Call and byte limits must be positive")
    report, rc = run_pilot(
        live=live, work_dir=args.work_dir, max_provider_calls=args.max_provider_calls,
        max_coder_request_bytes=args.max_coder_request_bytes,
        allow_feedback_batches=args.allow_feedback_batches, max_story_rounds=args.max_story_rounds,
        max_integrated_reworks=args.max_integrated_reworks,
    )
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
