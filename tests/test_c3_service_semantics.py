"""batch4 contract 3 service-semantics tests (budget chain, bounds, fail-closed)."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading

import pytest

pytest.importorskip("agent.memory_provider")


@pytest.fixture
def service_server(tmp_path, monkeypatch):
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


def _raw_post(port: int, method: str, body: dict, token: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    hdrs = {"Content-Type": "application/json"}
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    conn.request("POST", f"/v1/{method}", body=json.dumps(body).encode("utf-8"), headers=hdrs)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, (json.loads(data.decode("utf-8")) if data else {})


def _init(state, **params):
    status, payload = _raw_post(
        state.port, "instance.initialize",
        {"id": "i1", "instance": "", "params": {"session_id": "s1", "project": "p", **params}},
        state.token,
    )
    assert status == 200, payload
    return payload["result"]["instance_id"]


def _last_phase(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "ledger_obs.db"))
    try:
        row = conn.execute("SELECT phase_json FROM recall_event ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


BASE_PHASE_KEYS = {"prepare_ms", "lock_wait_ms", "tiers_ms", "other_ms", "sync", "dirty"}


def test_budget_ms_boundaries_and_phase_keys(service_server, tmp_path):
    state, _ = service_server
    inst = _init(state)
    for budget in (150, 200, 201, 500):
        status, payload = _raw_post(
            state.port, "prefetch",
            {"id": f"p{budget}", "instance": inst,
             "params": {"query": "部署 脚本 日志", "session_id": "s1", "budget_ms": budget}},
            state.token,
        )
        assert status == 200 and payload["ok"], payload
        phase = _last_phase(tmp_path)
        assert BASE_PHASE_KEYS <= set(phase)
        assert phase["budget_source"] == "client"
        assert phase["client_budget_ms"] == budget
        assert set(phase) == BASE_PHASE_KEYS | {"budget_source", "client_budget_ms"}
    # bare protocol call (no budget_ms) -> default source, same key set
    status, payload = _raw_post(
        state.port, "prefetch",
        {"id": "pd", "instance": inst, "params": {"query": "部署 脚本 日志", "session_id": "s1"}},
        state.token,
    )
    assert status == 200 and payload["ok"]
    phase = _last_phase(tmp_path)
    assert phase["budget_source"] == "default" and phase["client_budget_ms"] == 0
    assert set(phase) == BASE_PHASE_KEYS | {"budget_source", "client_budget_ms"}


def test_prefetch_query_over_200k_rejected(service_server):
    state, _ = service_server
    inst = _init(state)
    status, payload = _raw_post(
        state.port, "prefetch",
        {"id": "big", "instance": inst, "params": {"query": "汉" * 200_001, "session_id": "s1"}},
        state.token,
    )
    assert status == 400 and payload["error"]["code"] == "bad_request"


def test_tool_call_args_over_1mb_rejected(service_server):
    state, _ = service_server
    inst = _init(state)
    big = {"text": "x" * (1_048_576 + 8)}
    status, payload = _raw_post(
        state.port, "tool.call",
        {"id": "bigargs", "instance": inst, "params": {"tool": "memory_search", "args": big}},
        state.token,
    )
    assert status == 400 and payload["error"]["code"] == "bad_request"


def test_inflight_cap_503_and_lifecycle_exempt(service_server):
    state, _ = service_server
    inst = _init(state)
    state.inflight = threading.BoundedSemaphore(0)  # simulate MAX_INFLIGHT in-flight requests
    try:
        status, payload = _raw_post(
            state.port, "prefetch",
            {"id": "x1", "instance": inst, "params": {"query": "部署", "session_id": "s1"}},
            state.token,
        )
        assert status == 503 and payload["error"]["code"] == "overloaded"
        assert payload["error"]["retryable"] is True
        conn = http.client.HTTPConnection("127.0.0.1", state.port, timeout=5)
        conn.request("GET", "/v1/health")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        assert resp.status == 200
        status, payload = _raw_post(
            state.port, "service.stop", {"id": "stop", "params": {}}, state.token
        )
        assert status == 200 and payload.get("ok")
    finally:
        state.inflight = threading.BoundedSemaphore(16)


def test_max_instances_evicts_lru(service_server, monkeypatch):
    import service.server as srv

    state, _ = service_server
    monkeypatch.setattr(srv, "MAX_INSTANCES", 2)
    first = _init(state)
    second = _init(state)
    assert set(state.instances) == {first, second}
    third = _init(state)
    assert set(state.instances) == {second, third}
    status, payload = _raw_post(
        state.port, "tools.list", {"id": "t", "instance": first, "params": {}}, state.token
    )
    assert status == 400 and "unknown instance" in payload["error"]["message"]


def test_maintenance_archive_fail_closed_when_db_path_unknown(service_server, monkeypatch):
    import service.server as srv

    state, _ = service_server
    monkeypatch.setattr(srv, "_service_db_path", lambda: "")
    state.db_path = ""
    status, payload = _raw_post(
        state.port, "maintenance.archive", {"id": "a1", "params": {}}, state.token
    )
    assert status == 500 and payload["error"]["code"] == "internal"
    status, payload = _raw_post(
        state.port, "maintenance.archive",
        {"id": "a2", "params": {"db_path": "C:/some/other.db"}}, state.token,
    )
    assert status == 400 and payload["error"]["code"] == "bad_request"
    state.db_path = str(state.state_dir / "ledger.db")
    status, payload = _raw_post(
        state.port, "maintenance.archive",
        {"id": "a3", "params": {"db_path": "C:/some/other.db"}}, state.token,
    )
    assert status == 400 and payload["error"]["code"] == "bad_request"
