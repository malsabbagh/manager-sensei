"""Create two disposable Git repositories and an unapproved project manifest."""
import json
import sys
from pathlib import Path

from repositories import CLEAN, commit


def main(root):
    root.mkdir()
    commit(root / "app", CLEAN, "clean")
    commit(root / "peer", {"public/api.txt": b"v1\n"}, "peer")
    sample = Path(__file__).with_name("boundary.request.json")
    baseline = json.loads(sample.read_bytes())["baseline"]
    baseline["rules"].append(dict(baseline["rules"][1], repo_id="peer", peer="app",
                                  scope=["public/api.txt"], rule_id="reverse", target="api.txt"))
    manifest = dict(schema="sensei.manager.architecture/1.0", profile="static-v1", cadence={},
                    baseline=baseline, locations={"app": "app", "peer": "peer"})
    (root / "project.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
