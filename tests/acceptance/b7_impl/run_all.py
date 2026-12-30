"""Run all batch7 #3 acceptance probes and aggregate their summaries.

Usage:
    python3 tests/acceptance/b7_impl/run_all.py [--json-dir DIR]

Exit code: 0 when no probe reported FAIL (RED = prerequisite not delivered yet,
which is expected on the baseline and does not fail the run); 1 when any FAIL.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROBES = ("p1_impl_schema.py", "p2_fallback.py", "p3_perf_gate.py")
SUMMARY_RE = re.compile(r"^SUMMARY (\S+): pass=(\d+) fail=(\d+) red=(\d+) info=(\d+) total=(\d+)$")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_dir = None
    if "--json-dir" in argv:
        json_dir = Path(argv[argv.index("--json-dir") + 1])
        json_dir.mkdir(parents=True, exist_ok=True)
    totals = {"pass": 0, "fail": 0, "red": 0, "info": 0}
    details: list[dict] = []
    for probe in PROBES:
        cmd = [sys.executable, str(HERE / probe)]
        if json_dir is not None:
            cmd += ["--json", str(json_dir / probe.replace(".py", ".json"))]
        print(f"===== {probe} =====")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        print(proc.stdout, end="")
        if proc.stderr.strip():
            print(proc.stderr, end="")
        match = None
        for line in proc.stdout.splitlines():
            m = SUMMARY_RE.match(line.strip())
            if m:
                match = m
        if match:
            for key, idx in (("pass", 2), ("fail", 3), ("red", 4), ("info", 5)):
                totals[key] += int(match.group(idx))
            details.append(
                {
                    "probe": match.group(1),
                    "pass": int(match.group(2)),
                    "fail": int(match.group(3)),
                    "red": int(match.group(4)),
                    "info": int(match.group(5)),
                    "rc": proc.returncode,
                }
            )
        else:
            totals["fail"] += 1
            details.append({"probe": probe, "error": "no SUMMARY line", "rc": proc.returncode})
    print("===== aggregate =====")
    print(json.dumps({"totals": totals, "probes": details}, ensure_ascii=False))
    return 1 if totals["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
