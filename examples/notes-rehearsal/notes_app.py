#!/usr/bin/env python3
"""Standalone notes application and deterministic rehearsal Git repo builder.

Pure Python 3.11+ standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import signal
import socketserver
import sqlite3
import subprocess
import sys
import threading
import urllib.parse
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol, runtime_checkable


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _note_digest(note_id: str, text: str) -> str:
    return hashlib.sha256(f"{note_id}\x00{text}".encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@runtime_checkable
class NoteStore(Protocol):
    datastore_id: str

    def save(self, text: str, note_id: str | None = None) -> str: ...
    def get(self, note_id: str) -> str | None: ...
    def list_notes(self) -> list[dict[str, str]]: ...
    def integrity_digest(self, note_id: str) -> str | None: ...
    def close(self) -> None: ...


class MemoryNoteStore:
    def __init__(self, datastore_id: str = "memory") -> None:
        self.datastore_id = datastore_id
        self._lock = threading.Lock()
        self._notes: dict[str, str] = {}

    def save(self, text: str, note_id: str | None = None) -> str:
        with self._lock:
            nid = note_id or f"note-{uuid.uuid4().hex[:12]}"
            self._notes[nid] = text
            return nid

    def get(self, note_id: str) -> str | None:
        with self._lock:
            return self._notes.get(note_id)

    def list_notes(self) -> list[dict[str, str]]:
        with self._lock:
            return [{"note_id": k, "text": v} for k, v in self._notes.items()]

    def integrity_digest(self, note_id: str) -> str | None:
        with self._lock:
            text = self._notes.get(note_id)
            return None if text is None else _note_digest(note_id, text)

    def close(self) -> None:
        return None


class SqliteNoteStore:
    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS notes ("
            "note_id TEXT PRIMARY KEY, text TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('datastore_id', ?)",
            (f"sqlite-{uuid.uuid4().hex}",),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'datastore_id'"
        ).fetchone()
        self.datastore_id: str = str(row[0])

    def save(self, text: str, note_id: str | None = None) -> str:
        with self._lock:
            nid = note_id or f"note-{uuid.uuid4().hex[:12]}"
            self._conn.execute(
                "INSERT INTO notes (note_id, text, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(note_id) DO UPDATE SET text=excluded.text, created_at=excluded.created_at",
                (nid, text, _utc_now_iso()),
            )
            self._conn.commit()
            return nid

    def get(self, note_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT text FROM notes WHERE note_id = ?", (note_id,)
            ).fetchone()
            return None if row is None else str(row[0])

    def list_notes(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT note_id, text FROM notes ORDER BY rowid ASC"
            ).fetchall()
            return [{"note_id": str(r[0]), "text": str(r[1])} for r in rows]

    def integrity_digest(self, note_id: str) -> str | None:
        text = self.get(note_id)
        return None if text is None else _note_digest(note_id, text)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _render_html(title: str, body: str) -> bytes:
    doc = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title></head><body>{body}</body></html>"
    )
    return doc.encode("utf-8")


def _make_handler(
    store: NoteStore,
    mode: str,
    instance_id: str,
    artifact_sha256: str,
) -> type[BaseHTTPRequestHandler]:
    class NotesHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            sys.stderr.write(f"http {format % args}\n")
            sys.stderr.flush()

        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            raw = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, status: int, title: str, body: str) -> None:
            raw = _render_html(title, body)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_post_fields(self) -> tuple[str | None, str | None, str | None]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                return None, None, "invalid Content-Length"
            if length < 0 or length > 1024 * 1024:
                return None, None, "payload size out of range"
            body = self.rfile.read(length) if length else b""
            ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if ctype == "application/json":
                try:
                    data = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None, None, "invalid JSON"
                if not isinstance(data, dict):
                    return None, None, "JSON object required"
                text = data.get("text")
                note_id = data.get("note_id")
                if not isinstance(text, str) or text == "":
                    return None, None, "text is required"
                if note_id is not None and (not isinstance(note_id, str) or note_id == ""):
                    return None, None, "note_id must be a non-empty string"
                return text, note_id, None
            parsed = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
            text_vals = parsed.get("text", [])
            id_vals = parsed.get("note_id", [])
            text = text_vals[0] if text_vals else ""
            note_id = id_vals[0] if id_vals and id_vals[0] != "" else None
            if text == "":
                return None, None, "text is required"
            return text, note_id, None

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "instance_id": instance_id,
                        "pid": os.getpid(),
                        "mode": mode,
                        "datastore_id": store.datastore_id,
                        "artifact_sha256": artifact_sha256,
                    },
                )
                return
            if path == "/":
                items = "".join(
                    f"<li><a href='/notes/{urllib.parse.quote(n['note_id'], safe='')}'>"
                    f"{html.escape(n['note_id'])}</a>: {html.escape(n['text'])}</li>"
                    for n in store.list_notes()
                )
                form = (
                    "<h1>Notes</h1>"
                    "<form method='post' action='/notes'>"
                    "<input name='note_id' placeholder='note id (optional)'>"
                    "<textarea name='text' required></textarea>"
                    "<button type='submit'>Save</button></form>"
                    f"<ul>{items}</ul>"
                )
                self._send_html(HTTPStatus.OK, "Notes", form)
                return
            if path.startswith("/api/notes/"):
                note_id = urllib.parse.unquote(path[len("/api/notes/"):])
                text = store.get(note_id)
                if text is None or not note_id:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"error": "not_found", "message": "Note not found"},
                    )
                    return
                self._send_json(HTTPStatus.OK, {"note_id": note_id, "text": text})
                return
            if path.startswith("/notes/"):
                note_id = urllib.parse.unquote(path[len("/notes/"):])
                text = store.get(note_id)
                if text is None or not note_id:
                    self._send_html(HTTPStatus.NOT_FOUND, "Not Found", "<h1>Note not found</h1>")
                    return
                body = (
                    f"<h1>Note</h1><p data-note-id='{html.escape(note_id, quote=True)}'>"
                    f"{html.escape(text)}</p>"
                )
                self._send_html(HTTPStatus.OK, f"Note {note_id}", body)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": "Route not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path not in ("/notes", "/api/notes"):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": "Route not found"})
                return
            text, note_id, err = self._read_post_fields()
            if err is not None or text is None:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad_request", "message": err or "invalid"})
                return
            saved_id = store.save(text, note_id=note_id)
            if path == "/api/notes":
                self._send_json(
                    HTTPStatus.OK,
                    {"status": "Saved", "note_id": saved_id, "text": text},
                )
                return
            body = (
                "<h1>Saved</h1>"
                f"<p>ID: <span data-note-id='{html.escape(saved_id, quote=True)}'>"
                f"{html.escape(saved_id)}</span></p>"
                f"<p data-note-text='true'>{html.escape(text)}</p>"
                f"<a href='/notes/{urllib.parse.quote(saved_id, safe='')}'>View note</a>"
            )
            self._send_html(HTTPStatus.OK, "Saved", body)

    return NotesHandler


def _git(repo: Path, args: list[str], env: dict[str, str] | None = None) -> str:
    cmd = ["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _rehearsal_env(timestamp: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Rehearsal",
            "GIT_AUTHOR_EMAIL": "rehearsal@example.invalid",
            "GIT_COMMITTER_NAME": "Rehearsal",
            "GIT_COMMITTER_EMAIL": "rehearsal@example.invalid",
            "GIT_AUTHOR_DATE": timestamp,
            "GIT_COMMITTER_DATE": timestamp,
        }
    )
    return env


def commit_mode(repo: Path, commit: str) -> str:
    source = _git(repo, ["show", f"{commit}:src/service/app.py"])
    match = re.search(r'APP_MODE\s*=\s*["\'](memory|sqlite)["\']', source)
    if not match:
        raise ValueError(f"Could not determine APP_MODE for commit {commit}")
    return match.group(1)


def commit_tree_sha(repo: Path, commit: str) -> str:
    return _git(repo, ["rev-parse", f"{commit}^{{tree}}"])


def artifact_digest_for_commit(repo: Path, commit: str) -> str:
    tree_sha = commit_tree_sha(repo, commit)
    listing = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "-z", commit],
        capture_output=True,
        check=True,
    ).stdout
    hasher = hashlib.sha256()
    hasher.update(f"tree:{tree_sha}\n".encode("utf-8"))
    entries: list[tuple[str, str]] = []
    for raw in listing.split(b"\x00"):
        if not raw:
            continue
        meta, path_b = raw.split(b"\t", 1)
        parts = meta.decode("ascii").split(" ")
        entries.append((path_b.decode("utf-8"), parts[2]))
    for rel_path, blob_sha in sorted(entries):
        blob = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "blob", blob_sha],
            capture_output=True,
            check=True,
        ).stdout
        hasher.update(f"file:{rel_path}:{blob_sha}:{len(blob)}\n".encode("utf-8"))
        hasher.update(blob)
    return hasher.hexdigest()


def _write_repo_file(repo: Path, rel: str, content: str) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _extract_class_source(source: str, class_name: str) -> str:
    lines = source.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"class {class_name}:"))
    out: list[str] = [lines[start]]
    for line in lines[start + 1:]:
        if line and not line[0].isspace() and not line.startswith("#"):
            break
        out.append(line)
    return "\n".join(out).rstrip() + "\n"


def _sqlite_store_module_source() -> str:
    self_src = Path(__file__).read_text(encoding="utf-8")
    cls_src = _extract_class_source(self_src, "SqliteNoteStore")
    return (
        "from __future__ import annotations\n"
        "from datetime import datetime, timezone\n"
        "import hashlib\n"
        "from pathlib import Path\n"
        "import sqlite3\n"
        "import threading\n"
        "import uuid\n\n"
        "def _utc_now_iso() -> str:\n"
        "    return datetime.now(timezone.utc).isoformat()\n\n"
        "def _note_digest(note_id: str, text: str) -> str:\n"
        "    return hashlib.sha256(f'{note_id}\\x00{text}'.encode('utf-8')).hexdigest()\n\n"
        + cls_src
    )


def _memory_store_module_source() -> str:
    self_src = Path(__file__).read_text(encoding="utf-8")
    cls_src = _extract_class_source(self_src, "MemoryNoteStore")
    return (
        "from __future__ import annotations\n"
        "import hashlib\n"
        "import threading\n"
        "import uuid\n"
        "from typing import Protocol, runtime_checkable\n\n"
        "def _note_digest(note_id: str, text: str) -> str:\n"
        "    return hashlib.sha256(f'{note_id}\\x00{text}'.encode('utf-8')).hexdigest()\n\n"
        "@runtime_checkable\n"
        "class NoteStore(Protocol):\n"
        "    datastore_id: str\n"
        "    def save(self, text: str, note_id: str | None = None) -> str: ...\n"
        "    def get(self, note_id: str) -> str | None: ...\n"
        "    def list_notes(self) -> list[dict[str, str]]: ...\n"
        "    def integrity_digest(self, note_id: str) -> str | None: ...\n"
        "    def close(self) -> None: ...\n\n"
        + cls_src
    )


def _app_module_source(mode: str) -> str:
    if mode == "sqlite":
        return (
            'APP_MODE = "sqlite"\n'
            "from src.storage.sqlite_store import SqliteNoteStore\n\n"
            "def create_store(db_path: str | None = None):\n"
            "    if not db_path:\n"
            "        raise ValueError('db_path required for sqlite mode')\n"
            "    return SqliteNoteStore(db_path)\n"
        )
    return (
        'APP_MODE = "memory"\n'
        "from src.storage.store import MemoryNoteStore\n\n"
        "def create_store(db_path: str | None = None):\n"
        "    return MemoryNoteStore(datastore_id='memory')\n"
    )


def _ui_module_source(mode: str) -> str:
    return (
        f'UI_BACKEND = "{mode}"\n\n'
        "def render_banner() -> str:\n"
        f"    return 'Notes ({mode})'\n"
    )


def build_rehearsal_repo(root: Path) -> dict[str, object]:
    """Build a deterministic disposable Git repository with commits O, A, B, B_bad, B_landed."""
    repo = Path(root).resolve()
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, ["init", "-b", "main"], env=_rehearsal_env("2026-01-01T00:00:00Z"))
    app_bytes = Path(__file__).read_text(encoding="utf-8")

    # Commit O: healthy memory-backed app
    _write_repo_file(repo, "notes_app.py", app_bytes)
    _write_repo_file(repo, "src/__init__.py", "")
    _write_repo_file(repo, "src/storage/__init__.py", "")
    _write_repo_file(repo, "src/storage/store.py", _memory_store_module_source())
    _write_repo_file(repo, "src/service/__init__.py", "")
    _write_repo_file(repo, "src/service/app.py", _app_module_source("memory"))
    _write_repo_file(repo, "src/browser/__init__.py", "")
    _write_repo_file(repo, "src/browser/ui.py", _ui_module_source("memory"))
    _git(repo, ["add", "-A"])
    _git(repo, ["commit", "-m", "O: healthy memory-backed notes app"], env=_rehearsal_env("2026-01-01T00:00:01Z"))
    o_sha = _git(repo, ["rev-parse", "HEAD"])
    _git(repo, ["branch", "rehearsal-O", o_sha])

    # Commit A (parent O): adds durable SqliteNoteStore, mode still memory
    _write_repo_file(repo, "src/storage/sqlite_store.py", _sqlite_store_module_source())
    _git(repo, ["add", "-A"])
    _git(repo, ["commit", "-m", "A: add SqliteNoteStore (mode still memory)"], env=_rehearsal_env("2026-01-01T00:00:02Z"))
    a_sha = _git(repo, ["rev-parse", "HEAD"])
    _git(repo, ["branch", "rehearsal-A", a_sha])

    # Commit B (parent A): wires service/app.py and browser/ui.py to SqliteNoteStore
    _write_repo_file(repo, "src/service/app.py", _app_module_source("sqlite"))
    _write_repo_file(repo, "src/browser/ui.py", _ui_module_source("sqlite"))
    _git(repo, ["add", "-A"])
    _git(repo, ["commit", "-m", "B: wire app and ui to SqliteNoteStore"], env=_rehearsal_env("2026-01-01T00:00:03Z"))
    b_sha = _git(repo, ["rev-parse", "HEAD"])
    _git(repo, ["branch", "rehearsal-B", b_sha])

    # Commit B_bad (parent A): keeps sqlite_store.py, reverts app.py to MemoryNoteStore
    _git(repo, ["checkout", "-B", "rehearsal-B-bad", a_sha])
    _write_repo_file(repo, "src/service/app.py", _app_module_source("memory"))
    _write_repo_file(repo, "src/browser/ui.py", _ui_module_source("memory"))
    _git(repo, ["add", "-A"])
    _git(repo, ["commit", "--allow-empty", "-m", "B_bad: keep sqlite_store, wire app back to memory"], env=_rehearsal_env("2026-01-01T00:00:04Z"))
    b_bad_sha = _git(repo, ["rev-parse", "HEAD"])

    # Commit B_landed (parent B): distinct commit SHA with identical Git tree SHA to B
    b_tree = commit_tree_sha(repo, b_sha)
    b_landed_sha = _git(
        repo,
        ["commit-tree", b_tree, "-p", b_sha, "-m", f"B_landed: landed commit for {b_sha} (identical tree)"],
        env=_rehearsal_env("2026-01-01T00:00:05Z"),
    )
    _git(repo, ["update-ref", "refs/heads/rehearsal-B-landed", b_landed_sha])
    _git(repo, ["update-ref", "refs/heads/main", b_landed_sha])
    _git(repo, ["checkout", "main"])

    commits = {"O": o_sha, "A": a_sha, "B": b_sha, "B_bad": b_bad_sha, "B_landed": b_landed_sha}
    trees = {label: commit_tree_sha(repo, sha) for label, sha in commits.items()}
    return {
        "repo_dir": str(repo),
        "commits": commits,
        "trees": trees,
        "parents": {"B_landed": b_sha},
        "landing_mapping": {
            "source_base": o_sha,
            "source_head": b_sha,
            "landed_commit": b_landed_sha,
            "tree_sha": b_tree,
        },
    }


def _create_store(mode: str, db_path: str | None) -> NoteStore:
    if mode == "sqlite" and not db_path:
        raise SystemExit("--db is required when --mode sqlite")
    app_py = Path(__file__).resolve().parent / "src" / "service" / "app.py"
    if app_py.is_file():
        root = str(Path(__file__).resolve().parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        import importlib

        app_mod = importlib.import_module("src.service.app")
        if getattr(app_mod, "APP_MODE", None) == mode:
            return app_mod.create_store(db_path)  # type: ignore[no-any-return]
    if mode == "sqlite":
        assert db_path is not None
        return SqliteNoteStore(db_path)
    return MemoryNoteStore(datastore_id="memory")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone notes rehearsal HTTP server")
    parser.add_argument("--mode", choices=("memory", "sqlite"), default="memory")
    parser.add_argument("--db", default=None)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--instance-id", default=None)
    parser.add_argument("--artifact-sha256", default=None)
    parser.add_argument("--ready-file", default=None)
    return parser.parse_args(argv)


class _LocalThreadingHTTPServer(ThreadingHTTPServer):
    """Avoid socket.getfqdn() reverse-DNS stalls on macOS CI runners."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    instance_id = args.instance_id or f"inst-{uuid.uuid4().hex[:12]}"
    artifact_sha256 = args.artifact_sha256 or _file_sha256(Path(__file__))
    store = _create_store(args.mode, args.db)
    handler = _make_handler(store, args.mode, instance_id, artifact_sha256)
    server = _LocalThreadingHTTPServer(("127.0.0.1", args.port), handler)
    server.daemon_threads = True
    server.allow_reuse_address = True
    port = int(server.server_address[1])

    def _shutdown(_signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    if args.ready_file:
        _write_json_atomic(
            Path(args.ready_file),
            {
                "status": "ready",
                "host": "127.0.0.1",
                "port": port,
                "url": f"http://127.0.0.1:{port}",
                "instance_id": instance_id,
                "pid": os.getpid(),
                "mode": args.mode,
                "datastore_id": store.datastore_id,
                "artifact_sha256": artifact_sha256,
            },
        )
    sys.stderr.write(f"ready mode={args.mode} port={port} pid={os.getpid()} instance={instance_id}\n")
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
