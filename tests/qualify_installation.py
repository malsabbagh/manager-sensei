"""Record the qualification inputs without sharing native work or credentials."""
import hashlib
from importlib import metadata, util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import zipfile

from manager_sensei.native import executable, file_digest
from manager_sensei.review_install import (
    LOCK_SHA256, PAYLOAD_SHA256, TYPED_PAYLOAD, TYPED_WHEEL, VERSION, WHEEL_SHA256, qualify_installation,
)


def audit(wheels, lock, sources):
    if file_digest(lock) != LOCK_SHA256:
        raise ValueError("Release lock changed")
    qualified = json.loads(lock.read_bytes())["core"]
    if (qualified["name"], qualified["version"], qualified["sha256"]) != ("review-sensei", VERSION, WHEEL_SHA256):
        raise ValueError("Release lock does not identify the qualified core wheel")
    result = _installation(wheels, wheels / qualified["filename"], sources, typed=False)
    return result | {"review_lock_sha256": LOCK_SHA256, "review_release": qualified}


def audit_typed(wheels, sources):
    from code_sensei.integrations.review_install import installed_typed_review
    result = _installation(wheels, wheels / f"review_sensei-{VERSION}-py3-none-any.whl", sources, typed=True)
    if result["sources"]["review-sensei"] != "40916777ed718767f8afc06a51efb42d455f888a":
        raise ValueError("Unknown Review source for the offline typed build")
    code_check = installed_typed_review(sys.executable, result["distributions"]["review-sensei"]["launcher_sha256"])
    if code_check.wheel_sha256 != TYPED_WHEEL:
        raise ValueError("The two consumers disagree about the fixture")
    return result | {"qualification": "typed-v1-offline", "review_payload_sha256": TYPED_PAYLOAD}


def _installation(wheels, wheel, sources, *, typed):
    names = {"manager-sensei": "manager_sensei", "qa-sensei": "qasensei",
             "code-sensei": "code_sensei", "review-sensei": "review_sensei"}
    if file_digest(wheel) != (TYPED_WHEEL if typed else WHEEL_SHA256):
        raise ValueError("Review archive pin differed")
    with zipfile.ZipFile(wheel) as archive:
        members = {name: hashlib.sha256(archive.read(name)).hexdigest()
                   for name in archive.namelist() if not name.endswith(("/", ".dist-info/RECORD"))}
    payload = json.dumps(members, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(payload).hexdigest() != (TYPED_PAYLOAD if typed else PAYLOAD_SHA256):
        raise ValueError("Review payload pin differed")

    site = Path(sysconfig.get_path("purelib")).resolve()
    venv_bin = Path(sys.executable).absolute().parent.resolve()
    if sys.prefix == sys.base_prefix or not site.is_relative_to(Path(sys.prefix).resolve()):
        raise ValueError("The pilot requires a single clean Python environment")
    for name, expected in members.items():
        installed = site / name
        if not installed.is_file() or installed.is_symlink() or file_digest(installed) != expected:
            raise ValueError("Installed Review payload differs from the verified wheel")
    qualified_tools = {}
    for name, module in names.items():
        selected = Path(shutil.which(name) or "").resolve()
        dist = metadata.distribution(name)
        origin = Path(util.find_spec(module).origin).resolve()
        if (selected.parent != venv_bin or not origin.is_relative_to(site)
                or not dist.locate_file(".").resolve() == site or any(origin.is_relative_to(p) for p in sources.values())):
            raise ValueError(f"{name} was not resolved from the shared environment")
        files = list(wheels.glob(name.replace("-", "_") + "-" + dist.version + "-*.whl"))
        (artifact,) = files
        archive_hash = file_digest(artifact)
        if json.loads(dist.read_text("direct_url.json"))["archive_info"]["hashes"]["sha256"] != archive_hash:
            raise ValueError(f"{name} was not installed from its recorded wheel")
        qualified_tools[name] = {"version": dist.version, "wheel_sha256": archive_hash,
                                 "launcher_sha256": file_digest(selected)}
    requirements = {"".join(req.split()).replace('"', "'") for req in metadata.requires("code-sensei") or []}
    if f"review-sensei=={VERSION};extra=='review'" not in requirements:
        raise ValueError("Code's declared Review dependency is not the published shared wheel")
    qualify_installation(executable("review-sensei"), typed=typed)
    report = {"python": sys.version.split()[0], "distributions": qualified_tools, "sources": {}}
    for name, source in sources.items():
        report["sources"][name] = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    return report


if __name__ == "__main__":
    typed = sys.argv[1] == "--typed"
    wheels, authority, manager, code, qa = map(lambda arg: Path(arg).resolve(), sys.argv[2 if typed else 1:])
    sources = {"manager-sensei": manager, "code-sensei": code, "qa-sensei": qa}
    report = (audit_typed(wheels, sources | {"review-sensei": authority}) if typed
              else audit(wheels, authority, sources))
    print(json.dumps(report, indent=2, sort_keys=True))
