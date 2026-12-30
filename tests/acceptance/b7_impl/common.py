"""Shared plumbing for the batch7 #3 independent acceptance probes.

Probes are standalone scripts (``python3 <file>``), no pytest dependency, so the
Hermes venv python (production-like, no pytest) can run them too.

Status vocabulary:

  PASS  check satisfied
  FAIL  check violated (delivered feature is wrong) -> exit 1
  RED   prerequisite not delivered yet (e.g. Rust artifact / impl column
        missing) -> exit 0 with a RED count, must be re-run after delivery
  INFO  observation recorded for the report (never a pass/fail)

Each probe prints its own ``PASS/FAIL/RED/INFO <id> <detail>`` lines and a
``SUMMARY`` line; ``run_all.py`` runs the three probes and aggregates.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
# Verification hook: point the probes at another checkout/worktree (e.g. a
# feature branch before it is merged) without copying the probe files.
_env_root = os.environ.get("B7_REPO_ROOT", "").strip()
if _env_root:
    ROOT = Path(_env_root)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ALLOWED_IMPLS = ("", "python", "rust", "fallback-import", "fallback-abi", "fallback-error")


class Recorder:
    def __init__(self, name: str) -> None:
        self.name = name
        self.rows: list[tuple[str, str, str]] = []

    def _add(self, status: str, check_id: str, detail: str) -> None:
        self.rows.append((status, check_id, detail))
        print(f"{status:5s} {check_id:28s} {detail}")

    def ok(self, check_id: str, detail: str = "") -> None:
        self._add("PASS", check_id, detail)

    def fail(self, check_id: str, detail: str) -> None:
        self._add("FAIL", check_id, detail)

    def red(self, check_id: str, detail: str) -> None:
        self._add("RED", check_id, detail)

    def info(self, check_id: str, detail: str) -> None:
        self._add("INFO", check_id, detail)

    def check(self, check_id: str, cond: bool, detail: str = "", *, red: bool = False) -> bool:
        if cond:
            self.ok(check_id, detail)
            return True
        if red:
            self.red(check_id, detail)
        else:
            self.fail(check_id, detail)
        return False

    def summary(self) -> tuple[int, int, int]:
        counts = {s: 0 for s in ("PASS", "FAIL", "RED", "INFO")}
        for status, _, _ in self.rows:
            counts[status] += 1
        print(
            f"SUMMARY {self.name}: pass={counts['PASS']} fail={counts['FAIL']} "
            f"red={counts['RED']} info={counts['INFO']} total={len(self.rows)}"
        )
        return counts["PASS"], counts["FAIL"], counts["RED"]


def backend_module():
    try:
        import core._backend as bm  # type: ignore[attr-defined]

        return bm
    except Exception:
        return None


def rust_artifact_present() -> bool:
    vend = ROOT / "vendor" / "ledger_core_rs"
    if not vend.is_dir():
        return False
    return bool(list(vend.glob("ledger_core_rs*.pyd")) or list(vend.glob("ledger_core_rs*.so")))


def impl_allowed(value) -> bool:
    return str(value) in ALLOWED_IMPLS


def hits_equal(a, b) -> tuple[bool, str]:
    """id + float bit-exact comparison of two ranking lists."""
    if len(a) != len(b):
        return False, f"len {len(a)} != {len(b)}"
    for i, ((ida, sa), (idb, sb)) in enumerate(zip(a, b, strict=True)):
        if str(ida) != str(idb):
            return False, f"rank {i} id {ida} != {idb}"
        if float(sa).hex() != float(sb).hex():
            return False, f"rank {i} ({ida}) score {float(sa).hex()} != {float(sb).hex()}"
    return True, ""


def emit_json(path: str | None, payload: dict) -> None:
    if path:
        Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
