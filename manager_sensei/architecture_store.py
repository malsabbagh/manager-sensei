"""A dedicated local architecture journal. No initiative or delivery writes."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .architecture import check, digest, identifier, request
from .core import canonical, require, string
from .initiative_store import check_journal_path

_VERSION = 14102
_TABLES = (
    """CREATE TABLE approval(revision TEXT PRIMARY KEY, policy TEXT UNIQUE, manifest BLOB,
                               owner TEXT, authority_ref TEXT, manifest_digest TEXT NOT NULL)""",
    """CREATE TABLE audit(run TEXT PRIMARY KEY, revision TEXT, evaluated TEXT,
                          snapshot BLOB, identity TEXT, qualified INTEGER DEFAULT 0)""",
    "CREATE TABLE alias(name TEXT PRIMARY KEY, run TEXT)",
    """CREATE TABLE subject(run TEXT, repo TEXT, request BLOB, state TEXT, tool BLOB,
                            raw BLOB, raw_sha TEXT, details BLOB, PRIMARY KEY(run,repo))""",
    """CREATE TABLE attempt(run TEXT, repo TEXT, state TEXT, tool BLOB, raw BLOB, reason TEXT)""",
    """CREATE TABLE discovery(repo TEXT PRIMARY KEY, cursor TEXT, head TEXT, problem TEXT)""",
    """CREATE TABLE merge_event(repo TEXT, number INTEGER, oid TEXT, merged TEXT,
                                covered_by TEXT, PRIMARY KEY(repo,number))""",
    "CREATE TABLE followup(proposal TEXT PRIMARY KEY, envelope BLOB)",
)


@contextmanager
def journal(path, *, create=False, readonly=False):
    p, st = check_journal_path(path)
    require(create or st, "missing_approval", "Approve a baseline in a dedicated architecture journal first.")
    mode = "ro" if readonly else ("rwc" if create else "rw")
    db = sqlite3.connect(Path(p).resolve().as_uri() + "?mode=" + mode, uri=True,
                         isolation_level=None, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if create and not version and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
            for statement in _TABLES:
                db.execute(statement)
            db.execute(f"PRAGMA user_version={_VERSION}")
        else:
            require(version == _VERSION, "unsupported_journal", "Expected architecture journal.", 3)
        yield db
        db.commit()
    finally:
        db.close()


def approved_manifest(row):
    require(row, "missing_approval", "Owner approval required.")
    m = json.loads(row["manifest"])
    check(row["manifest"] == canonical(m) and digest(m) == row["manifest_digest"],
          "Changed enrollment manifest.")
    b = m["baseline"]
    check(digest(b) == row["policy"] and b["revision"] == row["revision"]
          and b["approved_by"] == row["owner"], "Baseline approval mismatch.")
    return m


def active(db):
    return approved_manifest(db.execute("SELECT * FROM approval ORDER BY rowid DESC LIMIT 1").fetchone())


def approve(db, m, owner, authority, expected):
    b = m["baseline"]
    string(authority, "authority_ref")
    require(expected == digest(b) and owner == b["approved_by"], "approval_mismatch",
            "Owner and independently approved baseline digest must match.")
    previous = db.execute("SELECT * FROM approval ORDER BY rowid DESC LIMIT 1").fetchone()
    if previous:
        check(active(db)["baseline"]["project_id"] == b["project_id"], "One project per journal.")
        if previous["policy"] == expected:
            check(previous["manifest"] == canonical(m) and previous["authority_ref"] == authority,
                  "Changed enrollment or policy requires a new revision.")
            return dict(revision=b["revision"], approved=expected)
        check(not db.execute("SELECT 1 FROM approval WHERE revision=?", (b["revision"],)).fetchone(),
              "Baseline revision already used.")
    db.execute("INSERT INTO approval VALUES(?,?,?,?,?,?)",
               (b["revision"], expected, canonical(m), owner, authority, digest(m)))
    return dict(revision=b["revision"], approved=expected)


def lookup(db, name):
    identifier(name)
    row = db.execute("SELECT a.* FROM audit a JOIN alias t ON t.run=a.run WHERE t.name=?", (name,)).fetchone()
    if not row:
        return None
    run = json.loads(row["snapshot"])
    check(row["identity"] == digest(run) and run["run_id"] == row["run"], "Snapshot digest mismatch.")
    approved = db.execute("SELECT * FROM approval WHERE revision=?", (row["revision"],)).fetchone()
    check(canonical(approved_manifest(approved)) == canonical(run["manifest"]), "Unapproved snapshot.")
    return run


def read_run(db, name):
    run = lookup(db, name)
    require(run, "unknown_run", "No such frozen architecture run.")
    return run


def freeze(db, run):
    name = identifier(run["run_id"])
    b = run["manifest"]["baseline"]
    db.execute("INSERT INTO audit(run,revision,evaluated,snapshot,identity) VALUES(?,?,?,?,?)",
               (name, b["revision"], run["evaluated_at"], canonical(run), digest(run)))
    db.execute("INSERT INTO alias VALUES(?,?)", (name, name))
    for rid in sorted(run["manifest"]["locations"]):
        state = "unavailable" if any(g["repo_id"] == rid for g in run["gaps"]) else "ready"
        db.execute("INSERT INTO subject(run,repo,request,state) VALUES(?,?,?,?)",
                   (name, rid, canonical(request(run, rid)), state))
    return run


def subjects(db, run):
    rows = db.execute("SELECT * FROM subject WHERE run=? ORDER BY repo", (run["run_id"],))
    result = {row["repo"]: row for row in rows}
    check(result.keys() == run["manifest"]["locations"].keys(), "Incomplete reservations.")
    for rid, row in result.items():
        check(row["request"] == canonical(request(run, rid)), "Retained request mismatch.")
    return result
