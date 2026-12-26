"""P1-1 (memory_search truncation + loose deadline) and P1-2 (split locks)."""

from __future__ import annotations

import json
import threading
import time

import pytest

from core import retrieval
from core.query_clean import (
    MAX_PREFETCH_QUERY_CHARS,
    MAX_TOOL_QUERY_CHARS,
    clean_prefetch_query,
    truncate_text,
)
from core.store import LedgerStore

BASE = (
    "部署脚本 改了一下 日志 超时报警 连接池 参数 缓存预热 延迟 排查 顺序 验证 方法 " * 30
)


def _seed(sc: LedgerStore, n: int = 8) -> None:
    for i in range(n):
        sc.add(
            kind="fact",
            tags=["project:alpha", "profile:dev", f"topic:t{i % 3}"],
            text=f"部署脚本 日志 超时报警 连接池 参数 第 {i} 条",
            session_id="s1",
        )


# -- P1-1: truncation pure function ------------------------------------------


def test_truncate_text_tool_limit_and_idempotent():
    raw = BASE * 10  # ~3000 chars
    out, truncated = truncate_text(raw, MAX_TOOL_QUERY_CHARS)
    assert truncated is True
    assert len(out) <= MAX_TOOL_QUERY_CHARS
    head, tail = out.split("\n", 1)
    assert len(head) <= MAX_TOOL_QUERY_CHARS // 2
    assert len(tail) <= MAX_TOOL_QUERY_CHARS - MAX_TOOL_QUERY_CHARS // 2 - 1
    # already within limit: untouched
    short = "短 query"
    assert truncate_text(short, MAX_TOOL_QUERY_CHARS) == (short, False)
    assert truncate_text(out, MAX_TOOL_QUERY_CHARS) == (out, False)
    # hard cut when no whitespace
    hard, tr = truncate_text("汉" * 3000, MAX_TOOL_QUERY_CHARS)
    assert tr and len(hard) == MAX_TOOL_QUERY_CHARS


def test_prefetch_clean_constant_not_affected_by_tool_limit():
    raw = BASE * 10
    c = clean_prefetch_query(raw)
    assert c.flags == ("truncated",)
    assert c.used_len <= MAX_PREFETCH_QUERY_CHARS == 800
    assert MAX_TOOL_QUERY_CHARS == 2000


# -- P1-1: memory_search tool -------------------------------------------------


@pytest.fixture
def provider(tmp_path):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    p = LedgerProvider()
    p.initialize(
        "s1",
        hermes_home="C:/scratch/profiles/dev",
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes",
        cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )
    store = p._store
    assert store is not None
    _seed(store)
    assert store.wait_warm(timeout=10)
    yield p
    p.shutdown()


def _call(p, args):
    raw = p.handle_tool_call("memory_search", args, hermes_home="C:/scratch/profiles/dev")
    assert isinstance(raw, str)
    return json.loads(raw)


def test_tool_schema_mentions_truncation(provider):
    schemas = {s["name"]: s for s in provider.get_tool_schemas()}
    desc = schemas["memory_search"]["parameters"]["properties"]["query"]["description"]
    assert "2000" in desc


def test_memory_search_truncates_long_query_and_reports_it(provider):
    long_q = BASE * 10  # ~3000 chars
    assert len(long_q) > MAX_TOOL_QUERY_CHARS
    t0 = time.perf_counter()
    out = _call(provider, {"query": long_q, "tiers": True})
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert out["query_truncated"] is True
    assert out["query_used_len"] == len(out["query"]) <= MAX_TOOL_QUERY_CHARS
    assert out["count"] >= 1
    assert out["deadline_hit"] is False
    assert elapsed_ms < 2000.0
    # single-scope path carries the same additive keys
    out2 = _call(provider, {"query": long_q})
    assert out2["query_truncated"] is True
    assert out2["query_used_len"] <= MAX_TOOL_QUERY_CHARS
    assert out2["deadline_hit"] is False
    assert out2["count"] >= 1


def test_short_tool_query_not_truncated(provider):
    out = _call(provider, {"query": "部署脚本 日志"})
    assert out["query_truncated"] is False
    assert out["query_used_len"] == len("部署脚本 日志")
    assert out["deadline_hit"] is False


def test_tool_deadline_env_override_and_warning(db_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("LEDGER_MEMORY_SEARCH_DEADLINE_MS", "500")
    p = LedgerProvider()
    p.initialize(
        "s1",
        hermes_home="C:/scratch/profiles/dev",
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes",
        cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )
    try:
        assert p._tool_deadline_ms == 500.0
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert stats.get("config_warning") in (None, "")
    finally:
        p.shutdown()

    monkeypatch.setenv("LEDGER_MEMORY_SEARCH_DEADLINE_MS", "abc")
    p2 = LedgerProvider()
    p2.initialize(
        "s1",
        hermes_home="C:/scratch/profiles/dev",
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes",
        cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )
    try:
        assert p2._tool_deadline_ms == 2000.0
        stats = json.loads(p2.handle_tool_call("memory_stats", {}))
        assert "invalid LEDGER_MEMORY_SEARCH_DEADLINE_MS" in (stats.get("config_warning") or "")
    finally:
        p2.shutdown()


def test_single_scope_search_deadline_partial_and_disabled(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警 连接池"
    store.search(q, limit=5)  # warm
    # tiny deadline: first candidate check already over budget -> empty partial
    hit = store.search(q, limit=10, deadline_ms=1e-6)
    assert hit.deadline_hit is True
    assert hit.evidence == []
    # disabled deadline never sets the flag
    off = store.search(q, limit=10, deadline_ms=0)
    assert off.deadline_hit is False and off.evidence
    # partial: clock jumps after the first coverage computation
    import core.store as store_mod

    clock = {"t": 0.0}
    monkeypatch.setattr(store_mod.time, "perf_counter", lambda: clock["t"])
    orig_cov = retrieval.coverage_fields

    def slow_cov(*a, **kw):
        out = orig_cov(*a, **kw)
        clock["t"] += 0.1  # each candidate costs 100ms of "budget"
        return out

    monkeypatch.setattr(retrieval, "coverage_fields", slow_cov)
    try:
        res = store.search(q, limit=10, deadline_ms=50)
    finally:
        monkeypatch.setattr(retrieval, "coverage_fields", orig_cov)
    assert res.deadline_hit is True
    assert len(res.evidence) == 1  # collected before the deadline was hit


# -- P1-2: split locks --------------------------------------------------------


def test_add_not_blocked_by_long_search(store, monkeypatch):
    _seed(store, n=20)
    q = "部署脚本 日志 超时报警 连接池 参数"
    store.search(q, limit=5)  # warm index
    idx = store._index
    orig_search = idx.search
    entered = threading.Event()

    def slow_index_search(query, top_k=10):
        entered.set()
        time.sleep(0.35)  # simulate a long CPU scoring phase
        return orig_search(query, top_k=top_k)

    monkeypatch.setattr(idx, "search", slow_index_search)

    search_errors: list[BaseException] = []
    search_result: list = []

    def reader():
        try:
            search_result.append(store.search(q, limit=5))
        except BaseException as exc:  # pragma: no cover
            search_errors.append(exc)

    t = threading.Thread(target=reader)
    t.start()
    assert entered.wait(timeout=5)
    latencies: list[float] = []
    try:
        for i in range(20):
            t0 = time.perf_counter()
            store.add(kind="fact", tags=["project:alpha"], text=f"并发写入 第 {i} 条")
            latencies.append((time.perf_counter() - t0) * 1000.0)
    finally:
        t.join(timeout=10)
    assert not search_errors, search_errors
    assert len(search_result) == 1
    assert max(latencies) < 50.0, f"add blocked by search: max={max(latencies):.1f}ms"
    # no lost writes
    rows = store.conn.execute(
        "SELECT COUNT(*) FROM memories WHERE text LIKE '并发写入 第 % 条'"
    ).fetchone()[0]
    assert rows == 20
    # and all are visible after the next search
    monkeypatch.setattr(idx, "search", orig_search)
    res = store.search("并发写入", limit=30)
    assert len(res.evidence) == 20


# -- P2 item 2/3: independent warm-wait budget, background full rebuild -----


def _prov():
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    p = LedgerProvider()
    p.initialize(
        "s1",
        hermes_home="C:/scratch/profiles/dev",
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes",
        cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )
    return p


def test_provider_warm_wait_timeout_degrades_with_cold_start(tmp_path, db_path, monkeypatch):
    import adapter.provider  # noqa: F401
    from core.store import LedgerStore
    from core.obs.store import ObsStore

    monkeypatch.setenv("LEDGER_WARM_WAIT_MS", "200")

    def slow(self, scopes):
        time.sleep(0.4)
        return True  # simulates a prewarm that never finishes in budget

    monkeypatch.setattr(LedgerStore, "_prewarm_once", slow)
    p = _prov()
    try:
        assert p._warm_wait_ms == 200.0
        t0 = time.perf_counter()
        p.prefetch("部署脚本 日志 超时报警", session_id="s1")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 1500.0  # bounded by the 200ms warm wait, not 4s/7s
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            ev = obs.all_events()[-1]
            assert ev.deadline_hit == 1
            assert ev.cold_start == 1
            assert ev.build_ms == 0.0
            by_tier = {t["tier"]: t for t in ev.tiers}
            assert by_tier["global"]["kept"] == 0
            assert all(t["kept"] == 0 and t["searched"] == 0 for t in ev.tiers)
        finally:
            obs.close()
        p._store.wait_warm(timeout=3)
    finally:
        p.shutdown()


def test_warm_wait_env_invalid_falls_back_with_warning(db_path, monkeypatch):
    monkeypatch.setenv("LEDGER_WARM_WAIT_MS", "abc")
    p = _prov()
    try:
        assert p._warm_wait_ms == 7000.0
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert "invalid LEDGER_WARM_WAIT_MS" in (stats.get("config_warning") or "")
    finally:
        p.shutdown()


def test_provider_delete_then_prefetch_rebuilds_in_background(tmp_path, monkeypatch):
    from core import lifecycle
    from core.obs.store import ObsStore

    p = _prov()
    try:
        store = p._store
        assert store is not None
        for i in range(4):
            store.add(kind="fact", tags=["project:alpha"], text=f"部署脚本 日志 超时报警 {i}")
        store.wait_warm(timeout=10)
        first = p.prefetch("部署脚本 日志 超时报警", session_id="s1")
        assert "ledger recall" in first
        victim = store.search("部署脚本", limit=1).evidence[0].memory_id
        assert lifecycle.delete(store, victim)
        t0 = time.perf_counter()
        text = p.prefetch("部署脚本 日志 超时报警", session_id="s2")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert "ledger recall" in text
        assert elapsed_ms < 5000.0
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            ev = obs.all_events()[-1]
            assert ev.deadline_hit == 0
            assert ev.build_ms < 50.0  # full rebuild charged to the worker, not the request
            assert ev.duration_ms < 5000.0
        finally:
            obs.close()
        assert all(
            e.memory_id != victim for e in store.search("部署脚本", limit=10).evidence
        )
    finally:
        p.shutdown()
