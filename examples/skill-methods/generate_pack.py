"""Deterministic generator and offline selection example for optional Sensei methods (#98).

Stdlib-only; zero network calls; zero peer package imports.
Usage:
    python3 examples/skill-methods/generate_pack.py --output <dir>
    python3 examples/skill-methods/generate_pack.py --pack-dir <dir> --select pstack.principle-prove-it-works --role qa
    python3 examples/skill-methods/generate_pack.py --select pstack.principle-prove-it-works --role qa
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from manager_sensei.core import Refusal
from manager_sensei.skill_qualification import (
    PSTACK_0_15_49_ADOPTED_TEXTS,
    build_opt_in_method_pack,
    build_pstack_0_15_49_catalog,
    evaluate_opt_in_role_matrix,
    load_opt_in_method_pack,
    select_opt_in_method,
)


def write_pack(output_dir: Path) -> dict[str, str]:
    pack = build_opt_in_method_pack()
    written: dict[str, str] = {}
    for rel_path in sorted(pack["files"]):
        dest = output_dir / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(pack["files"][rel_path])
        written[rel_path] = str(dest)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate or offline-select optional Sensei methods (#98).")
    parser.add_argument("--output", type=Path, help="Write deterministic versioned method pack to this directory.")
    parser.add_argument("--pack-dir", type=Path, help="Load and verify an exported method pack directly from disk.")
    parser.add_argument("--select", type=str, help="Offline-select one method skill_id subject to receiver policy.")
    parser.add_argument("--role", type=str, default="code", choices=("code", "qa", "review", "manager"))
    parser.add_argument("--required", action="store_true", help="Treat the requested method as required.")
    parser.add_argument("--without-pack", action="store_true", help="Simulate invocation with the optional pack absent.")
    args = parser.parse_args(argv)

    if args.output is not None:
        written = write_pack(args.output)
        print(json.dumps({"written": sorted(written)}, sort_keys=True))
        return 0

    if args.select is not None or args.without_pack or args.pack_dir is not None:
        if args.without_pack and args.pack_dir is not None:
            print(json.dumps({
                "decision": "refused",
                "dispatch_allowed": False,
                "blocked_pre_dispatch": True,
                "reasons": [{
                    "code": "conflicting_arguments",
                    "field": "pack_dir",
                    "detail": "--pack-dir and --without-pack cannot be used together.",
                }],
            }, indent=2, sort_keys=True))
            return 2
        if args.without_pack:
            cat, texts, matrix = {}, {}, None
        elif args.pack_dir is not None:
            try:
                loaded = load_opt_in_method_pack(args.pack_dir)
            except Refusal as exc:
                print(json.dumps({
                    "decision": "refused",
                    "dispatch_allowed": False,
                    "blocked_pre_dispatch": True,
                    "reasons": [{
                        "code": exc.code,
                        "field": "pack_dir",
                        "detail": exc.message,
                    }],
                }, indent=2, sort_keys=True))
                return 2
            cat = loaded["catalog"]
            texts = loaded["texts"]
            matrix = loaded["role_matrix"]
        else:
            full_cat = build_pstack_0_15_49_catalog()
            cat = {sid: full_cat[sid] for sid in PSTACK_0_15_49_ADOPTED_TEXTS}
            texts = dict(PSTACK_0_15_49_ADOPTED_TEXTS)
            matrix = evaluate_opt_in_role_matrix()
        try:
            result = select_opt_in_method(
                role=args.role,
                requested_skill_id=args.select,
                required=args.required,
                pack_catalog=cat,
                pack_texts=texts,
                pack_role_matrix=matrix,
            )
        except Refusal as exc:
            print(json.dumps({
                "decision": "refused", "dispatch_allowed": False, "blocked_pre_dispatch": True,
                "reasons": [{"code": exc.code, "field": "role_matrix", "detail": exc.message}],
            }, indent=2, sort_keys=True))
            return 2
        if args.without_pack:
            for reason in result["reasons"]:
                reason["detail"] += " The --without-pack option leaves the method pack absent."
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["dispatch_allowed"] else 2

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
