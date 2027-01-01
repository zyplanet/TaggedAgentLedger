"""OPS-FIX ①: two plugin copies (default home + orchestrator home) loaded in the
SAME Python process under ``LEDGER_TRANSPORT=service`` must both import and
register independently — no namespace guard, no top-level ``core``/``adapter``
occupation, no plugin-root ``sys.path`` injection, no jieba import — and both
providers must reach the same loopback service over real IPC.

Every scenario runs in a fresh subprocess so ``sys.path`` / ``sys.modules`` are
clean (the pytest process itself has the repo root on ``sys.path``).
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_INIT = ROOT / "plugin" / "ledger" / "__init__.py"
_APPDATA = os.environ.get("LOCALAPPDATA") or str(Path.home())
HERMES_AGENT = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(_APPDATA) / "hermes" / "hermes-agent"))
)
THIN_FILES = (
    ROOT / "adapter" / "service_provider.py",
    ROOT / "adapter" / "service_client.py",
    ROOT / "adapter" / "tool_schemas.py",
)


def _copy_plugin(dest: Path) -> Path:
    """Installed-style plugin tree: __init__.py + adapter/*.py (service mode)."""
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PLUGIN_INIT, dest / "__init__.py")
    ad = dest / "adapter"
    ad.mkdir(exist_ok=True)
    for src in (ROOT / "adapter").glob("*.py"):
        shutil.copy2(src, ad / src.name)
    return dest


def _start_service(tmp_path: Path):
    """Real loopback service subprocess (production entry point) on a tmp DB."""
    svc_dir = tmp_path / "svc_state"
    svc_dir.mkdir()
    db = tmp_path / "ledger.db"
    env = {**os.environ}
    env.pop("LEDGER_SERVICE_JSON", None)
    env.pop("LEDGER_TRANSPORT", None)
    env.pop("LEDGER_TOKENIZER_BRANCH", None)
    env["HERMES_MEMORY_DB"] = str(db)
    env["HERMES_MEMORY_HOME"] = str(tmp_path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    py_path = [str(ROOT)]
    if HERMES_AGENT.is_dir():
        py_path.append(str(HERMES_AGENT))
    env["PYTHONPATH"] = os.pathsep.join(py_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "service", "--port", "0", "--state-dir", str(svc_dir)],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    sj = svc_dir / "service.json"
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise RuntimeError(f"service exited: {proc.returncode}\n{err.decode('utf-8', 'replace')}")
        if sj.is_file():
            try:
                info = json.loads(sj.read_text(encoding="utf-8"))
                if int(info.get("port") or 0) > 0:
                    return proc, sj, db
            except Exception:
                pass
        time.sleep(0.05)
    proc.kill()
    raise RuntimeError("service.json not published")


def _child_env(sj: Path, tmp_path: Path, transport: str = "service") -> dict:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("LEDGER_") and not k.startswith("HERMES_MEMORY")
    }
    env["PYTHONPATH"] = str(HERMES_AGENT)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HERMES_MEMORY_DB"] = str(tmp_path / "unused.db")
    env["HERMES_MEMORY_HOME"] = str(tmp_path)
    if transport == "service":
        env["LEDGER_TRANSPORT"] = "service"
        env["LEDGER_SERVICE_JSON"] = str(sj)
    elif transport == "inproc":
        env["LEDGER_TRANSPORT"] = "inproc"
    return env


_TWO_HOME_PROBE = r'''
import importlib.util, json, os, sys

init_a, init_b, order_arg, db_path, sj_path = sys.argv[1:6]
order = order_arg.split(",")
dir_a, dir_b = os.path.dirname(init_a), os.path.dirname(init_b)
sys_path_before = list(sys.path)
mods_before = set(sys.modules)

def load(name, init, d):
    spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[d])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

NAMES = {"a": ("home_default_ledger", init_a, dir_a), "b": ("home_orch_ledger", init_b, dir_b)}
mods = {}
for key in order:
    name, init, d = NAMES[key]
    mods[key] = load(name, init, d)

new_tops = sorted({m.split(".")[0] for m in set(sys.modules) - mods_before})
bad = sorted(set(new_tops) & {"core", "adapter", "service", "brain4agent", "vendor", "jieba"})
sys_path_after = list(sys.path)

class Ctx:
    def __init__(self):
        self.providers = []
    def register_memory_provider(self, p):
        self.providers.append(p)

providers = {}
for key in order:
    ctx = Ctx()
    mods[key].register(ctx)
    assert len(ctx.providers) == 1, (key, ctx.providers)
    providers[key] = ctx.providers[0]

pa, pb = providers["a"], providers["b"]
assert type(pa).__name__ == "ServiceLedgerProvider", type(pa).__name__
assert type(pb).__name__ == "ServiceLedgerProvider", type(pb).__name__
assert pa is not pb
assert type(pa) is type(pb) or type(pa).__name__ == type(pb).__name__

out = {"order": order, "new_top_modules": new_tops, "bad_tops": bad,
       "sys_path_unchanged": sys_path_before == sys_path_after,
       "jieba_loaded": "jieba" in sys.modules,
       "plugins_on_sys_path": [p for p in sys.path if p in (dir_a, dir_b)]}

# both clients reach the same real service over loopback IPC
for key, p in (("a", pa), ("b", pb)):
    assert p.is_available(), (key, p.unavailable_reason())
    p.initialize("sess-" + key, hermes_home=os.path.dirname(os.path.dirname(os.path.dirname(
        NAMES[key][2]))), agent_context="cli")
    assert p._instance, (key, "no instance id")
out["instances"] = [pa._instance, pb._instance]
assert pa._instance != pb._instance

add = json.loads(pa.handle_tool_call("memory_add", {
    "kind": "fact", "tags": ["project:alpha"], "text": "契约 测试 部署 脚本 日志"}))
assert add.get("ok") is True, add
# provider B (other home copy) sees the row written by provider A
found = json.loads(pb.handle_tool_call("memory_search", {"query": "部署 脚本 日志"}))
out["search_count"] = int(found.get("count") or 0)
assert out["search_count"] >= 1, found
pref = pa.prefetch("部署 脚本 日志", session_id="sess-a")
out["prefetch_type"] = type(pref).__name__
assert isinstance(pref, str)
stats = json.loads(pb.handle_tool_call("memory_stats", {}))
out["stats_db_path"] = stats.get("db_path")
out["stats_memories"] = stats.get("memories")
assert str(stats.get("db_path") or "").replace("\\", "/").endswith("ledger.db")
assert int(stats.get("memories") or 0) >= 1
print("PROBE_JSON=" + json.dumps(out, ensure_ascii=False))
'''


@pytest.mark.parametrize("order", ["a,b", "b,a"])
def test_two_home_plugin_copies_load_and_register_in_one_process(tmp_path, order):
    pytest.importorskip("agent.memory_provider")
    if not HERMES_AGENT.is_dir():
        pytest.skip("hermes-agent source tree not found")
    tree_a = _copy_plugin(tmp_path / "home_default" / "plugins" / "ledger")
    tree_b = _copy_plugin(tmp_path / "home_orch" / "plugins" / "ledger")
    proc, sj, db = _start_service(tmp_path)
    try:
        probe = tmp_path / f"probe_{order.replace(',', '_')}.py"
        probe.write_text(_TWO_HOME_PROBE, encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(probe), str(tree_a / "__init__.py"), str(tree_b / "__init__.py"),
             order, str(db), str(sj)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(tmp_path), env=_child_env(sj, tmp_path), timeout=300,
        )
        assert out.returncode == 0, (out.stdout + "\n" + out.stderr)
        payload = None
        for line in (out.stdout or "").splitlines():
            if line.startswith("PROBE_JSON="):
                payload = json.loads(line.split("=", 1)[1])
        assert payload is not None, out.stdout
        assert payload["bad_tops"] == [], payload
        assert payload["sys_path_unchanged"] is True, payload
        assert payload["plugins_on_sys_path"] == [], payload
        assert payload["jieba_loaded"] is False, payload
        assert payload["instances"][0] and payload["instances"][1]
        assert payload["instances"][0] != payload["instances"][1]
        assert payload["search_count"] >= 1, payload
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_inproc_mode_still_refuses_a_second_copy_via_namespace_guard(tmp_path):
    """The inproc path must keep the namespace guard (not deleted by the fix)."""
    tree_a = tmp_path / "home_a" / "plugins" / "ledger"
    tree_b = tmp_path / "home_b" / "plugins" / "ledger"
    for tree in (tree_a, tree_b):
        (tree / "core").mkdir(parents=True)
        (tree / "adapter").mkdir(parents=True)
        (tree / "core" / "store.py").write_text("", encoding="utf-8")
        (tree / "adapter" / "provider.py").write_text("", encoding="utf-8")
        shutil.copy2(PLUGIN_INIT, tree / "__init__.py")
    script = textwrap.dedent(f"""
        import importlib.util, sys, types
        fake = types.ModuleType("core")
        fake.__file__ = {str(tree_a / 'core' / '__init__.py')!r}
        sys.modules["core"] = fake
        spec = importlib.util.spec_from_file_location("probe_second_inproc", {str(tree_b / '__init__.py')!r})
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except ImportError as exc:
            msg = str(exc)
            assert "namespace guard" in msg, msg
            assert "'core'" in msg, msg
            print("REFUSED=" + msg)
        else:
            raise SystemExit("inproc second copy loaded despite namespace conflict")
    """)
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8",
        errors="replace", cwd=str(tmp_path), env=_child_env(tmp_path / "unused.json", tmp_path, "inproc"),
        timeout=120,
    )
    assert out.returncode == 0, out.stdout + "\n" + out.stderr
    assert "REFUSED=" in out.stdout


def test_service_mode_bare_module_load_is_also_namespace_clean(tmp_path):
    """A bare ``spec_from_file_location`` load (no package context, repo layout)
    in service mode must also stay free of sys.path / top-level names."""
    script = textwrap.dedent(f"""
        import importlib.util, json, sys
        before_path = list(sys.path)
        before_mods = set(sys.modules)
        spec = importlib.util.spec_from_file_location("bare_ledger_probe", {str(PLUGIN_INIT)!r})
        mod = importlib.util.module_from_spec(spec)
        sys.modules["bare_ledger_probe"] = mod
        spec.loader.exec_module(mod)
        new_tops = sorted({{m.split(".")[0] for m in set(sys.modules) - before_mods}})
        bad = sorted(set(new_tops) & {{"core", "adapter", "service", "brain4agent", "vendor", "jieba"}})
        print("BARE=" + json.dumps({{
            "bad": bad, "new_tops": new_tops, "sys_path_unchanged": list(sys.path) == before_path,
            "cls": type(getattr(mod, "ServiceLedgerProvider", None)).__name__,
            "cls_name": getattr(getattr(mod, "ServiceLedgerProvider", None), "__name__", None),
            "jieba_loaded": "jieba" in sys.modules,
        }}))
    """)
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, encoding="utf-8",
        errors="replace", cwd=str(tmp_path), env=_child_env(tmp_path / "unused.json", tmp_path),
        timeout=120,
    )
    assert out.returncode == 0, out.stdout + "\n" + out.stderr
    line = next((ln for ln in out.stdout.splitlines() if ln.startswith("BARE=")), "")
    payload = json.loads(line.split("=", 1)[1])
    assert payload["bad"] == [], payload
    assert payload["sys_path_unchanged"] is True, payload
    assert payload["cls_name"] == "ServiceLedgerProvider", payload
    assert payload["jieba_loaded"] is False, payload


def test_thin_service_modules_have_no_absolute_core_adapter_service_imports():
    """Architecture red line: the thin service modules import only stdlib +
    agent + relative siblings; never top-level core/vendor/adapter/service."""
    banned = {"core", "vendor", "adapter", "service"}
    offenders = []
    relative_pairs = set()
    for path in THIN_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in banned:
                        offenders.append(f"{path.name}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    relative_pairs.add((path.name, "." * node.level + (node.module or "")))
                    continue
                top = (node.module or "").split(".")[0]
                if top in banned:
                    offenders.append(f"{path.name}: from {node.module} import ...")
    assert not offenders, offenders
    # service_provider imports its siblings relatively so it works inside any
    # synthetic plugin package namespace
    assert ("service_provider.py", ".service_client") in relative_pairs, relative_pairs
    assert ("service_provider.py", ".tool_schemas") in relative_pairs, relative_pairs
