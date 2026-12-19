"""Read the trusted invoice fixtures without importing a product or opening its export.

The catalog checks these observations against independent pins and verified
CLI results. This test helper cannot verify a transfer or grant acceptance.
"""
import argparse
import hashlib
import json
from pathlib import Path


def observe(root):
    subject = (root / "candidate.json").read_bytes()
    raw = (root / "bundle" / "receipt.json").read_bytes()
    candidate = json.loads(subject)
    receipt = json.loads(raw)
    if candidate["schema"] != "sensei.candidate/1.0" or (receipt["kind"], receipt["version"]) != ("qa_report", 1):
        raise ValueError("Expected a v1 invoice fixture")
    for key in ("repository", "commit", "tree"):
        if candidate[key] != receipt["candidate"][key]:
            raise ValueError(f"Invoice subject differs at {key}")

    normalized = json.dumps(candidate, ensure_ascii=False, sort_keys=True, allow_nan=False,
                            separators=(",", ":")).encode("utf-8")
    # Preserve every row. A checker's reported_status can differ from QA's status.
    return {"candidate_file_sha256": hashlib.sha256(subject).hexdigest(),
            "candidate_normalized_sha256": hashlib.sha256(normalized).hexdigest(),
            "receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "verdict": receipt["verdict"],
            "criteria": sorted([check["id"], check["status"]] for check in receipt["checks"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", type=Path, help="Trusted fixture with candidate.json and bundle/receipt.json")
    print(json.dumps(observe(parser.parse_args().case), sort_keys=True))
