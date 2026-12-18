"""Read a pinned pip distribution and entry point without importing the peer."""

import base64
import csv
from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import sys
import sysconfig

from .core import Refusal, parse, sha
from .native import digest


@dataclass(frozen=True)
class Wheel:
    command: str
    version: str
    main: str
    modules: tuple[str, ...]
    wheel_sha256: str
    payload_sha256: str
    members: int

    def identity(self):
        return {"version": self.version, "wheel_sha256": self.wheel_sha256, "payload_sha256": self.payload_sha256}


METADATA = ("METADATA", "WHEEL", "entry_points.txt", "licenses/LICENSE", "top_level.txt")
PIP = (b"import sys\nfrom %s import main\n"
       b"if __name__ == '__main__':\n"
       b"    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n    sys.exit(main())\n")
LEGACY_PIP = (b"import re\nimport sys\nfrom %s import main\n"
              b"if __name__ == '__main__':\n"
              b"    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n    sys.exit(main())\n")


def expect(ok):
    if not ok:
        raise ValueError("Installation differs")


def payload(pin, site, meta, read):
    origin = parse(read(meta / "direct_url.json"))["archive_info"]
    # The hash map is mandatory. A legacy hash, if present, must agree.
    expect(origin["hashes"]["sha256"] == pin.wheel_sha256
           and origin.get("hash", "sha256=" + pin.wheel_sha256) == "sha256=" + pin.wheel_sha256)
    members = [meta / name for name in METADATA]
    # Reject extra members as soon as the bound is exceeded.
    for name in pin.modules:
        path = site / name
        expect(not path.is_symlink())
        if path.suffix == ".py":
            members.append(path)
            source = path
        else:
            expect(path.is_dir())
            source = path / "__init__.py"
            for member in path.rglob("*"):
                expect(not member.is_symlink())
                if not member.is_dir() and not (member.parent.name == "__pycache__" and member.suffix == ".pyc"):
                    members.append(member)
                    expect(len(members) <= pin.members)
        spec = importlib.util.find_spec(path.stem)
        expect(spec is not None and spec.origin is not None and Path(spec.origin).resolve() == source.resolve())
    hashes = {p.relative_to(site).as_posix(): digest(read(p)) for p in members}
    expect(len(hashes) == pin.members and sha(hashes) == pin.payload_sha256)


def launcher(pin, tool, site, meta, read):
    exe = Path(tool["path"])
    python = Path(sys.executable)
    expect(exe.name == pin.command and exe.parent.resolve() == python.parent.resolve()
           and exe.is_absolute() and os.access(exe, os.X_OK))
    raw = read(exe)
    shebang, _, body = raw.partition(b"\n")
    allowed = (PIP % pin.main.encode(), LEGACY_PIP % pin.main.encode())
    expect(body.removeprefix(b"# -*- coding: utf-8 -*-\n") in allowed)
    expect(shebang.startswith(b"#!") and digest(raw) == tool["sha256"])
    interpreter = Path(os.fsdecode(shebang[2:]))
    expect(interpreter.is_absolute() and interpreter.parent.resolve() == python.parent.resolve()
           and interpreter.samefile(python))
    rows = csv.reader(read(meta / "RECORD").decode("utf-8").splitlines(), strict=True)
    script = Path(os.path.relpath(exe.resolve(), site.resolve())).as_posix()
    encoded = base64.urlsafe_b64encode(bytes.fromhex(tool["sha256"])).decode().rstrip("=")
    expect([r[1:] for r in rows if r and r[0] == script] == [["sha256=" + encoded, str(len(raw))]])


def qualify(pin, tool, read, label):
    try:
        site = Path(sysconfig.get_path("purelib"))
        name = pin.command.replace("-", "_")
        meta = site / f"{name}-{pin.version}.dist-info"
        expect(sys.prefix != sys.base_prefix and site.resolve().is_relative_to(Path(sys.prefix).resolve()))
        expect(not site.is_symlink() and not meta.is_symlink() and not (meta / "licenses").is_symlink())
        expect(list(site.glob(name + "-*.dist-info")) == [meta])
        launcher(pin, tool, site, meta, read)
        payload(pin, site, meta, read)
    # Module discovery and path resolution can raise ImportError or RuntimeError.
    except (ValueError, OSError, Refusal, TypeError, KeyError, AttributeError,
            RuntimeError, ImportError, csv.Error) as exc:
        raise Refusal(f"unqualified_{label.lower()}_cli",
                      f"The keyed pilot requires the qualified {label} wheel and launcher.", 3) from exc
    return pin.identity()
