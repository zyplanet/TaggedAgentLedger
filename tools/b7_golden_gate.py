"""Release/CI entry for the batch7 golden suite (issue #4) + impl probes (issue #3).

Mount point for the release flow: run this alongside ``tools/release_gate.py``
before every release.  It chains:

  1. ``tests/golden/gen_golden.py --check``  — frozen golden artifact not stale
  2. ``pytest tests/golden -q``              — golden (both branches) + the seven
                                               semantic UTs + tie-boundary layers
                                               + Python/Rust cross-impl parity
  3. ``tests/acceptance/b7_impl/run_all.py`` — impl column / fallback / circuit
                                               breaker / perf-by-impl probes

Exit code 0 only when every step passes.  RED (prerequisite not delivered) is
reported by step 3 without failing on its own; step 2 fails on a missing Rust
backend by design (the cross-impl golden must never be skipped silently).

Usage:
    python3 tools/b7_golden_gate.py [--skip-probes] [--json OUT]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(cmd: list[str]) -> tuple[int, str]:
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out.strip()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-probes", action="store_true", help="skip the standalone #3 probes")
    ap.add_argument("--json", default="", help="write the step results JSON here")
    args = ap.parse_args(argv)
    steps: list[dict] = []
    py = sys.executable

    rc, out = _run([py, "tests/golden/gen_golden.py", "--check"])
    print(f"[1/3] golden artifact check rc={rc}\n{out}")
    steps.append({"step": "golden_artifact_check", "rc": rc, "out": out})

    rc2, out2 = _run([py, "-m", "pytest", "tests/golden", "-q"])
    print(f"[2/3] pytest tests/golden rc={rc2}\n{out2}")
    steps.append({"step": "pytest_golden", "rc": rc2, "out": out2})

    rc3 = 0
    if not args.skip_probes:
        rc3, out3 = _run([py, "tests/acceptance/b7_impl/run_all.py"])
        print(f"[3/3] b7 impl probes rc={rc3}\n{out3}")
        steps.append({"step": "b7_impl_probes", "rc": rc3, "out": out3})
    else:
        print("[3/3] skipped (--skip-probes)")

    if args.json:
        Path(args.json).write_text(
            json.dumps({"steps": steps}, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    failed = [s["step"] for s in steps if s["rc"] != 0]
    if failed:
        print("B7 GOLDEN GATE FAILED:", failed)
        return 1
    print("B7 GOLDEN GATE PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
