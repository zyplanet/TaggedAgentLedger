"""Shared helpers for the T7-ISSUE1 independent acceptance probes (contract §3 B, §4 C).

Standalone scripts (``python3 <file>``), no pytest dependency required for the
probe body; several probes shell out to pytest for the "existing tests green"
checks.  Status vocabulary: PASS / FAIL / RED (prerequisite not delivered yet)
/ INFO.  Exit code 1 only when a FAIL was recorded.

Point the probes at another checkout with ``B7_REPO_ROOT=<native path>``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
_env_root = os.environ.get("B7_REPO_ROOT", "").strip()
if _env_root:
    ROOT = Path(_env_root)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def hermes_agent_dir() -> Path:
    appdata = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(os.environ.get("HERMES_AGENT_DIR", str(Path(appdata) / "hermes" / "hermes-agent")))


_HERMES_AGENT = hermes_agent_dir()
if _HERMES_AGENT.is_dir() and str(_HERMES_AGENT) not in sys.path:
    sys.path.append(str(_HERMES_AGENT))


class Recorder:
    def __init__(self, name: str) -> None:
        self.name = name
        self.rows: list[tuple[str, str, str]] = []

    def _add(self, status: str, check_id: str, detail: str) -> None:
        self.rows.append((status, check_id, detail))
        print(f"{status:5s} {check_id:30s} {detail}")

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

    def summary(self) -> tuple[int, int, int, int]:
        counts = {s: 0 for s in ("PASS", "FAIL", "RED", "INFO")}
        for status, _, _ in self.rows:
            counts[status] += 1
        print(
            f"SUMMARY {self.name}: pass={counts['PASS']} fail={counts['FAIL']} "
            f"red={counts['RED']} info={counts['INFO']} total={len(self.rows)}"
        )
        return counts["PASS"], counts["FAIL"], counts["RED"], counts["INFO"]


def emit_json(path: str | None, payload: dict) -> None:
    if path:
        Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def sqlite_ro(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{str(path).replace(os.sep, '/')}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def reset_retrieval_caches() -> None:
    """Drop retrieval's process-level tokenizer cache / env-dependent state."""
    try:
        from core import retrieval

        if hasattr(retrieval, "_CACHED_PAIR"):
            retrieval._CACHED_PAIR = None
    except Exception:
        pass


def backend_mod():
    try:
        import core._backend as bm  # type: ignore[attr-defined]

        return bm
    except Exception:
        return None


def artifact_present() -> bool:
    vend = ROOT / "vendor" / "ledger_core_rs"
    return vend.is_dir() and bool(
        list(vend.glob("ledger_core_rs*.pyd")) or list(vend.glob("ledger_core_rs*.so"))
    )


def force_python_backend():
    """Return (restore_fn, backend_module) after disabling the Rust artifact."""
    bm = backend_mod()
    if bm is None:
        return (lambda: None), None
    orig = getattr(bm, "artifact_candidates", None)
    if orig is None:
        return (lambda: None), bm
    bm.artifact_candidates = lambda: []
    if hasattr(bm, "reset_backend"):
        bm.reset_backend()

    def restore():
        bm.artifact_candidates = orig
        if hasattr(bm, "reset_backend"):
            bm.reset_backend()

    return restore, bm


def force_rust_backend():
    bm = backend_mod()
    if bm is None:
        return None
    if hasattr(bm, "reset_backend"):
        bm.reset_backend()
    backend = bm.backend()
    return backend if backend.probe() else None
