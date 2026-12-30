"""Plugin install + loader discovery in an isolated HERMES_HOME (M2 exit check).

The isolated home must live inside the Hermes tree (launcher behaviour outside
it: >60 s install branch, per the G1 probe notes), so this test creates
``.../profiles/dev/cache/scratch/...`` and skips when that base is absent.
The loader itself needs the Hermes interpreter (the one that can import
``plugins.memory``), which is ``python`` on this machine.
"""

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
CHECK_SCRIPT = ROOT / "tests" / "e2e" / "plugin_isolated_check.py"


def _hermes_python() -> str | None:
    cand = os.environ.get("HERMES_PYTHON") or shutil.which("python")
    if not cand:
        return None
    probe_home = SCRATCH_BASE / f"_probe_home_{os.getpid()}"
    try:
        probe = subprocess.run(
            [cand, "-c", "import sys; sys.path.insert(0, r'%s'); import plugins.memory" % HERMES_AGENT],
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "HERMES_HOME": str(probe_home)},
        )
    finally:
        shutil.rmtree(probe_home, ignore_errors=True)
    return cand if probe.returncode == 0 else None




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


def test_install_refuses_real_profile_home():
    sys.path.insert(0, str(ROOT / "plugin"))
    import install as plugin_install

    assert plugin_install.is_real_profile_home(Path(r"C:\Users\x\AppData\Local\hermes")) is True
    assert plugin_install.is_real_profile_home(Path(r"C:\Users\x\AppData\Local\hermes\profiles\dev")) is True
    assert plugin_install.is_real_profile_home(Path(r"C:\Users\x\AppData\Local\hermes\profiles\dev\cache\scratch\case\hermes-home")) is False
    with pytest.raises(PermissionError):
        plugin_install.install(r"C:\Users\x\AppData\Local\hermes\profiles\dev")


def test_plugin_init_is_ast_recognisable():
    """The loader's AST fallback must see a MemoryProvider contract, not just a comment."""
    import ast

    tree = ast.parse((ROOT / "plugin" / "ledger" / "__init__.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", None) == "register_memory_provider"
    ]
    assert calls, "plugin/ledger/__init__.py must call register_memory_provider(...)"


@pytest.mark.skipif(not SCRATCH_BASE.parent.parent.parent.parent.is_dir(), reason="Hermes scratch base missing")
def test_loader_discovers_and_runs_provider_in_isolated_home(tmp_path):
    py = _hermes_python()
    if py is None:
        pytest.skip("no interpreter here can import plugins.memory (need the Hermes venv python)")
    if not HERMES_AGENT.is_dir():
        pytest.skip("hermes-agent source tree not found")

    sys.path.insert(0, str(ROOT / "plugin"))
    import install as plugin_install

    case = SCRATCH_BASE / "m2_plugin_loader_test"
    if case.exists():
        shutil.rmtree(case, ignore_errors=True)
    home = case / "hermes-home"
    home.mkdir(parents=True)
    target = plugin_install.install(home)
    assert (target / "__init__.py").is_file()
    assert (target / "core" / "store.py").is_file()
    assert (target / "adapter" / "provider.py").is_file()
    assert (target / "vendor" / "brain4agent" / "tokenize.py").is_file()
    # contract A8: the shipped Rust kernel artifact (and its checksum) travel
    # with vendor/** into the staged plugin
    assert (target / "vendor" / "ledger_core_rs" / "ledger_core_rs.abi3.pyd").is_file()
    assert (target / "vendor" / "ledger_core_rs" / "SHA256SUMS").is_file()
    # contract C5.4: the vendored jieba (0.42.1) travels with vendor/** too
    assert (target / "vendor" / "jieba" / "__init__.py").is_file()
    assert (target / "vendor" / "jieba" / "dict.txt").is_file()
    assert (target / "vendor" / "jieba" / "LICENSE").is_file()
    assert (target / "vendor" / "jieba" / "finalseg" / "__init__.py").is_file()

    db = tmp_path / "ledger.db"
    env = {
        **os.environ,
        "HERMES_HOME": str(home),
        "HERMES_MEMORY_DB": str(db),
        "HERMES_AGENT_DIR": str(HERMES_AGENT),
        "PYTHONIOENCODING": "utf-8",
    }
    before_marker_rows = _real_ledger_marker_count("插件工具写入的一条事实")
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
        assert payload["loaded"] == "LedgerProvider"
        assert payload["injected_count"] >= 1
        assert payload["stats_memories"] >= 1
        assert payload["tokenizer"] in ("bigram", "jieba")  # jieba optional in the probing interpreter
        assert db.exists()
        # the real default store must still not exist
        assert _real_ledger_marker_count("插件工具写入的一条事实") == before_marker_rows
    finally:
        shutil.rmtree(case, ignore_errors=True)
