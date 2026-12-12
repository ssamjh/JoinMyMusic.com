#!/usr/bin/env python3
"""Run the audio test suite in parallel, one process per test method.

Stdlib only. Run it from backend/audio inside the project image (tools/test.sh does that):

  python3 tools/run_tests.py [-j JOBS] [--timeout SECONDS] [PATTERN ...]

A PATTERN keeps the tests whose id contains it (for example "test_bridge" or "Listen").
Each test runs as `python3 -m unittest <id>`, so wall time is close to the slowest single
test. Tests use their own temporary directories and ephemeral ports, so they do not collide.
Exit status is 1 when any test fails or when none ran.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import traceback
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
FAILED_IMPORT = "unittest.loader._FailedTest"


def flatten(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def run_unit(test_id: str, timeout: float) -> dict:
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [str(TESTS), os.environ.get("PYTHONPATH")])))
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", test_id],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
        )
        output, code = proc.stdout.decode("utf-8", "replace"), proc.returncode
    except subprocess.TimeoutExpired as exc:
        output, code = (exc.stdout or b"").decode("utf-8", "replace") + f"\nTimed out after {timeout:.0f} s\n", 1
    return {
        "id": test_id,
        "seconds": time.monotonic() - started,
        "ok": code == 0,
        "skipped": code == 0 and re.search(r"skipped=\d+", output) is not None,
        "output": output,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("patterns", nargs="*", help="keep test ids containing any of these")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--timeout", type=float, default=300.0, help="per-test limit in seconds")
    args = parser.parse_args()

    started = time.monotonic()
    sys.path.insert(0, str(TESTS))
    results: list[dict] = []
    ids: list[str] = []
    for test in flatten(unittest.TestLoader().discover(str(TESTS))):
        test_id = test.id()
        if args.patterns and not any(pattern in test_id for pattern in args.patterns):
            continue
        if test_id.startswith(FAILED_IMPORT):
            try:
                test.debug()
            except Exception:
                results.append({"id": test_id, "seconds": 0.0, "ok": False, "skipped": False,
                                "output": traceback.format_exc()})
        else:
            ids.append(test_id)

    # Modules that hold the slowest tests go first, so they overlap with the rest.
    ids.sort(key=lambda test_id: test_id.split(".")[0] not in ("test_processing", "test_reconnect"))
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        results += pool.map(lambda test_id: run_unit(test_id, args.timeout), ids)
    wall = time.monotonic() - started

    modules: dict[str, list[dict]] = {}
    for result in results:
        modules.setdefault(result["id"].split(".")[0], []).append(result)
    print(f"{'module':<26}{'ok':>5}{'skip':>6}{'fail':>6}{'slowest':>10}  test")
    for name, items in sorted(modules.items()):
        slowest = max(items, key=lambda item: item["seconds"])
        failed = sum(not item["ok"] for item in items)
        skipped = sum(item["skipped"] for item in items)
        print(f"{name:<26}{len(items) - failed - skipped:>5}{skipped:>6}{failed:>6}"
              f"{slowest['seconds']:>9.1f}s  {slowest['id'].rsplit('.', 1)[-1]}")

    failures = [result for result in results if not result["ok"]]
    for result in failures:
        print(f"\n=== FAIL {result['id']} ({result['seconds']:.1f} s)\n{result['output'].rstrip()}")
    total = sum(result["seconds"] for result in results)
    print(f"\n{len(results)} tests, {len(failures)} failed, {sum(r['skipped'] for r in results)} skipped"
          f" in {wall:.1f} s wall ({total:.0f} s of test time, {args.jobs} jobs)")
    return 1 if failures or not results else 0


if __name__ == "__main__":
    raise SystemExit(main())
