"""M4 host-chain integration: real MemoryManager + installed plugin in an isolated home."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_APPDATA = os.environ.get("LOCALAPPDATA") or str(Path.home())
HERMES_AGENT = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(_APPDATA) / "hermes" / "hermes-agent"))
)
SCRATCH_BASE = Path(
    os.environ.get(
        "HERMES_SCRATCH_BASE",
        str(Path(_APPDATA) / "hermes" / "cache" / "scratch"),
    )
)
CHECK_SCRIPT = ROOT / "tests" / "e2e" / "m4_host_chain_check.py"

sys.path.insert(0, str(ROOT / "plugin"))
import install as plugin_install  # noqa: E402


def _hermes_python() -> str | None:
    cand = os.environ.get("HERMES_PYTHON") or shutil.which("python")
    if not cand:
        return None
    probe_home = SCRATCH_BASE / f"_probe_home_{os.getpid()}"
    try:
        probe = subprocess.run(
            [cand, "-c", f"import sys; sys.path.insert(0, r'{HERMES_AGENT}'); import agent.memory_manager"],
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "HERMES_HOME": str(probe_home)},
        )
    finally:
        shutil.rmtree(probe_home, ignore_errors=True)
    return cand if probe.returncode == 0 else None


@pytest.mark.skipif(
    not SCRATCH_BASE.parent.parent.parent.parent.is_dir(), reason="Hermes scratch base missing"
)


def _real_ledger_marker_count(marker: str) -> int:
    """Rows in the real default store carrying this fixture's marker text.

    The real store legitimately exists on an activated machine (and older runs
    may already contain the marker), so the contract is that *this* run does not
    add any: counts are compared before/after the subprocess.
    """
    import sqlite3

    real = Path(os.environ.get("LOCALAPPDATA", ""), "hermes-memory", "ledger.db")
    if not real.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{real}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE text LIKE ?", (f"%{marker}%",)
        ).fetchone()
    except sqlite3.Error:
        return 0
    finally:
        conn.close()
    return int(row[0]) if row else 0


def test_host_chain_anchors_carrier_from_row_id(tmp_path):
    py = _hermes_python()
    if py is None:
        pytest.skip("no interpreter here can import agent.memory_manager (need the Hermes venv python)")

    case = SCRATCH_BASE / "m4_host_chain"
    if case.exists():
        shutil.rmtree(case, ignore_errors=True)
    home = case / "hermes-home"
    home.mkdir(parents=True)
    target = plugin_install.install(home)
    assert (target / "cron" / "ledger_archive.py").is_file()

    db = tmp_path / "ledger.db"
    env = {
        **os.environ,
        "HERMES_HOME": str(home),
        "HERMES_MEMORY_DB": str(db),
        "HERMES_AGENT_DIR": str(HERMES_AGENT),
        "PYTHONIOENCODING": "utf-8",
    }
    before_marker_rows = _real_ledger_marker_count("主库使用 MySQL 8，端口 3306，主从延迟上限 2 秒")
    out = subprocess.run(
        [py, str(CHECK_SCRIPT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=240,
        cwd=str(home),
    )
    try:
        assert out.returncode == 0, f"stdout:\n{out.stdout}\nstderr:\n{out.stderr}"
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        assert payload["carrier"] == "77"
        assert payload["carry_has_mysql"] is True
        assert payload["released_by_compaction"] is True
        assert payload["reconcile_idempotent"] is True
        assert payload["reinjected_after_release"] is True
        assert payload["anchor_rate"] == 1.0, payload["anchor"]
        assert _real_ledger_marker_count("主库使用 MySQL 8，端口 3306，主从延迟上限 2 秒") == before_marker_rows
    finally:
        shutil.rmtree(case, ignore_errors=True)
