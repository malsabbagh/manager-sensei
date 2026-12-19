"""Record the qualification inputs without sharing native work or credentials."""
import hashlib
from importlib import metadata, util
import json
import os
import platform
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import zipfile

from manager_sensei.core import canonical
from manager_sensei.native import executable, file_digest
from manager_sensei.review_install import (
    LOCK_SHA256, PAYLOAD_MEMBERS, PAYLOAD_SHA256, TYPED_MODULES, VERSION, WHEEL_SHA256, qualify_installation,
)


def audit(wheels, lock, sources):
    if file_digest(lock) != LOCK_SHA256:
        raise ValueError("Release lock changed")
    qualified = json.loads(lock.read_bytes())["core"]
    if (qualified["name"], qualified["version"], qualified["sha256"]) != ("review-sensei", VERSION, WHEEL_SHA256):
        raise ValueError("Release lock does not identify the qualified core wheel")
    result = _installation(wheels, wheels / qualified["filename"], sources)
    result["sources"]["review-sensei"] = qualified["commit"]
    return result | {"review_lock_sha256": LOCK_SHA256, "review_release": qualified,
                     "review_payload_sha256": PAYLOAD_SHA256}


def check_qa_schemas(bin_dir, dist, wheel):
    """Compare the two installed QA launchers with their wheel and Manager."""
    scripts = dist.entry_points.select(group="console_scripts").names
    if not {"qa-sensei", "sensei-qa"} <= scripts:
        raise ValueError("The QA distribution must declare both documented launchers")
    with TemporaryDirectory() as work, zipfile.ZipFile(wheel) as archive:
        env = {"PATH": str(bin_dir) + os.pathsep + os.defpath, "HOME": work, "TMPDIR": work,
               "PYTHONNOUSERSITE": "1", "PYTHONSAFEPATH": "1"}

        def output(tool, *args):
            return subprocess.check_output([bin_dir / tool, *args], cwd=work, env=env, timeout=30)

        manager = json.loads(output("manager-sensei", "capabilities", "--json"))
        qa = json.loads(output("qa-sensei", "capabilities", "--json"))
        if (manager["ok"] is not True or not isinstance(manager["data"]["schemas"], list)
                or not isinstance(qa["schemas"], list)):
            raise ValueError("Expected schema lists from Manager and QA capabilities")
        for name, tag in (("candidate", "sensei.candidate/1.0"), ("export", "sensei.qa/1.0")):
            raw = output("qa-sensei", "schema", name)
            if output("sensei-qa", "schema", name) != raw:
                raise ValueError(f"QA launchers disagree on schema {name} bytes")
            published = json.loads(archive.read(f"qasensei_contracts/v1/{name}.schema.json"))
            if canonical(json.loads(raw)) != canonical(published):
                raise ValueError(f"QA schema {name} differs from the recorded wheel")
            if published["properties"]["schema"]["const"] != tag or tag not in qa["schemas"]:
                raise ValueError(f"QA schema {name} and capabilities must identify {tag}")
            if name == "candidate" and tag not in manager["data"]["schemas"]:
                raise ValueError(f"Manager must advertise the shared candidate schema {tag}")


def _installation(wheels, wheel, sources):
    names = {"manager-sensei": "manager_sensei", "qa-sensei": "qasensei",
             "code-sensei": "code_sensei", "review-sensei": "review_sensei"}
    if file_digest(wheel) != WHEEL_SHA256:
        raise ValueError("Review archive pin differed")
    with zipfile.ZipFile(wheel) as archive:
        members = {name: hashlib.sha256(archive.read(name)).hexdigest()
                   for name in archive.namelist() if not name.endswith(("/", ".dist-info/RECORD"))}
    if len(members) != PAYLOAD_MEMBERS or any(members.get(name) != pin for name, pin in TYPED_MODULES.items()):
        raise ValueError("The published wheel lacks the expected typed modules")
    payload = json.dumps(members, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(payload).hexdigest() != PAYLOAD_SHA256:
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
        if name == "qa-sensei":
            check_qa_schemas(venv_bin, dist, artifact)
        qualified_tools[name] = {"version": dist.version, "wheel_sha256": archive_hash,
                                 "launcher_sha256": file_digest(selected),
                                 "entry": selected.relative_to(Path(sys.prefix).resolve()).as_posix(),
                                 "module": origin.relative_to(site).as_posix()}
    requirements = {"".join(req.split()).replace('"', "'") for req in metadata.requires("code-sensei") or []}
    if f"review-sensei=={VERSION};extra=='review'" not in requirements:
        raise ValueError("Code's declared Review dependency is not the published shared wheel")
    # Cross-check the launcher selected by the adapter against the one
    # audited above. Code independently checks it at its own CLI boundary.
    entries = [(base / item[key]).resolve() for item in qualified_tools.values()
               for key, base in (("entry", Path(sys.prefix)), ("module", site))]
    if len(set(entries)) != len(entries):
        raise ValueError("Each entry point and module must be distinct")
    tool = executable("review-sensei")
    selected = qualified_tools["review-sensei"]
    if (Path(tool["path"]) != Path(sys.prefix).resolve() / selected["entry"]
            or tool["sha256"] != selected["launcher_sha256"]):
        raise ValueError("The installed reviewer launcher changed during audit")
    for typed in (False, True):
        qualify_installation(tool, typed=typed)
    report = {"platform": [platform.system(), platform.machine()], "python": sys.version.split()[0], "distributions": qualified_tools, "sources": {}}
    for name, source in sources.items():
        report["sources"][name] = subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    return report


if __name__ == "__main__":
    wheels, lock, manager, code, qa = map(lambda arg: Path(arg).resolve(), sys.argv[1:])
    sources = {"manager-sensei": manager, "code-sensei": code, "qa-sensei": qa}
    print(json.dumps(audit(wheels, lock, sources), indent=2, sort_keys=True))
