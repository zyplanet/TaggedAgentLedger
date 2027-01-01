"""Service skeleton tests: protocol v0 loopback server + thin client/provider."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from adapter.service_client import ServiceClient, ServiceError, service_json_path

ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "hermes-agent"))
)


@pytest.fixture
def service_server(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from service.server import create_server, serve

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    httpd, state = create_server(port=0, state_dir=tmp_path)
    thread = threading.Thread(target=serve, args=(httpd, state), daemon=True)
    thread.start()
    try:
        yield state, httpd
    finally:
        httpd.shutdown()
        thread.join(timeout=5)


def _raw_post(port: int, method: str, body: bytes, token: str | None = None, headers: dict | None = None):
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    hdrs = {"Content-Type": "application/json"}
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    if headers:
        hdrs.update(headers)
    conn.request("POST", f"/v1/{method}", body=body, headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    try:
        payload = json.loads(data.decode("utf-8")) if data else {}
    except Exception:
        payload = {}
    return resp.status, payload


def test_service_json_and_health_no_auth(service_server, tmp_path):
    state, httpd = service_server
    sj = tmp_path / "service.json"
    assert sj.is_file()
    info = json.loads(sj.read_text(encoding="utf-8"))
    assert info["protocol"] == 1
    assert info["pid"] == os.getpid()
    assert info["port"] == state.port and info["port"] > 0
    assert len(info["token"]) == 64
    assert info["started_at"] and info["server_version"]
    with urllib.request.urlopen(f"http://127.0.0.1:{state.port}/v1/health", timeout=5) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    assert payload["ok"] is True
    res = payload["result"]
    assert res["ok"] is True and res["pid"] == os.getpid() and res["protocol"] == 1
    assert isinstance(res["uptime_s"], (int, float))


def test_auth_unknown_method_bad_request_and_body_limit(service_server):
    state, _httpd = service_server
    port = state.port
    # missing token -> 401 unauthorized
    status, payload = _raw_post(port, "tools.list", b'{"id":"1","instance":"","params":{}}')
    assert status == 401 and payload["error"]["code"] == "unauthorized"
    # wrong token
    status, payload = _raw_post(port, "tools.list", b"{}", token="deadbeef")
    assert status == 401
    # unknown method -> 404 unknown_method
    status, payload = _raw_post(port, "no.such", b'{"id":"1","params":{}}', token=state.token)
    assert status == 404 and payload["error"]["code"] == "unknown_method"
    # bad json -> 400 bad_request
    status, payload = _raw_post(port, "tools.list", b"not-json", token=state.token)
    assert status == 400 and payload["error"]["code"] == "bad_request"
    # body over 4MB -> 413 (contract 3 §4; rejected on Content-Length, body unread)
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.putrequest("POST", "/v1/tools.list")
    conn.putheader("Authorization", f"Bearer {state.token}")
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Content-Length", str(4 * 1024 * 1024 + 1))
    conn.endheaders()
    conn.send(b"{}")
    resp = conn.getresponse()
    payload = json.loads(resp.read().decode("utf-8"))
    conn.close()
    assert resp.status == 413 and payload["error"]["code"] == "bad_request"


def test_rpc_contract_prefetch_tools_sync_and_shutdown(service_server, tmp_path):
    state, _httpd = service_server
    client = ServiceClient(tmp_path / "service.json")
    health = client.health()
    assert health["ok"] is True

    init = client.call(
        "instance.initialize",
        params={
            "session_id": "s1",
            "hermes_home": str(tmp_path),
            "cwd": "C:/work/alpha",
            "agent_context": "cli",
        },
        timeout=3.0,
    )
    inst = init["instance_id"]
    assert isinstance(inst, str) and len(inst) == 16
    assert any(s["name"] == "memory_search" for s in init["tool_schemas"])
    assert init["protocol"] == 1 and "prefetch" in init["capabilities"]

    added = json.loads(
        client.call("tool.call", inst, {
            "tool": "memory_add",
            "args": {"kind": "fact", "tags": ["project:alpha"], "text": "部署脚本 日志 超时报警 排查"},
        })["content"]
    )
    assert added.get("ok") is True

    pf = client.call("prefetch", inst, {"query": "部署脚本 日志 超时报警", "session_id": "s1"}, timeout=7.0)
    for key in ("text", "count", "ids", "tiers", "query_used_len", "truncated", "deadline_hit", "cached"):
        assert key in pf
    assert pf["text"] and "ledger recall" in pf["text"]
    assert pf["count"] >= 1

    search = json.loads(
        client.call("tool.call", inst, {"tool": "memory_search", "args": {"query": "部署脚本 日志"}})["content"]
    )
    assert search["count"] >= 1
    assert "build_ms" in search and search["query_used_len"] == len("部署脚本 日志")

    # business errors: tool.call answers with the {"error": ...} content string
    # (same contract as inproc handle_tool_call); unknown instance is bad_request
    bad_status, bad_payload = _raw_post(
        state.port,
        "tool.call",
        json.dumps({
            "id": "b1",
            "instance": inst,
            "params": {"tool": "memory_delete", "args": {"memory_id": "i" * 200}},
        }).encode(),
        token=state.token,
    )
    assert bad_status == 200
    content = json.loads(bad_payload["result"]["content"])
    assert "error" in content and "128" in content["error"]
    st_unknown, p_unknown = _raw_post(
        state.port,
        "prefetch",
        json.dumps({"id": "u1", "instance": "nope", "params": {"query": "x"}}).encode(),
        token=state.token,
    )
    assert st_unknown == 400 and p_unknown["error"]["code"] == "bad_request"

    ok = client.call("sync_turn", inst, {
        "user_content": "用户问题", "assistant_content": "助手回答", "session_id": "s1",
    }, timeout=30.0)
    assert ok["ok"] is True

    client.call("instance.shutdown", inst, {}, timeout=1.0)
    with pytest.raises(ServiceError) as ei:
        client.call("prefetch", inst, {"query": "x"})
    assert ei.value.code == "bad_request"


def test_write_method_idempotency_by_instance_and_id(service_server, tmp_path):
    state, _httpd = service_server
    client = ServiceClient(tmp_path / "service.json")
    inst = client.call(
        "instance.initialize",
        params={"session_id": "sidem", "hermes_home": str(tmp_path), "cwd": "C:/work/alpha"},
    )["instance_id"]
    provider = state.instances[inst]
    before = provider._store.count()
    body = {
        "id": "fixed-write-id",
        "instance": inst,
        "params": {"user_content": "幂等 写入 测试 部署 日志", "assistant_content": "回答", "session_id": "sidem"},
    }
    s1, p1 = _raw_post(state.port, "sync_turn", json.dumps(body).encode(), token=state.token)
    s2, p2 = _raw_post(state.port, "sync_turn", json.dumps(body).encode(), token=state.token)
    assert s1 == 200 and s2 == 200 and p1["result"] == p2["result"]
    assert provider._store.count() == before + 1


def _contract(provider, tmp_path) -> None:
    provider.initialize(
        "s1",
        hermes_home=str(tmp_path),
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes",
        cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )
    assert provider.is_available() is True
    assert provider.name == "ledger"
    schemas = provider.get_tool_schemas()
    assert any(s["name"] == "memory_search" for s in schemas)
    add = json.loads(provider.handle_tool_call(
        "memory_add", {"kind": "fact", "tags": ["project:alpha"], "text": "契约 测试 部署 脚本 日志"},
    ))
    assert add.get("ok") is True
    text = provider.prefetch("部署脚本 日志 契约", session_id="s1")
    assert isinstance(text, str) and "ledger recall" in text
    status = provider.recall_status()
    assert status is not None and status.count >= 1
    out = json.loads(provider.handle_tool_call("memory_search", {"query": "部署脚本 日志 契约"}))
    assert out["count"] >= 1 and "build_ms" in out and "query_used_len" in out
    bad = json.loads(provider.handle_tool_call("memory_delete", {"memory_id": "i" * 200}))
    assert "error" in bad and "128" in bad["error"]
    provider.sync_turn("契约 用户", "契约 助手", session_id="s1")
    provider.queue_prefetch("部署脚本", session_id="s1")
    provider.shutdown()


def test_dual_stack_contract_inproc_and_service(service_server, tmp_path):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    _contract(LedgerProvider(), tmp_path)
    # service mode: same assertion set against the running loopback server
    os.environ["HERMES_MEMORY_HOME"] = str(tmp_path)
    os.environ.pop("LEDGER_SERVICE_JSON", None)
    from adapter.service_provider import ServiceLedgerProvider

    _contract(ServiceLedgerProvider(), tmp_path)


def test_plugin_register_switches_transport(service_server, tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider
    from adapter.service_provider import ServiceLedgerProvider

    spec = importlib.util.spec_from_file_location(
        "ledger_plugin_entry", ROOT / "plugin" / "ledger" / "__init__.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Ctx:
        def __init__(self):
            self.providers = []

        def register_memory_provider(self, p):
            self.providers.append(p)

    monkeypatch.delenv("LEDGER_TRANSPORT", raising=False)
    ctx = Ctx()
    mod.register(ctx)
    assert isinstance(ctx.providers[0], LedgerProvider)

    monkeypatch.setenv("LEDGER_TRANSPORT", "service")
    ctx2 = Ctx()
    mod.register(ctx2)
    assert isinstance(ctx2.providers[0], ServiceLedgerProvider)


def test_service_cli_loopback_probe(tmp_path):
    """Real subprocess loopback probe: service.json, health, one RPC, clean stop."""
    svc_dir = tmp_path / "svc"
    svc_dir.mkdir()
    env = dict(os.environ)
    env["HERMES_MEMORY_DB"] = str(tmp_path / "probe.db")
    env["HERMES_MEMORY_HOME"] = str(svc_dir)
    env.pop("LEDGER_SERVICE_JSON", None)
    py_path = [str(ROOT)]
    if AGENT_DIR.is_dir():
        py_path.append(str(AGENT_DIR))
    if env.get("PYTHONPATH"):
        py_path.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "service", "--port", "0", "--state-dir", str(svc_dir)],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        sj = svc_dir / "service.json"
        deadline = time.time() + 15
        while time.time() < deadline and not sj.is_file():
            assert proc.poll() is None, proc.stderr.read().decode(errors="replace")
            time.sleep(0.05)
        assert sj.is_file(), "service.json not written"
        info = json.loads(sj.read_text(encoding="utf-8"))
        with urllib.request.urlopen(f"http://127.0.0.1:{info['port']}/v1/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        assert health["ok"] is True and health["result"]["pid"] == proc.pid
        client = ServiceClient(sj)
        init = client.call(
            "instance.initialize",
            params={"session_id": "probe", "hermes_home": str(svc_dir), "cwd": "C:/work/alpha"},
            timeout=5.0,
        )
        assert init["instance_id"] and init["protocol"] == 1
        client.call("instance.shutdown", init["instance_id"], {}, timeout=1.0)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    # hard terminate on Windows cannot run the graceful cleanup; a stale
    # service.json is expected and the next client call must fail cleanly
    assert (svc_dir / "service.json").exists()
    stale = ServiceClient(svc_dir / "service.json")
    with pytest.raises(ServiceError):
        stale.call("tools.list", timeout=1.0)


# -- service.stop / --stop / restart / stale handling ------------------------


def test_service_stop_rpc_returns_ok_and_cleans_up(service_server, tmp_path):
    state, _httpd = service_server
    status, payload = _raw_post(
        state.port,
        "service.stop",
        json.dumps({"id": "stop1", "instance": "", "params": {}}).encode(),
        token=state.token,
    )
    assert status == 200 and payload["ok"] is True and payload["result"]["stopping"] is True
    sj = tmp_path / "service.json"
    deadline = time.time() + 8
    while time.time() < deadline and sj.exists():
        time.sleep(0.05)
    assert not sj.exists()
    assert state.stop_event.is_set()
    assert state.instances == {}


def _svc_env(tmp_path: Path, svc_dir: Path) -> dict:
    env = dict(os.environ)
    env["HERMES_MEMORY_DB"] = str(tmp_path / "cli.db")
    env["HERMES_MEMORY_HOME"] = str(svc_dir)
    env.pop("LEDGER_SERVICE_JSON", None)
    py_path = [str(ROOT)]
    if AGENT_DIR.is_dir():
        py_path.append(str(AGENT_DIR))
    if env.get("PYTHONPATH"):
        py_path.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_path)
    return env


def _wait_json(path: Path, timeout: float = 15.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        time.sleep(0.05)
    raise AssertionError(f"service.json not written at {path}")


def test_cli_stop_stale_and_alive_pid_safety(tmp_path):
    svc_dir = tmp_path / "svc"
    svc_dir.mkdir()
    env = _svc_env(tmp_path, svc_dir)
    proc = subprocess.Popen(
        [sys.executable, "-m", "service", "run", "--port", "0", "--state-dir", str(svc_dir)],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        info = _wait_json(svc_dir / "service.json")
        assert info["pid"] == proc.pid
        stop = subprocess.run(
            [sys.executable, "-m", "service", "stop", "--state-dir", str(svc_dir)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=25,
        )
        assert stop.returncode == 0, stop.stdout + stop.stderr
        assert proc.wait(timeout=15) == 0
        assert not (svc_dir / "service.json").exists()
    finally:
        if proc.poll() is None:
            proc.kill()

    # stale file with a dead pid and refused port -> removed, rc 0
    stale = tmp_path / "stale"
    stale.mkdir()
    (stale / "service.json").write_text(json.dumps({
        "protocol": 1, "pid": 999999, "port": 1, "token": "x" * 64,
        "started_at": "2026-01-01T00:00:00+00:00", "server_version": "stale",
    }), encoding="utf-8")
    r = subprocess.run(
        [sys.executable, "-m", "service", "--stop", "--state-dir", str(stale)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=20,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (stale / "service.json").exists()

    # live pid + refused port -> file kept, non-zero exit (never delete a live instance's file)
    alive = tmp_path / "alive"
    alive.mkdir()
    (alive / "service.json").write_text(json.dumps({
        "protocol": 1, "pid": os.getpid(), "port": 1, "token": "y" * 64,
        "started_at": "2026-01-01T00:00:00+00:00", "server_version": "alive",
    }), encoding="utf-8")
    r2 = subprocess.run(
        [sys.executable, "-m", "service", "--stop", "--state-dir", str(alive)],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=20,
    )
    assert r2.returncode != 0
    assert (alive / "service.json").exists()


def test_cli_restart_replaces_process_same_port(tmp_path):
    import urllib.request

    svc_dir = tmp_path / "rsvc"
    svc_dir.mkdir()
    env = _svc_env(tmp_path, svc_dir)
    old = subprocess.Popen(
        [sys.executable, "-m", "service", "run", "--port", "0", "--state-dir", str(svc_dir)],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    new_pid = 0
    try:
        info_old = _wait_json(svc_dir / "service.json")
        assert info_old["pid"] == old.pid
        res = subprocess.run(
            [sys.executable, "-m", "service", "restart", "--state-dir", str(svc_dir)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=40,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert old.wait(timeout=15) == 0
        info_new = _wait_json(svc_dir / "service.json")
        new_pid = int(info_new["pid"])
        assert new_pid != old.pid
        assert info_new["port"] == info_old["port"]
        with urllib.request.urlopen(f"http://127.0.0.1:{info_new['port']}/v1/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        assert health["ok"] is True and health["result"]["pid"] == new_pid
    finally:
        if old.poll() is None:
            old.kill()
        if new_pid:
            subprocess.run(
                [sys.executable, "-m", "service", "stop", "--state-dir", str(svc_dir)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=25,
            )
            deadline = time.time() + 10
            while time.time() < deadline and (svc_dir / "service.json").exists():
                time.sleep(0.05)
    assert not (svc_dir / "service.json").exists()


# -- ① protocol compatibility fixtures (4 combinations) ----------------------

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "service_v1"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_compat_v2_returns_unsupported_version(service_server):
    state, _httpd = service_server
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError

    # GET /v2/health
    try:
        urlopen(f"http://127.0.0.1:{state.port}/v2/health", timeout=5)
        raise AssertionError("v2 must fail")
    except HTTPError as exc:
        payload = json.loads(exc.read().decode("utf-8"))
        assert exc.code == 400 and payload["error"]["code"] == "unsupported_version"
        assert payload["error"] == _fixture("v2_error.json")["error"]
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", state.port, timeout=5)
    conn.request("POST", "/v2/prefetch", body=b'{"id":"1","params":{}}',
                 headers={"Authorization": f"Bearer {state.token}", "Content-Type": "application/json"})
    resp = conn.getresponse()
    payload = json.loads(resp.read().decode("utf-8"))
    conn.close()
    assert resp.status == 400 and payload["error"]["code"] == "unsupported_version"


def test_compat_recorded_fixtures_match_live_service(service_server, tmp_path):
    state, _httpd = service_server
    client = ServiceClient(tmp_path / "service.json")
    init = client.call(
        "instance.initialize",
        params={"session_id": "s1", "hermes_home": str(tmp_path), "cwd": "C:/work/alpha"},
        timeout=3.0,
    )
    recorded = _fixture("initialize.response.json")
    assert set(recorded["result"]).issubset(set(init))
    assert init["protocol"] == recorded["result"]["protocol"]
    assert init["capabilities"] == recorded["result"]["capabilities"]
    assert any(s["name"] == "memory_search" for s in init["tool_schemas"])
    inst = init["instance_id"]
    client.call("tool.call", inst, {"tool": "memory_add", "args": {
        "kind": "fact", "tags": ["project:alpha"], "text": "兼容 fixture 部署 脚本 日志"}})
    pf = client.call("prefetch", inst, {"query": "部署 脚本 日志 兼容", "session_id": "s1"}, timeout=7.0)
    rec_pf = _fixture("prefetch.response.json")["result"]
    assert set(rec_pf).issubset(set(pf))
    assert set(pf["ids"]) and isinstance(pf["count"], int)
    # old adapter ignores response fields it does not know
    pf_old_view = {k: pf[k] for k in ("text", "count") if k in pf}
    assert isinstance(pf_old_view["text"], str)


def test_compat_missing_fields_and_unknown_fields(service_server, tmp_path):
    state, _httpd = service_server
    # unknown field sent by a newer adapter to an older service: ignored
    status, payload = _raw_post(
        state.port,
        "tools.list",
        json.dumps({
            "id": "u-field", "instance": "", "params": {},
            "unknown_envelope_field": 1,
        }).encode(),
        token=state.token,
    )
    assert status == 200 and payload["ok"] is True and payload["result"] == {"schemas": []}
    # missing optional field in a response (older service) -> new adapter uses defaults
    from adapter.service_provider import ServiceLedgerProvider

    class _FakeClient:
        def __init__(self):
            self.calls = []

        def call(self, method, instance="", params=None, *, timeout=None):
            self.calls.append(method)
            if method == "instance.initialize":
                return {"instance_id": "abc123"}  # no tool_schemas / prompt / backup_paths
            return {}

        def call_degraded(self, method, instance="", params=None, *, timeout=None, default=None):
            return default

        def identity(self):
            return None  # same signature as ServiceClient.identity(); fail-open path

        def config_status(self):
            # issue #6: is_available() asks the client for config status only
            return {"port": 1}, ""

    prov = ServiceLedgerProvider()
    prov._client = _FakeClient()
    # issue #6: the static schema list is non-empty BEFORE initialize(); a
    # service response without tool_schemas (older service) keeps the static
    # list instead of wiping the host's tool routing snapshot.
    static_schemas = prov.get_tool_schemas()
    assert any(s["name"] == "memory_search" for s in static_schemas)
    prov.initialize("s1", hermes_home=str(tmp_path), cwd="C:/work/alpha")
    assert prov.is_available() is True
    assert prov.get_tool_schemas() == static_schemas
    assert prov.system_prompt_block() == ""
    assert prov.backup_paths() == []
    # new adapter sending unknown param to older service: server ignores it
    client = ServiceClient(tmp_path / "service.json")
    init = client.call("instance.initialize", params={"session_id": "s1", "future_option": True})
    assert init["instance_id"]
    status2, payload2 = _raw_post(
        state.port,
        "tools.list",
        json.dumps({"id": "i2", "instance": init["instance_id"], "params": {}}).encode(),
        token=state.token,
    )
    assert status2 == 200 and payload2["ok"] is True


# -- issue #6: availability before initialize + static tool schemas ----------

def test_issue6_is_available_is_config_only_before_initialize(tmp_path, monkeypatch):
    """Host contract: is_available() checks config/deps only (no network, no
    initialize()); an empty unavailable_reason() is never produced."""
    pytest.importorskip("agent.memory_provider")
    from adapter.service_provider import ServiceLedgerProvider

    sj = tmp_path / "service.json"
    monkeypatch.setenv("LEDGER_SERVICE_JSON", str(sj))
    monkeypatch.delenv("LEDGER_SERVICE_PORT", raising=False)

    prov = ServiceLedgerProvider()
    # 1) not configured yet -> False + non-empty reason (no empty warning)
    assert prov.is_available() is False
    assert prov.unavailable_reason().strip() != ""

    # 2) valid service.json (port only, service NOT running) -> True, still no
    #    network call and no initialize() needed
    sj.write_text(json.dumps({"pid": 1234, "port": 38123}), encoding="utf-8")
    prov2 = ServiceLedgerProvider()
    assert prov2.is_available() is True
    assert prov2.unavailable_reason() == ""

    # 3) malformed json -> False + non-empty reason
    sj.write_text("{not json", encoding="utf-8")
    prov3 = ServiceLedgerProvider()
    assert prov3.is_available() is False
    assert prov3.unavailable_reason().strip() != ""

    # 4) bad/missing port -> False + non-empty reason
    sj.write_text(json.dumps({"pid": 1234, "port": 0}), encoding="utf-8")
    prov4 = ServiceLedgerProvider()
    assert prov4.is_available() is False
    assert "port" in prov4.unavailable_reason()

    # 5) static schemas are non-empty before initialize, same source as the
    #    in-proc provider
    from adapter.provider import LedgerProvider

    static = prov4.get_tool_schemas()
    assert [s["name"] for s in static] == [s["name"] for s in LedgerProvider().get_tool_schemas()]
    assert "memory_search" in [s["name"] for s in static]


def test_issue6_host_order_is_available_then_route_then_initialize(service_server, tmp_path):
    """Host order (agent_init_memory_provider): is_available() gate -> snapshot
    get_tool_schemas() into the routing table -> initialize(). All three must
    work in that order and the routed tools must run against the service."""
    pytest.importorskip("agent.memory_provider")
    from adapter.service_provider import ServiceLedgerProvider

    _state, _httpd = service_server
    prov = ServiceLedgerProvider()
    # 1) gate: available BEFORE initialize
    assert prov.is_available() is True
    assert prov.unavailable_reason() == ""
    # 2) routing snapshot taken before initialize (as MemoryManager.add_provider)
    route = {s["name"]: prov for s in prov.get_tool_schemas()}
    assert route.get("memory_search") is prov and "memory_add" in route
    # 3) initialize + routed tool call
    prov.initialize(
        "s6", hermes_home=str(tmp_path), platform="cli", agent_context="primary",
        cwd=str(tmp_path),
    )
    # the host dispatches through the routed provider: provider.handle_tool_call
    out = json.loads(route["memory_add"].handle_tool_call(
        "memory_add",
        {"kind": "fact", "tags": ["project:alpha"], "text": "服务 路由 可用性 契约 测试"},
    ))
    assert out.get("ok") is True
    res = json.loads(route["memory_search"].handle_tool_call(
        "memory_search", {"query": "服务 路由 可用性 契约"}
    ))
    assert res.get("count", 0) >= 1
    prov.shutdown()
