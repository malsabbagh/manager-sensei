#!/usr/bin/env python3
"""Run unittest suites concurrently across isolated subprocesses.

Preserves exact unittest discovery, minimum test counts, required test IDs,
and optional skip prohibition while exploiting multi-core CI runners.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest


def _flatten(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def _parse_suite(raw: str) -> tuple[Path, str, int]:
    parts = raw.split(":")
    if len(parts) != 3:
        raise ValueError(f"Invalid --suite {raw!r}; expected ROOT:PATTERN:MIN_TESTS")
    root, pattern, minimum_raw = parts
    try:
        minimum = int(minimum_raw)
    except ValueError as exc:
        raise ValueError(f"Invalid minimum test count in --suite {raw!r}") from exc
    if minimum < 0:
        raise ValueError(f"Minimum test count must be >= 0 in --suite {raw!r}")
    return Path(root).resolve(), pattern, minimum


def _discover_suite(
    root: Path,
    pattern: str,
    *,
    excluded_modules: set[str],
    split_methods: set[str],
    isolated: bool = True,
) -> tuple[list[tuple[str, list[str], int]], set[str]]:
    discover_code = (
        "import json, sys, unittest\n"
        "root, pattern = sys.argv[1], sys.argv[2]\n"
        "loader = unittest.TestLoader()\n"
        "suite = loader.discover(root, pattern=pattern)\n"
        "if loader.errors:\n"
        "    sys.stderr.write('\\n'.join(loader.errors) + '\\n')\n"
        "    raise SystemExit(2)\n"
        "ids = []\n"
        "def flat(s):\n"
        "    for item in s:\n"
        "        if isinstance(item, unittest.TestSuite):\n"
        "            flat(item)\n"
        "        else:\n"
        "            ids.append(item.id())\n"
        "flat(suite)\n"
        "print(json.dumps(ids))\n"
    )
    cmd = [sys.executable]
    if isolated:
        cmd.append("-I")
    cmd.extend(["-c", discover_code, str(root), pattern])
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"Discovery failed in {root} ({pattern}):\n{proc.stderr}")
    discovered = json.loads(proc.stdout.strip().splitlines()[-1])
    loader_matched: set[str] = set()
    by_module: dict[str, list[str]] = {}
    all_ids: set[str] = set()
    pre_exclusion_count = 0
    for test_id in discovered:
        if "._FailedTest." in test_id:
            raise ValueError(f"Failed test discovery: {test_id}")
        pre_exclusion_count += 1
        module = test_id.split(".", 1)[0]
        if module in excluded_modules:
            loader_matched.add(module)
            continue
        by_module.setdefault(module, []).append(test_id)
        all_ids.add(test_id)
    tasks: list[tuple[str, list[str], int]] = []
    split_matched: set[str] = set()
    for module, ids in sorted(by_module.items()):
        sorted_ids = sorted(ids)
        if module in split_methods:
            split_matched.add(module)
            for test_id in sorted_ids:
                tasks.append((test_id, [test_id], 1))
        else:
            tasks.append((module, sorted_ids, len(sorted_ids)))
    return tasks, all_ids, pre_exclusion_count, loader_matched, split_matched


def _run_task(root: Path, label: str, target_ids: list[str], *, isolated: bool, forbid_skips: bool) -> dict:
    started = time.monotonic()
    runner_code = (
        "import json, sys, unittest\n"
        "root, targets = sys.argv[1], sys.argv[2:]\n"
        "sys.path.insert(0, root)\n"
        "class RecordingResult(unittest.TextTestResult):\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        super().__init__(*args, **kwargs)\n"
        "        self.executed_ids = []\n"
        "    def startTest(self, test):\n"
        "        self.executed_ids.append(test.id())\n"
        "        super().startTest(test)\n"
        "loader = unittest.TestLoader()\n"
        "suite = loader.loadTestsFromNames(targets)\n"
        "if loader.errors:\n"
        "    sys.stderr.write('\\n'.join(loader.errors) + '\\n')\n"
        "    print(json.dumps({'tests_run': 0, 'skipped': 0, 'failures': 0, 'errors': len(loader.errors), 'ok': False, 'executed_ids': []}))\n"
        "    raise SystemExit(2)\n"
        "result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2, resultclass=RecordingResult).run(suite)\n"
        "print(json.dumps({'tests_run': result.testsRun, 'skipped': len(result.skipped), "
        "'failures': len(result.failures), 'errors': len(result.errors), 'ok': result.wasSuccessful(), "
        "'executed_ids': result.executed_ids}))\n"
        "raise SystemExit(0 if result.wasSuccessful() else 1)\n"
    )
    cmd = [sys.executable]
    if isolated:
        cmd.append("-I")
    cmd.extend(["-c", runner_code, str(root), *target_ids])
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    elapsed = time.monotonic() - started
    payload = None
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if lines:
        try:
            payload = json.loads(lines[-1])
        except json.JSONDecodeError:
            payload = None
    ok = proc.returncode == 0 and isinstance(payload, dict) and payload.get("ok") is True
    tests_run = payload["tests_run"] if isinstance(payload, dict) else 0
    skipped = payload["skipped"] if isinstance(payload, dict) else 0
    executed_ids = payload.get("executed_ids", []) if isinstance(payload, dict) else []
    if not isinstance(executed_ids, list):
        executed_ids = []
    exact_match = (
        len(executed_ids) == len(target_ids)
        and sorted(executed_ids) == sorted(target_ids)
        and all("._FailedTest." not in tid for tid in executed_ids)
    )
    if forbid_skips and skipped > 0:
        ok = False
    if ok and (tests_run != len(target_ids) or not exact_match):
        ok = False
    stderr = proc.stderr
    if not exact_match and proc.returncode == 0:
        stderr += f"\n[ERROR] executed_ids mismatch for {label}: got={len(executed_ids)} expected={len(target_ids)}\n"
    return {
        "label": label,
        "ok": ok,
        "returncode": proc.returncode,
        "tests_run": tests_run,
        "expected_tests": len(target_ids),
        "skipped": skipped,
        "ids_verified": exact_match,
        "executed_ids": executed_ids,
        "elapsed_seconds": round(elapsed, 3),
        "stderr": stderr,
        "stdout": proc.stdout,
    }


def run_suites(
    suites: list[tuple[Path, str, int]],
    *,
    excluded_modules: set[str] | None = None,
    split_methods: set[str] | None = None,
    required_tests: set[str] | None = None,
    workers: int | None = None,
    isolated: bool = True,
    forbid_skips: bool = False,
) -> dict:
    excluded = excluded_modules or set()
    split = split_methods or set()
    required = required_tests or set()
    all_tasks: list[tuple[Path, str, list[str], int]] = []
    discovered_ids: set[str] = set()
    suite_counts: list[dict] = []
    matched_excluded: set[str] = set()
    matched_split: set[str] = set()
    for root, pattern, minimum in suites:
        tasks, ids, pre_count, ex_hits, sp_hits = _discover_suite(
            root, pattern, excluded_modules=excluded, split_methods=split, isolated=isolated
        )
        discovered_ids.update(ids)
        matched_excluded.update(ex_hits)
        matched_split.update(sp_hits)
        # MIN_TESTS is the post-exclusion minimum count for this suite.
        if len(ids) < minimum:
            raise ValueError(
                f"Suite {root}:{pattern} discovered {len(ids)} post-exclusion tests "
                f"({pre_count} pre-exclusion), below required minimum {minimum}"
            )
        suite_counts.append({
            "pattern": pattern,
            "pre_exclusion": pre_count,
            "discovered": len(ids),
            "minimum": minimum,
        })
        for label, target_ids, count in tasks:
            all_tasks.append((root, label, target_ids, count))
    unmatched_excluded = sorted(excluded - matched_excluded)
    if unmatched_excluded:
        raise ValueError(f"Excluded modules matched no discovered tests: {unmatched_excluded}")
    unmatched_split = sorted(split - matched_split)
    if unmatched_split:
        raise ValueError(f"Split modules matched no discovered tests: {unmatched_split}")
    missing = sorted(required - discovered_ids)
    if missing:
        raise ValueError(f"Missing required tests: {missing}")
    if not all_tasks:
        raise ValueError("No test tasks discovered")
    # Schedule split method tasks and largest modules first to minimize tail latency.
    all_tasks.sort(key=lambda item: (0 if item[1].count(".") >= 2 else 1, -item[3], item[1]))
    pool_size = min(max(os.cpu_count() or 2, 2), 4) if workers is None else max(1, workers)
    started = time.monotonic()
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        futures = {
            pool.submit(_run_task, root, label, target_ids, isolated=isolated, forbid_skips=forbid_skips): label
            for root, label, target_ids, _count in all_tasks
        }
        for future in as_completed(futures):
            row = future.result()
            results.append(row)
            status = "ok" if row["ok"] else f"FAIL(exit={row['returncode']},skipped={row['skipped']})"
            print(
                f"[{status}] {row['label']} ({row['tests_run']}/{row['expected_tests']} tests, {row['elapsed_seconds']:.1f}s)",
                flush=True,
            )
            if not row["ok"]:
                if row["stderr"]:
                    print(row["stderr"], flush=True)
                if row["stdout"]:
                    print(row["stdout"], flush=True)
    failures = [
        {"label": r["label"], "returncode": r["returncode"], "skipped": r["skipped"], "elapsed_seconds": r["elapsed_seconds"]}
        for r in sorted(results, key=lambda item: item["label"])
        if not r["ok"]
    ]
    total_run = sum(r["tests_run"] for r in results)
    total_skipped = sum(r["skipped"] for r in results)
    all_expected_ids = sorted(tid for _root, _label, target_ids, _count in all_tasks for tid in target_ids)
    all_executed_ids = sorted(tid for r in results for tid in r["executed_ids"])
    ids_verified = (
        len(all_executed_ids) == len(all_expected_ids)
        and all_executed_ids == all_expected_ids
    )
    summary = {
        "kind": "parallel_unittest_run",
        "ok": not failures and ids_verified and (not forbid_skips or total_skipped == 0),
        "workers": pool_size,
        "suites": suite_counts,
        "tasks": len(results),
        "tests_run": total_run,
        "executed_tests": len(all_executed_ids),
        "ids_verified": ids_verified,
        "skipped": total_skipped,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "failures": failures,
        "slowest": [
            {"label": r["label"], "elapsed_seconds": r["elapsed_seconds"]}
            for r in sorted(results, key=lambda item: -item["elapsed_seconds"])[:10]
        ],
    }
    print(json.dumps(summary, sort_keys=True), flush=True)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="append", required=True, help="ROOT:PATTERN:MIN_TESTS (post-exclusion minimum)")
    parser.add_argument("--exclude", action="append", default=[], help="Top-level module name to exclude")
    parser.add_argument("--split-methods", action="append", default=[], help="Module to run one test method per task")
    parser.add_argument("--require-test", action="append", default=[], help="Exact unittest ID that must be discovered and run")
    parser.add_argument("--workers", type=int, default=None, help="Maximum concurrent worker subprocesses")
    parser.add_argument("--no-isolated", action="store_true", help="Do not pass -I to test subprocesses")
    parser.add_argument("--forbid-skips", action="store_true", help="Fail closed if any test is skipped")
    args = parser.parse_args(argv)
    suites = [_parse_suite(raw) for raw in args.suite]
    summary = run_suites(
        suites,
        excluded_modules=set(args.exclude),
        split_methods=set(args.split_methods),
        required_tests=set(args.require_test),
        workers=args.workers,
        isolated=not args.no_isolated,
        forbid_skips=args.forbid_skips,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
