"""Run the randomized test suites over many seeds in parallel (a fuzz campaign).

    uv run python tools/fuzz_campaign.py --seeds 2600 --jobs 12
    uv run python tools/fuzz_campaign.py --seeds 2600 tests/test_random_ops.py

Each test file is split into --jobs pytest processes (TREENODE_FUZZ_SHARD), all
using TREENODE_FUZZ_SEEDS (see tests/conftest.py:fuzz_seeds). Failing test ids
(they carry the seed) are printed at the end and written to --out.
Run it on the dev host (DEV_HOST.md), not the laptop.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUITES = [
    "tests/test_random_ops.py",
    "tests/test_fuzz_state_machine.py",
    "tests/test_sync_fuzz.py",
    "tests/test_remote_sync.py::test_tui_sync_command_fuzz",
    "tests/test_remote_sync.py::test_replica_restart_after_lost_push_fuzz",
    "tests/test_fuzz_formats.py",
    "tests/test_fuzz_json_export.py",
    "tests/test_fuzz_backup.py",
    "tests/test_fuzz_clone_snapshots.py",
    "tests/test_fuzz_planner.py",
    "tests/test_ui_random.py",
    "tests/test_headless_fuzz.py",
    "frontend/src/lib/domain/fuzz_parity.test.ts",
    "frontend/src/lib/domain/planner_fuzz_parity.test.ts",
    "frontend/src/lib/domain/clone_snapshot_fuzz.test.ts",
    "frontend/src/lib/json_io_fuzz.test.ts",
]


def seed_range(seeds: str) -> tuple[int, int]:
    if "-" in seeds:
        a, b = seeds.split("-", 1)
        return int(a), int(b)
    return 0, int(seeds) - 1


def run_vitest_shard(path: str, seeds: str, i: int, n: int) -> tuple[int, str]:
    """A frontend parity suite: shard i gets a contiguous slice of the seeds."""
    a, b = seed_range(seeds)
    size = -(-(b - a + 1) // n)
    lo, hi = a + i * size, min(b, a + (i + 1) * size - 1)
    if lo > hi:
        return 5, ""
    env = dict(os.environ, TREENODE_FUZZ_SEEDS=f"{lo}-{hi}", NO_COLOR="1")
    p = subprocess.run(
        ["npx", "vitest", "run", str(Path(path).relative_to("frontend"))],
        cwd=ROOT / "frontend", env=env, capture_output=True, text=True,
    )
    out = p.stdout + p.stderr
    # summarize like pytest so main() can count (seeds, not vitest chunks)
    summary = "" if p.returncode else f"{hi - lo + 1} passed\n"
    for m in re.finditer(r"^ FAIL\s+(\S+.*)$", out, re.M):
        summary += f"FAILED {m.group(1).strip()} (seeds {lo}-{hi})\n"
    if p.returncode and "FAILED" not in summary:
        summary += f"FAILED {path} (seeds {lo}-{hi}): exit {p.returncode}\n"
    return (1 if p.returncode else 0), summary + (out.replace("passed", "ok") if p.returncode else "")


def run_shard(path: str, seeds: str, i: int, n: int) -> tuple[int, str]:
    if path.endswith(".test.ts"):
        return run_vitest_shard(path, seeds, i, n)
    env = dict(os.environ, TREENODE_FUZZ_SEEDS=seeds, TREENODE_FUZZ_SHARD=f"{i}/{n}")
    p = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--tb=short", "-rf", path],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    return p.returncode, p.stdout + p.stderr


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("suites", nargs="*", default=SUITES)
    ap.add_argument("--seeds", default="2600", help='"N" (0..N-1) or "A-B"')
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--out", default="fuzz_campaign.log")
    a = ap.parse_args()
    failed: list[str] = []
    log: list[str] = []
    for path in a.suites:
        t0 = time.time()
        with ThreadPoolExecutor(a.jobs) as ex:
            results = list(ex.map(lambda i: run_shard(path, a.seeds, i, a.jobs), range(a.jobs)))
        passed = 0
        bad = []
        for code, out in results:
            passed += sum(int(m) for m in re.findall(r"(\d+) passed", out))
            bad += re.findall(r"^FAILED (.+)$", out, re.M)
            if code not in (0, 1, 5):  # 5 = nothing collected in this shard
                bad.append(f"{path} shard exit {code}")
            if code != 0 and code != 5:
                log.append(f"===== {path}\n{out}")
        failed += bad
        print(f"{path}: {passed} passed, {len(bad)} failed ({time.time() - t0:.0f}s)", flush=True)
        for b in bad:
            print(f"   FAILED {b}", flush=True)
    Path(ROOT / a.out).write_text("\n".join(log))
    print(f"\n{len(failed)} failures; details in {a.out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
