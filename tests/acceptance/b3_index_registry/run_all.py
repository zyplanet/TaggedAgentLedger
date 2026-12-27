"""batch3 IndexRegistry acceptance gate orchestrator (verifier-owned).

Runs, each in a fresh subprocess (venv python = gateway interpreter):
  G1  g1_cold4.py 1..N   (default N=3)  4-instance concurrent cold start
  G2  g2_degraded_residual.py           degraded-exit residual <= 7500ms
  G3  g3_refcount_single_flight.py      single-flight + refcount lifecycle
  G4  g4_overlay_incremental.py         overlay increments + no lock in scoring
  G5  g5_invariants.py                  unchanged DDL / phase_json / projection

Optional: --pytest (python3 -m pytest tests -q) and --gate (tools/release_gate.py).

Judge: PASS iff every gate exits 0.  Raw per-sample numbers are printed by
each gate and saved under tests/acceptance/b3_index_registry/_reports/<gate>.json.

Usage: python run_all.py [--runs 3] [--pytest] [--gate]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORTS = HERE / "_reports"


def run_one(name: str, args: list[str], python: str) -> dict:
    t0 = time.perf_counter()
    p = subprocess.run([python, str(HERE / args[0]), *args[1:]], capture_output=True, text=True,
                       timeout=600)
    el = time.perf_counter() - t0
    tail = "\n".join(p.stdout.strip().splitlines()[-40:])
    print(f"\n===== {name} exit={p.returncode} ({el:.1f}s)")
    print(tail)
    if p.stderr.strip():
        print("stderr:", "\n".join(p.stderr.strip().splitlines()[-10:]))
    REPORT = {"name": name, "exit": p.returncode, "seconds": round(el, 1),
              "stdout_tail": tail, "stderr_tail": p.stderr.strip().splitlines()[-5:]}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / f"{name}.json").write_text(json.dumps(REPORT, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    return REPORT


def main() -> int:
    args = sys.argv[1:]
    runs = 3
    if "--runs" in args:
        runs = int(args[args.index("--runs") + 1])
    py = os.environ.get("B3_PYTHON", sys.executable)
    repl_logs = (HERE / "replacement_logs.txt")
    results = []
    for i in range(1, runs + 1):
        results.append(run_one(f"g1_cold4_run{i}", ["g1_cold4.py", str(i)], py))
    results.append(run_one("g2_degraded_residual", ["g2_degraded_residual.py"], py))
    results.append(run_one("g3_refcount_single_flight", ["g3_refcount_single_flight.py"], py))
    results.append(run_one("g4_overlay_incremental", ["g4_overlay_incremental.py"], py))
    results.append(run_one("g5_invariants", ["g5_invariants.py"], py))
    if "--pytest" in args:
        p = subprocess.run([sys.executable, "-m", "pytest", "tests", "-q"],
                           cwd=str(Path(os.environ.get("B3_PYTHON_ROOT", "D:/hermes-workspace/hermes-memory"))),
                           capture_output=True, text=True, timeout=900)
        print("\n===== pytest exit", p.returncode, ":", p.stdout.strip().splitlines()[-1:])
        results.append({"name": "pytest", "exit": p.returncode,
                        "tail": p.stdout.strip().splitlines()[-1:]})
    if "--gate" in args:
        root = Path(os.environ.get("B3_PYTHON_ROOT", "D:/hermes-workspace/hermes-memory"))
        log = REPORTS / "release_gate.log"
        with open(log, "w", encoding="utf-8") as fh:
            p = subprocess.run([sys.executable, str(root / "tools" / "release_gate.py")],
                               cwd=str(root), stdout=fh, stderr=subprocess.STDOUT, timeout=900)
        print("\n===== release_gate exit", p.returncode, "log:", log)
        results.append({"name": "release_gate", "exit": p.returncode, "log": str(log)})

    ok = all(r["exit"] == 0 for r in results)
    summary = {"batch": "batch3 IndexRegistry", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "python": py, "pass": ok, "results": results}
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
    print("\nBATCH3 GATE:", "ALL PASS" if ok else "FAILED")
    for r in results:
        print(f"  {r['name']}: exit={r['exit']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
