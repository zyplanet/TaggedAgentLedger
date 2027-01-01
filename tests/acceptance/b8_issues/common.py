"""Shared helpers for the batch8 (#6/#7/#8) independent acceptance probes.

Every probe imports this first; the repo under test is ``B8_REPO_ROOT`` (env)
or the worktree containing this file when unset.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def repo_root() -> Path:
    raw = os.environ.get("B8_REPO_ROOT")
    if raw:
        return Path(raw).resolve()
    return Path(__file__).resolve().parents[3]


ROOT = repo_root()


def hermes_agent_dir() -> Path | None:
    env = os.environ.get("HERMES_AGENT_DIR")
    if env and Path(env).is_dir():
        return Path(env)
    cand = Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "hermes-agent"
    return cand if cand.is_dir() else None


def prepare_sys_path() -> None:
    """Repo first (adapter/core/service), then Hermes host agent modules."""
    root = str(ROOT)
    if root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)
    agent = hermes_agent_dir()
    if agent is not None and str(agent) not in sys.path:
        sys.path.append(str(agent))


class Recorder:
    def __init__(self, name: str) -> None:
        self.name = name
        self.rows: list[dict] = []

    def _add(self, status: str, cid: str, msg: str) -> None:
        self.rows.append({"status": status, "id": cid, "msg": msg})
        print(f"{status:<5} {cid:<28} {msg}", flush=True)

    def ok(self, cid: str, msg: str = "") -> None:
        self._add("PASS", cid, msg)

    def fail(self, cid: str, msg: str = "") -> None:
        self._add("FAIL", cid, msg)

    def red(self, cid: str, msg: str = "") -> None:
        self._add("RED", cid, msg)

    def info(self, cid: str, msg: str = "") -> None:
        self._add("INFO", cid, msg)

    def check(self, cid: str, cond: bool, msg: str = "") -> bool:
        if cond:
            self.ok(cid, msg)
        else:
            self.fail(cid, msg)
        return bool(cond)

    def summary(self) -> tuple[int, int, int, int]:
        p = sum(1 for r in self.rows if r["status"] == "PASS")
        f = sum(1 for r in self.rows if r["status"] == "FAIL")
        red = sum(1 for r in self.rows if r["status"] == "RED")
        info = sum(1 for r in self.rows if r["status"] == "INFO")
        print(
            f"SUMMARY {self.name}: pass={p} fail={f} red={red} info={info} total={len(self.rows)}",
            flush=True,
        )
        return p, f, red, info


def emit_json(path: str | None, payload: dict) -> None:
    if path:
        Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
