"""Check the QA archive, installed payload and launcher for the keyed pilot."""

import base64
import csv
import importlib.util
import os
from pathlib import Path
import sys
import sysconfig

from .core import Refusal, parse, sha
from .native import digest, read

VERSION = "0.1.0a2"
WHEEL_SHA256 = "e8d7156748a7abdbc224933de78f3ae9ca98c2551817730ef65f4885f5081976"
# All 23 original members other than RECORD, including package metadata.
PAYLOAD_SHA256 = "d3b72f40b752e3449cec1dfeae6f308b5cf4ae71c2a9297785ede6b1f3f1a86d"
MEMBERS = 23
DIST_INFO = f"qa_sensei-{VERSION}.dist-info"
METADATA = ("METADATA", "WHEEL", "entry_points.txt", "licenses/LICENSE", "top_level.txt")
PIP = (b"import sys\nfrom qasensei import main\n"
       b"if __name__ == '__main__':\n"
       b"    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n    sys.exit(main())\n")
LEGACY_PIP = (b"import re\nimport sys\nfrom qasensei import main\n"
              b"if __name__ == '__main__':\n"
              b"    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n    sys.exit(main())\n")


def expect(ok):
    if not ok:
        raise ValueError("QA installation differs")


def payload(site, meta):
    package = site / "qasensei_contracts"
    expect(package.is_dir() and not package.is_symlink())
    origin = parse(read(meta / "direct_url.json"))["archive_info"]
    # Require the SHA-256 map. Any legacy archive_info.hash must agree.
    expect(origin["hashes"]["sha256"] == WHEEL_SHA256
           and origin.get("hash", "sha256=" + WHEEL_SHA256) == "sha256=" + WHEEL_SHA256)
    members = [site / "qasensei.py", *(meta / name for name in METADATA)]
    for path in package.rglob("*"):
        expect(not path.is_symlink())
        if not path.is_dir() and not (path.parent.name == "__pycache__" and path.suffix == ".pyc"):
            members.append(path)
            # Stop accumulating unrecognized files as soon as the bound is exceeded.
            expect(len(members) <= MEMBERS)
    hashes = {p.relative_to(site).as_posix(): digest(read(p)) for p in members}
    expect(len(hashes) == MEMBERS and sha(hashes) == PAYLOAD_SHA256)
    for name, path in (("qasensei", site / "qasensei.py"), ("qasensei_contracts", package / "__init__.py")):
        spec = importlib.util.find_spec(name)
        expect(spec is not None and spec.origin is not None and Path(spec.origin).resolve() == path.resolve())


def launcher(tool, site, meta):
    exe = Path(tool["path"])
    python = Path(sys.executable)
    expect(exe.name == "qa-sensei" and exe.parent.resolve() == python.parent.resolve()
           and exe.is_absolute() and os.access(exe, os.X_OK))
    raw = read(exe)
    shebang, _, body = raw.partition(b"\n")
    expect(body.removeprefix(b"# -*- coding: utf-8 -*-\n") in (PIP, LEGACY_PIP))
    expect(shebang.startswith(b"#!") and digest(raw) == tool["sha256"])
    interpreter = Path(os.fsdecode(shebang[2:]))
    expect(interpreter.is_absolute() and interpreter.parent.resolve() == python.parent.resolve()
           and interpreter.samefile(python))
    rows = csv.reader(read(meta / "RECORD").decode("utf-8").splitlines(), strict=True)
    script = Path(os.path.relpath(exe.resolve(), site.resolve())).as_posix()
    encoded = base64.urlsafe_b64encode(bytes.fromhex(tool["sha256"])).decode().rstrip("=")
    expect([r[1:] for r in rows if r and r[0] == script] == [["sha256=" + encoded, str(len(raw))]])


def qualify_installation(tool):
    """Read the installed distribution without importing or executing QA."""
    try:
        site = Path(sysconfig.get_path("purelib"))
        meta = site / DIST_INFO
        expect(sys.prefix != sys.base_prefix and site.resolve().is_relative_to(Path(sys.prefix).resolve()))
        expect(not site.is_symlink() and not meta.is_symlink() and not (meta / "licenses").is_symlink())
        expect(list(site.glob("qa_sensei-*.dist-info")) == [meta])
        launcher(tool, site, meta)
        payload(site, meta)
    # Path resolution and module discovery may raise RuntimeError or ImportError.
    except (ValueError, OSError, Refusal, TypeError, KeyError, AttributeError,
            RuntimeError, ImportError, csv.Error) as exc:
        raise Refusal("unqualified_qa_cli", "The keyed pilot requires the qualified QA wheel and launcher.", 3) from exc
    return qualified_build()


def qualified_build():
    return {"version": VERSION, "wheel_sha256": WHEEL_SHA256, "payload_sha256": PAYLOAD_SHA256}
