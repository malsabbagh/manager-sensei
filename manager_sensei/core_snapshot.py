"""Opt-in admission of a separately granted, offline knowledge snapshot."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from time import monotonic

from .architecture import git
from .core import Refusal

SCHEMA = "sensei.knowledge/1"
MAX_BYTES = 1_048_576
MAX_BLOB_BYTES = 4 * MAX_BYTES
MAX_SOURCE_BYTES = 32 * MAX_BYTES
SOURCE_READ_BUDGET_SECONDS = 30
_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}")
_BINDINGS = {"producer", "extractor", "scope_digest", "policy_digest", "repositories"}
_FIELDS = _BINDINGS | {"schema", "coverage", "redaction", "omissions", "facts", "digest"}
_FACT_FIELDS = {"id", "repo", "path", "blob", "start", "end", "kind", "subject", "target",
                "origin", "confidence", "evidence_digest"}


class _Hold(ValueError):
    def __init__(self, status: str, reason: str):
        self.status = status
        self.reason = reason


def _require(ok, reason, status="invalid"):
    if not ok:
        raise _Hold(status, reason)


def _strict_pairs(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "duplicate_member")
    return obj


def _invalid_number(_):
    raise _Hold("invalid", "invalid_number")


def parse_document(raw: bytes):
    """Parse bounded interchange JSON without duplicate keys or non-integers."""
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_BYTES, "document_size")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_pairs,
                      parse_float=_invalid_number, parse_constant=_invalid_number)


def read_document(path: str) -> bytes:
    """Read a regular local input with a hard upper bound; never wait on a FIFO."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            _require(stat.S_ISREG(os.fstat(fd).st_mode), "input_not_regular")
            return stream.read(MAX_BYTES + 1)
    finally:
        os.close(fd)


def _match(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def permitted_path(value):
    return (type(value) is str and 0 < len(value) <= 512
            and all(_COMPONENT.fullmatch(part) for part in value.split("/")))


def _closed(value, keys, reason):
    _require(type(value) is dict and value.keys() == keys, reason)


def _bounded(value, lo, hi):
    return type(value) is int and lo <= value <= hi


def _identity(row, field):
    encoded = json.dumps({k: v for k, v in row.items() if k != field}, sort_keys=True,
                         ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _vector(rows):
    _require(type(rows) is list and 1 <= len(rows) <= 16, "invalid_repository_vector")
    pins = {}
    for row in rows:
        _closed(row, {"id", "commit", "tree"}, "invalid_repository_pin")
        repo, commit, tree = row["id"], row["commit"], row["tree"]
        _require(_match(_ID, repo) and _match(_OID, commit) and _match(_OID, tree)
                 and len(commit) == len(tree), "invalid_repository_pin")
        _require(not pins or repo > next(reversed(pins)), "unordered_repository_vector")
        pins[repo] = row
    return pins


def _check_bindings(snapshot, grant, roots):
    _closed(grant, _BINDINGS | {"paths", "snapshot_digest"}, "invalid_grant")
    for obj in (grant, snapshot):
        _require(all(_match(_ID, obj[k]) for k in ("producer", "extractor"))
                 and all(_match(_DIGEST, obj[k]) for k in ("scope_digest", "policy_digest")),
                 "invalid_binding")
    pins = _vector(snapshot["repositories"])
    trusted_pins = _vector(grant["repositories"])
    _require(snapshot["producer"] == grant["producer"], "producer_mismatch", "denied")
    _require(snapshot["extractor"] == grant["extractor"], "extractor_mismatch", "incompatible")
    _require(trusted_pins == pins, "repository_vector_mismatch", "stale")
    _require(all(snapshot[k] == grant[k] for k in ("scope_digest", "policy_digest")),
             "scope_or_policy_mismatch", "denied")
    _closed(grant["paths"], pins.keys(), "invalid_path_grant")
    paths = {}
    for repo, allowed in grant["paths"].items():
        _require(type(allowed) is list and all(permitted_path(path) for path in allowed)
                 and len(set(allowed)) == len(allowed), "invalid_path_grant")
        paths[repo] = set(allowed)
    _require(type(roots) is dict and roots.keys() == pins.keys(), "missing_repository_root", "incomplete")
    _require(_match(_DIGEST, grant["snapshot_digest"]) and _match(_DIGEST, snapshot["digest"]),
             "invalid_digest")
    _require(snapshot["digest"] == grant["snapshot_digest"] == _identity(snapshot, "digest"),
             "snapshot_digest_mismatch")
    return pins, paths


def _validate_coverage(snapshot, pins, paths):
    facts, coverage, omissions = (snapshot[k] for k in ("facts", "coverage", "omissions"))
    _require(type(facts) is list and len(facts) <= 2048 and _bounded(omissions, 0, 1_000_000),
             "invalid_coverage")
    _require((coverage == "complete" and bool(facts) and omissions == 0)
             or (coverage == "incomplete" and omissions > 0), "invalid_coverage")
    _require(snapshot["redaction"] == "passed", "redaction_required", "denied")
    previous = ""
    for fact in facts:
        _closed(fact, _FACT_FIELDS, "invalid_fact_shape")
        repo, path, blob = fact["repo"], fact["path"], fact["blob"]
        _require(_match(_ID, repo) and permitted_path(path), "invalid_fact_scope")
        _require(repo in paths and path in paths[repo], "outside_grant", "denied")
        _require(_match(_OID, blob) and len(blob) == len(pins[repo]["commit"]), "invalid_blob_pin")
        _require(_bounded(fact["start"], 1, 10_000_000)
                 and _bounded(fact["end"], fact["start"], 10_000_000), "invalid_source_span")
        kind = fact["kind"]
        _require(kind in ("symbol", "call", "import", "test", "rule", "hint"),
                 "unsupported_fact_kind", "incompatible")
        origin, confidence = {
            "rule": ("declared", "exact"), "hint": ("generated", "advisory")
        }.get(kind, ("observed", "exact"))
        _require(fact["origin"] == origin and fact["confidence"] == confidence,
                 "invalid_fact_provenance")
        _require(_match(_SYMBOL, fact["subject"]) and
                 (fact["target"] == "" or _match(_SYMBOL, fact["target"])), "invalid_fact_symbol")
        identity = fact["id"]
        _require(_match(_DIGEST, identity) and identity > previous
                 and _match(_DIGEST, fact["evidence_digest"]) and identity == _identity(fact, "id"),
                 "invalid_fact_digest")
        previous = identity
    return facts


def _verify_sources(pins, facts, roots):
    deadline = monotonic() + SOURCE_READ_BUDGET_SECONDS

    def read_git(root, *args):
        # The last eligible invocation remains subject to git's own timeout.
        _require(monotonic() < deadline, "source_time_budget", "incomplete")
        result = git(root, *args)
        _require(monotonic() < deadline, "source_time_budget", "incomplete")
        return result

    resolved = {}
    for repo, pin in pins.items():
        root = str(Path(roots[repo]).resolve(strict=True))
        _require(read_git(root, "rev-parse", "--show-toplevel") == os.fsencode(root) + b"\n",
                 "repository_root_mismatch", "stale")
        commit = read_git(root, "rev-parse", "--verify", pin["commit"] + "^{commit}").strip()
        tree = read_git(root, "rev-parse", "--verify", pin["commit"] + "^{tree}").strip()
        _require(commit == pin["commit"].encode() and tree == pin["tree"].encode(),
                 "repository_tree_mismatch", "stale")
        resolved[repo] = root
    locations, blobs, total_bytes = {}, {}, 0
    for fact in facts:
        repo, path, blob = fact["repo"], fact["path"], fact["blob"]
        root = resolved[repo]
        if (repo, path) not in locations:
            row = read_git(root, "--literal-pathspecs", "ls-tree", "-z", "--full-tree",
                           pins[repo]["tree"], "--", path)
            name = path.encode() + b"\0"
            suffix = b" blob " + blob.encode() + b"\t" + name
            _require(row in (b"100644" + suffix, b"100755" + suffix),
                     "source_entry_mismatch", "stale")
            locations[repo, path] = blob
        _require(locations[repo, path] == blob, "source_entry_mismatch", "stale")
        key = repo, blob
        if key not in blobs:
            size = int(read_git(root, "cat-file", "-s", blob))
            total_bytes += size
            _require(size <= MAX_BLOB_BYTES and total_bytes <= MAX_SOURCE_BYTES,
                     "source_budget", "incomplete")
            content = read_git(root, "cat-file", "blob", blob)
            _require(len(content) == size, "source_size_mismatch", "stale")
            blobs[key] = hashlib.sha256(content).hexdigest(), len(content.splitlines())
        digest, lines = blobs[key]
        _require(digest == fact["evidence_digest"] and fact["end"] <= lines,
                 "source_evidence_mismatch", "stale")


def inspect_snapshot(raw: bytes, *, grant: dict, roots: dict) -> tuple[dict, dict | None]:
    """Return a path-free status and, on complete verification, internal fact data."""
    try:
        snapshot = parse_document(raw)
        _require(type(snapshot) is dict, "invalid_snapshot")
        _require(snapshot.get("schema") == SCHEMA and "required_features" not in snapshot,
                 "unsupported_protocol", "incompatible")
        _closed(snapshot, _FIELDS, "invalid_snapshot_shape")
        pins, paths = _check_bindings(snapshot, grant, roots)
        facts = _validate_coverage(snapshot, pins, paths)
        _verify_sources(pins, facts, roots)
        result = {"coverage": snapshot["coverage"], "omissions": snapshot["omissions"],
                  "fact_count": len(facts), "repository_count": len(pins)}
        if snapshot["coverage"] == "incomplete":
            return result | {"status": "incomplete", "reason": "coverage_incomplete"}, None
        return result | {"status": "verified", "snapshot_digest": snapshot["digest"]}, snapshot
    except _Hold as exc:
        return {"status": exc.status, "reason": exc.reason}, None
    except RecursionError:
        return {"status": "invalid", "reason": "malformed_input"}, None
    except (OSError, Refusal, RuntimeError):
        return {"status": "incomplete", "reason": "local_source_unavailable"}, None
    except (ValueError, TypeError):
        return {"status": "invalid", "reason": "malformed_input"}, None


def verify_snapshot(raw: bytes, *, grant: dict, roots: dict) -> dict:
    """Verify a snapshot with the caller's current grant and local Git roots."""
    return inspect_snapshot(raw, grant=grant, roots=roots)[0]


def preview_files(snapshot_path: str, grant_path: str, roots_path: str) -> tuple[dict, int]:
    try:
        result = verify_snapshot(read_document(snapshot_path),
                                 grant=parse_document(read_document(grant_path)),
                                 roots=parse_document(read_document(roots_path)))
    except _Hold as exc:
        result = {"status": exc.status, "reason": exc.reason}
    except OSError:
        result = {"status": "incomplete", "reason": "local_input_unavailable"}
    except (ValueError, RecursionError):
        result = {"status": "invalid", "reason": "malformed_input"}
    code = {"verified": 0, "invalid": 2}.get(result["status"], 3)
    return result, code
