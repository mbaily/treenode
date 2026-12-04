"""High-throughput 100,000-seed fuzz campaign for cloning, snapshots, branches,
multi-client sync, and Python-vs-JS cross-engine parity.

    uv run python tools/fuzz_clone_snapshots_100k.py --seeds 100000 --jobs 12
    uv run python tools/fuzz_clone_snapshots_100k.py --seeds 1000 --jobs 12 --suite cloning

Runs the Python fuzzers directly via multiprocessing (bypassing pytest's
per-item collection overhead for 300,000+ seed executions) and shards the
Vitest Python-vs-JS parity suite across `--jobs` processes.
Run on the remote dev host (DEV_HOST.md), not the laptop.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import test_fuzz_clone_snapshots as M  # noqa: E402

PY_SUITES = {
    "cloning": M.test_fuzz_cloning,
    "snapshots": M.test_fuzz_snapshots,
    "sync": M.test_fuzz_clone_snapshot_sync,
}


def _run_py_batch(task: tuple[str, int, int]) -> tuple[int, list[tuple[int, str, str]]]:
    suite_name, lo, hi = task
    fn = PY_SUITES[suite_name]
    passed = 0
    failures: list[tuple[int, str, str]] = []
    for seed in range(lo, hi):
        try:
            fn(seed)
            passed += 1
        except BaseException as exc:
            tb = traceback.format_exc()
            first = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
            failures.append((seed, first, tb))
    return passed, failures


def _run_vitest_shard(lo: int, hi: int) -> tuple[int, int, str]:
    if lo > hi:
        return 0, 0, ""
    env = dict(os.environ, TREENODE_FUZZ_SEEDS=f"{lo}-{hi}", NO_COLOR="1")
    p = subprocess.run(
        ["npx", "vitest", "run", "src/lib/domain/clone_snapshot_fuzz.test.ts"],
        cwd=ROOT / "frontend",
        env=env,
        capture_output=True,
        text=True,
    )
    out = p.stdout + p.stderr
    if p.returncode == 0:
        return hi - lo + 1, 0, ""
    return 0, 1, f"===== vitest seeds {lo}-{hi} (exit {p.returncode})\n{out}\n"


def _norm_err(msg: str) -> str:
    msg = re.sub(r"seed=\d+ (?:step|rnd)=\d+", "seed=N step=M", msg)
    msg = re.sub(r"id=\d+", "id=N", msg)
    msg = re.sub(r"row=\{.+?\}", "row={...}", msg)
    msg = re.sub(r"positions=\[.+?\]", "positions=[...]", msg)
    return msg[:140]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=100_000)
    ap.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--batch", type=int, default=250)
    ap.add_argument("--suite", action="append", choices=["cloning", "snapshots", "sync", "parity"])
    ap.add_argument("--out", default="fuzz_100k.log")
    args = ap.parse_args()

    suites = args.suite or ["cloning", "snapshots", "sync", "parity"]
    total_failures = 0
    log_parts: list[str] = []

    for name in suites:
        t0 = time.time()
        if name == "parity":
            size = -(-args.seeds // args.jobs)
            ranges = [
                (i * size, min(args.seeds - 1, (i + 1) * size - 1))
                for i in range(args.jobs)
            ]
            with ThreadPoolExecutor(args.jobs) as ex:
                res = list(ex.map(lambda r: _run_vitest_shard(r[0], r[1]), ranges))
            passed = sum(x[0] for x in res)
            failed = sum(x[1] for x in res)
            for _, _, out in res:
                if out:
                    log_parts.append(out)
            total_failures += failed
            print(f"parity: {passed} passed, {failed} shard(s) failed ({time.time() - t0:.1f}s)", flush=True)
            continue

        batches = [
            (name, lo, min(args.seeds, lo + args.batch))
            for lo in range(0, args.seeds, args.batch)
        ]
        passed = 0
        failures: list[tuple[int, str, str]] = []
        with Pool(args.jobs) as pool:
            for p_cnt, f_list in pool.imap_unordered(_run_py_batch, batches):
                passed += p_cnt
                failures.extend(f_list)
        failures.sort(key=lambda x: x[0])
        total_failures += len(failures)
        elapsed = time.time() - t0
        rate = args.seeds / max(elapsed, 0.001)
        print(f"{name}: {passed} passed, {len(failures)} failed ({elapsed:.1f}s, {rate:.0f} seeds/s)", flush=True)
        if failures:
            counts = Counter(_norm_err(f[1]) for f in failures)
            for err, cnt in counts.most_common(15):
                ex_seed = next(f[0] for f in failures if _norm_err(f[1]) == err)
                print(f"   [{cnt:5d}x] (e.g. seed={ex_seed}) {err}", flush=True)
            seen_classes: set[str] = set()
            for seed, first, tb in failures:
                cls = _norm_err(first)
                if cls not in seen_classes:
                    seen_classes.add(cls)
                    log_parts.append(f"===== {name} seed={seed} ({first})\n{tb}\n")

    Path(ROOT / args.out).write_text("\n".join(log_parts))
    print(f"\nTotal failures: {total_failures}; sample tracebacks in {args.out}", flush=True)
    return 1 if total_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
