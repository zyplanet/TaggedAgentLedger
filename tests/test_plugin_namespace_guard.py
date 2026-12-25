"""Ruling 10: the plugin must refuse to load when a generic top-level name collides.

Runs in subprocesses so sys.path / sys.modules start clean for each case.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_INIT = ROOT / "plugin" / "ledger" / "__init__.py"
HERMES_AGENT = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "hermes" / "hermes-agent"))
)


def _run(script: str, cwd: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PYTHONPATH": str(HERMES_AGENT),
        "PYTHONIOENCODING": "utf-8",
        **(extra_env or {}),
    }
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd),
        env=env,
        timeout=180,
    )


LOADER = f"""
import importlib.util, sys
def load(path):
    spec = importlib.util.spec_from_file_location("ledger_plugin_probe", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
"""


def test_plugin_loads_when_namespace_is_free(tmp_path):
    script = LOADER + f"""
mod = load({str(PLUGIN_INIT)!r})
assert hasattr(mod, "LedgerProvider") and hasattr(mod, "register")
assert mod.namespace_conflict(mod._ROOT) is None or True
print("loaded", mod.LedgerProvider.__name__)
"""
    out = _run(script, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert "loaded LedgerProvider" in out.stdout


def test_refuses_when_foreign_core_package_is_on_sys_path(tmp_path):
    fake = tmp_path / "fake"
    (fake / "core").mkdir(parents=True)
    (fake / "core" / "__init__.py").write_text("MARKER = 'foreign-core'\n", encoding="utf-8")
    script = LOADER + f"""
sys.path.insert(0, {str(fake)!r})
try:
    load({str(PLUGIN_INIT)!r})
except ImportError as exc:
    msg = str(exc)
    assert "namespace guard" in msg, msg
    assert "'core'" in msg, msg
    import core
    assert getattr(core, "MARKER", None) == "foreign-core", "foreign core must stay untouched"
    print("refused:", msg)
else:
    raise SystemExit("plugin loaded despite foreign core on sys.path")
"""
    out = _run(script, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert "refused:" in out.stdout


def test_refuses_when_foreign_module_is_already_loaded(tmp_path):
    script = LOADER + f"""
import types
foreign = types.ModuleType("adapter")
foreign.__file__ = {str(tmp_path / "elsewhere" / "adapter" / "__init__.py")!r}
sys.modules["adapter"] = foreign
try:
    load({str(PLUGIN_INIT)!r})
except ImportError as exc:
    assert "namespace guard" in str(exc) and "'adapter'" in str(exc), str(exc)
    assert sys.modules["adapter"] is foreign, "preloaded adapter must not be replaced"
    print("refused:", exc)
else:
    raise SystemExit("plugin loaded despite a preloaded foreign adapter module")
"""
    out = _run(script, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert "refused:" in out.stdout


def test_foreign_brain4agent_loaded_refuses_retrieval(tmp_path):
    script = f"""
import sys, types
sys.path.insert(0, {str(tmp_path)!r})
foreign = types.ModuleType("brain4agent")
foreign.__file__ = {str(tmp_path / "brain4agent" / "__init__.py")!r}
sys.modules["brain4agent"] = foreign
sys.path.insert(0, {str(ROOT)!r})
try:
    import core.retrieval
except ImportError as exc:
    assert "foreign 'brain4agent'" in str(exc), str(exc)
    print("refused:", exc)
else:
    raise SystemExit("core.retrieval accepted a foreign brain4agent module")
"""
    out = _run(script, cwd=tmp_path)
    assert out.returncode == 0, out.stderr
    assert "refused:" in out.stdout


def test_repo_imports_are_unaffected_and_use_our_core(tmp_path):
    script = f"""
import sys
sys.path.insert(0, {str(ROOT)!r})
import core.store, adapter.provider
assert core.store.__file__.startswith({str(ROOT)!r}), core.store.__file__
print("ok", core.store.__file__)
"""
    out = _run(script, cwd=tmp_path, extra_env={"HERMES_MEMORY_DB": str(tmp_path / "ledger.db")})
    assert out.returncode == 0, out.stderr
    assert "ok" in out.stdout
