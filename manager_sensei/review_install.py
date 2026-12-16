"""Authenticate the local Review installation against the reviewed wheel pin."""

import base64
import csv
import importlib.util
import json
import os
from pathlib import Path
import sys
import sysconfig

from .core import Refusal, parse
from .native import digest, read

VERSION = "0.9.4"
WHEEL_SHA256 = "83f64f830198ebb7f708762f9f2c8500353d978ea6f011d202c4056c16f21264"
# Canonical {archive member: SHA-256}, excluding the install-rewritten RECORD.
# Both the archive hash and this independently derived payload hash must match.
PAYLOAD_SHA256 = "196fbda5b9de0dab180be8c9065c632511e337b272579902e5f5670ecc866126"
LOCK_SHA256 = "f07ec4e5a739269a5de10b16133d4863da1ae4e2b3b65de3ceea9a9cbaca6193"
DIST_INFO = f"review_sensei-{VERSION}.dist-info"
METADATA = ("METADATA", "WHEEL", "entry_points.txt", "licenses/LICENSE", "top_level.txt")
INVENTORY_FILES = {"review_sensei/diff_inventory.py", "review_sensei/schemas/diff-inventory.schema.json"}
PIP_LAUNCHER = (b"import sys\nfrom review_sensei.cli import main\n"
                b"if __name__ == '__main__':\n"
                b"    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n    sys.exit(main())\n")
LEGACY_PIP_LAUNCHER = (
    b"import re\nimport sys\nfrom review_sensei.cli import main\n"
    b"if __name__ == '__main__':\n"
    b"    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n    sys.exit(main())\n")


def expect(condition):
    if not condition:
        raise ValueError("Review installation differs")


def payload(site):
    meta, package = site / DIST_INFO, site / "review_sensei"
    expect(not any(p.is_symlink() for p in (site, meta, meta / "licenses", package)))
    origin = parse(read(meta / "direct_url.json"))
    archive = origin["archive_info"]
    expect(archive["hashes"]["sha256"] == WHEEL_SHA256
           and archive.get("hash", "sha256=" + WHEEL_SHA256) == "sha256=" + WHEEL_SHA256)
    paths = [meta / name for name in METADATA]
    for path in package.rglob("*"):
        expect(not path.is_symlink())
        if not path.is_dir() and not (path.parent.name == "__pycache__" and path.suffix == ".pyc"):
            paths.append(path)
            expect(len(paths) <= 197)
    hashes = {p.relative_to(site).as_posix(): digest(read(p)) for p in paths}
    if not INVENTORY_FILES <= hashes.keys():
        raise Refusal("review_inventory_unavailable", "The pinned Review inventory operation is missing.", 3)
    expect(digest(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()) == PAYLOAD_SHA256)


def launcher(tool, python, site):
    exe = Path(tool["path"])
    expect(exe.name == "review-sensei" and exe.parent.resolve() == python.parent.resolve()
           and os.access(exe, os.X_OK))
    raw = read(exe)
    shebang, _, body = raw.partition(b"\n")
    body = body.removeprefix(b"# -*- coding: utf-8 -*-\n")
    expect(shebang.startswith(b"#!") and body in {PIP_LAUNCHER, LEGACY_PIP_LAUNCHER}
           and digest(raw) == tool["sha256"])
    interpreter = Path(os.fsdecode(shebang[2:]))
    expect(interpreter.is_absolute() and interpreter.parent.resolve() == python.parent.resolve()
           and interpreter.samefile(python))
    record = csv.reader(read(site / DIST_INFO / "RECORD").decode("utf-8").splitlines(), strict=True)
    script = Path(os.path.relpath(exe.resolve(), site.resolve())).as_posix()
    encoded = base64.urlsafe_b64encode(bytes.fromhex(tool["sha256"])).decode().rstrip("=")
    expect([row[1:] for row in record if row and row[0] == script] == [["sha256=" + encoded, str(len(raw))]])


def qualify_installation(tool):
    """Check the exact venv and launcher without importing or executing Review."""
    try:
        python = Path(sys.executable)
        site = Path(sysconfig.get_path("purelib"))
        expect(sys.prefix != sys.base_prefix and site.resolve().is_relative_to(Path(sys.prefix).resolve()))
        expect(list(site.glob("review_sensei-*.dist-info")) == [site / DIST_INFO])
        launcher(tool, python, site)
        payload(site)
        origin = importlib.util.find_spec("review_sensei")
        expect(origin is not None and origin.origin is not None
               and Path(origin.origin).resolve() == (site / "review_sensei" / "__init__.py").resolve())
    except (ValueError, OSError, Refusal, TypeError, KeyError, AttributeError,
            RuntimeError, ImportError, csv.Error) as exc:
        if isinstance(exc, Refusal) and exc.code == "review_inventory_unavailable":
            raise
        raise Refusal("unqualified_review_cli",
                      f"Use the exact published ReviewSensei {VERSION} wheel in Manager's environment. "
                      "No review was started.", 3) from exc


def provenance():
    return {"version": VERSION, "wheel_sha256": WHEEL_SHA256,
            "payload_sha256": PAYLOAD_SHA256, "lock_sha256": LOCK_SHA256}
