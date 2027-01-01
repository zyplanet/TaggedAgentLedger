"""V1 entry-validation batch: raw cap, sync_turn/on_memory_write truncation,
tool caps, decay clamp, anchor caps, scope LRU, phase_json attribution."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone

import pytest

from core import lifecycle
from core.models import TieredResult, TierTrace
from core.obs import model as obs_model
from core.obs.api import ObsRecorder
from core.obs.store import ObsStore
from core.query_clean import (
    FLAG_RAW_TRUNCATED,
    MAX_RAW_QUERY_CHARS,
    clean_prefetch_query,
)
from core.store import LedgerStore

NOW = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)


def _seed(sc: LedgerStore, n: int = 12) -> None:
    for i in range(n):
        tag = ["session:s1", "project:p1", "profile:dev"][i % 3]
        sc.add(kind="fact", tags=[tag, f"topic:t{i % 3}"],
               text=f"部署脚本 日志 超时报警 连接池 参数 第 {i} 条")


# -- raw query 64KB guard ----------------------------------------------------


def test_raw_query_cap_64kb_flag_and_truncation():
    big = "x" * (MAX_RAW_QUERY_CHARS + 100)
    c = clean_prefetch_query(big)
    assert FLAG_RAW_TRUNCATED in c.flags and "truncated" in c.flags
    assert c.used_len <= 800 and c.raw_len == len(big)
    # exactly at the cap: no raw_truncated
    edge = "a" * MAX_RAW_QUERY_CHARS
    c2 = clean_prefetch_query(edge)
    assert FLAG_RAW_TRUNCATED not in c2.flags and "truncated" in c2.flags
    # tail kept (last user turn lives at the end)
    tail = "x" * (MAX_RAW_QUERY_CHARS - 10) + "\nUser: 最后的问题"
    c3 = clean_prefetch_query(tail)
    assert "最后的问题" in c3.text and FLAG_RAW_TRUNCATED in c3.flags


# -- scope cache LRU ---------------------------------------------------------


def test_scope_cache_lru_evicts_oldest(store, monkeypatch):
    _seed(store)
    monkeypatch.setattr(LedgerStore, "MAX_SCOPE_CACHE", 2)
    store._index_for(["profile:dev"], None)
    store._index_for(["project:p1"], None)
    assert len(store._scope_cache) == 2
    # touch profile:dev so project:p1 becomes the LRU entry
    store._index_for(["profile:dev"], None)
    store._index_for(["session:s1"], None)
    assert len(store._scope_cache) <= 2
    assert (("profile:dev",), None) in store._scope_cache
    assert (("session:s1",), None) in store._scope_cache
    assert (("project:p1",), None) not in store._scope_cache
    # issue #8: LRU eviction also drops the key from the prewarm request set.
    # Request three scopes under cap=2: one is evicted and must leave the
    # request set; the steady state keeps warm_scope_keys within the cache.
    out = store.prepare(
        warm_wait_ms=4000,
        scopes=[(["profile:dev"], None), (["project:p1"], None), (["session:s1"], None)],
        detail=True,
    )
    assert store.wait_warm(10.0)
    assert len(store._warm_scope_keys) <= 2
    assert set(store._warm_scope_keys) <= set(store._scope_cache)
    assert store._warming is False
    assert out.global_ready is True


# -- phase_json attribution --------------------------------------------------


def test_tiered_search_phase_clean_and_external_write(store, db_path):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    store.tiered_search(q, session_id="s1", project="p1", profile="dev")  # cold build
    warm = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    assert set(warm.phase) == set(obs_model.PHASE_KEYS)
    assert warm.phase["sync"] == "clean" and warm.phase["dirty"] == "none"
    assert warm.phase["prepare_ms"] >= 0 and warm.phase["tiers_ms"] >= 0
    residual = warm.duration_ms - warm.build_ms - warm.phase["prepare_ms"] - warm.phase["lock_wait_ms"] - warm.phase["tiers_ms"]
    assert abs(residual - warm.phase["other_ms"]) < 0.01

    other = LedgerStore(db_path, force_branch=store._force_branch)
    try:
        other.add(kind="fact", tags=["project:p1"], text="外部 写入 部署 日志 超时")
    finally:
        other.close()
    ext = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    assert ext.phase["dirty"] == "external"
    # in-process store `other` already published the new state on the shared
    # entry; this store re-checks SQLite (dv changed) and adopts it with the
    # publisher's label (overlay -> incremental)
    assert ext.phase["sync"] == "incremental"
    assert ext.build_ms > 0


def test_local_write_marks_dirty_local(store):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    store.add(kind="fact", tags=["project:p1"], text="本地写入 部署 日志 超时")
    res = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    assert res.phase["dirty"] == "local"
    assert res.phase["sync"] == "incremental"


def test_phase_projection_frozen_keys_and_obs_roundtrip(tmp_path):
    proj = obs_model.phase_projection({
        "prepare_ms": 12.3456, "lock_wait_ms": 1, "tiers_ms": 100.0,
        "other_ms": 0.5, "sync": "bogus", "dirty": "external", "extra": 9,
    })
    assert set(proj) == set(obs_model.PHASE_KEYS)
    assert proj["sync"] == "clean" and proj["dirty"] == "external"
    assert proj["prepare_ms"] == 12.346
    assert obs_model.phase_projection(None) == {}

    ev = obs_model.build_event(
        NOW, "s", "q", [], None, {"duration_ms": 1.0},
        phase={"prepare_ms": 1.0, "lock_wait_ms": 0.0, "tiers_ms": 2.0,
               "other_ms": 0.0, "sync": "clean", "dirty": "none"},
    )
    assert ev.phase["tiers_ms"] == 2.0
    path = tmp_path / "obs.db"
    rec = ObsRecorder(path)
    rec.record_recall(ev)
    rec.close()
    # old sidecar without phase_json: lazy ALTER + old row reads {}
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE recall_event DROP COLUMN phase_json")
    conn.commit()
    conn.close()
    ev2 = obs_model.build_event(
        NOW, "s", "q2", [], None, {"duration_ms": 1.0},
        phase={"prepare_ms": 3.0, "sync": "incremental", "dirty": "external"},
    )
    rec2 = ObsRecorder(path)
    rec2.record_recall(ev2)
    rec2.close()
    obs = ObsStore(path)
    try:
        events = obs.all_events()
        assert events[0].phase == {}
        assert events[1].phase["sync"] == "incremental"
        assert events[1].phase["dirty"] == "external"
    finally:
        obs.close()


def test_tiers_json_capped_at_8kb():
    big_ids = [f"mem-{i:05d}" for i in range(1200)]
    tiers = [{"tier": "global", "matched_ids": big_ids, "kept": 1200}]
    assert len(json.dumps(tiers, separators=(",", ":"))) > obs_model.MAX_TIERS_JSON_CHARS
    capped = obs_model.cap_tiers_json(tiers)
    assert len(json.dumps(capped, ensure_ascii=False, separators=(",", ":"))) <= obs_model.MAX_TIERS_JSON_CHARS
    assert capped[0]["tier"] == "global" and len(capped[0]["matched_ids"]) < 1200


# -- provider entry caps -----------------------------------------------------


def _make_provider():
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


def test_sync_turn_truncates_instead_of_dropping():
    p = _make_provider()
    try:
        p.sync_turn("x" * 150_000, "y" * 150_000, session_id="s9")
        warn = p._memory_write_warning
        assert "truncated" in warn
        rows = p._store.conn.execute(
            "SELECT length(text) FROM memories WHERE session_id = ? ORDER BY rowid DESC LIMIT 1",
            ("s9",),
        ).fetchone()
        assert rows is not None and 0 < int(rows[0]) <= 100_000
    finally:
        p.shutdown()


def test_trim_messages_last_200_and_char_budget():
    from adapter.provider import _trim_messages

    msgs = [{"content": f"m{i} " + "z" * 50} for i in range(250)]
    out, trunc = _trim_messages(msgs)
    assert trunc and len(out) == 200
    assert out[-1]["content"].startswith("m249")
    out2, trunc2 = _trim_messages([{"content": "a" * 120_000}, {"content": "b" * 120_000}])
    assert trunc2 and len(out2) == 1 and out2[0]["content"].startswith("b")


def test_on_memory_write_truncates_long_content():
    p = _make_provider()
    try:
        p.on_memory_write("add", "memory", "q" * 150_000, {})
        assert "truncated" in p._memory_write_warning
        n = p._store.conn.execute(
            "SELECT MAX(length(text)) FROM memories WHERE source = 'memory_mirror'"
        ).fetchone()[0]
        assert 0 < int(n) <= 100_000
    finally:
        p.shutdown()


def test_tool_input_caps():
    p = _make_provider()
    try:
        # oversized args JSON
        out = json.loads(p.handle_tool_call("memory_search", {"query": "q" * 300_000}))
        assert "error" in out and "256000" in out["error"]
        # tag count / length
        out = json.loads(p.handle_tool_call(
            "memory_search", {"query": "x", "tags": [f"t{i}" for i in range(1025)]}
        ))
        assert "error" in out and "1024" in out["error"]
        out = json.loads(p.handle_tool_call(
            "memory_search", {"query": "x", "tags": ["y" * 200]}
        ))
        assert "error" in out and "128" in out["error"]
        # id length
        out = json.loads(p.handle_tool_call("memory_delete", {"memory_id": "i" * 200}))
        assert "error" in out and "128" in out["error"]
        out = json.loads(p.handle_tool_call("memory_supersede", {"old_id": "a" * 200, "new_id": "b"}))
        assert "error" in out and "128" in out["error"]
    finally:
        p.shutdown()


def test_duplicates_cap_and_decay_clamp(monkeypatch):
    p = _make_provider()
    try:
        from adapter import provider as prov_mod

        fake = [[f"g{i}", ["m1", "m2"]] for i in range(250)]
        monkeypatch.setattr(prov_mod.lifecycle, "duplicates", lambda store, min_size=2: fake)
        out = json.loads(p.handle_tool_call("memory_duplicates", {"min_size": 2}))
        assert out["count"] == 250 and len(out["groups"]) == 200
        assert out["returned"] == 200 and out["truncated"] is True

        out = json.loads(p.handle_tool_call(
            "memory_decay", {"factor": 1e9, "floor": -5, "max_fraction": 9, "dry_run": True}
        ))
        assert out["config_warning"] and "factor" in out["config_warning"]
        assert "floor" in out["config_warning"] and "max_fraction" in out["config_warning"]
    finally:
        p.shutdown()


def test_anchor_carrier_caps_ids_and_carrier(monkeypatch):
    p = _make_provider()
    try:
        store = p._store
        captured = {}
        calls = [{"seq": 1, "memory_id": f"m{i}", "content_version": 1, "carrier_line": ""} for i in range(10)]
        monkeypatch.setattr(store, "ledger_versions", lambda sid: {f"m{i}": 1 for i in range(1500)})
        monkeypatch.setattr(store, "record_injections", lambda sid, items, **kw: captured.setdefault("items", list(items)) and len(captured["items"]))
        ids = [f"m{i}" for i in range(1500)]
        p.anchor_carrier(ids, "c" * 300)
        assert len(captured["items"]) <= 1000
        assert all(len(c) <= 128 for _m, _v, c in captured["items"])
    finally:
        p.shutdown()


# -- #3b: scope BM25 builds run on the background prewarm worker -------------


def test_new_scope_built_on_background_thread_not_request(store, monkeypatch):
    import core.store as store_mod

    _seed(store, n=30)
    store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    threads: list[str] = []
    orig = store._build_scope_index

    def spy(members, tokens_map):
        threads.append(threading.current_thread().name)
        return orig(members, tokens_map)

    monkeypatch.setattr(store, "_build_scope_index", spy)
    res = store.search("部署脚本 日志 超时", tags=["topic:t1"], limit=5)
    assert res.evidence and res.deadline_hit is False
    assert (("topic:t1",), None) in store._scope_cache
    assert threads and all(t == "ledger-index-prewarm" for t in threads), threads


def test_new_scope_budget_exceeded_degrades_then_builds_in_background(store, monkeypatch):
    _seed(store, n=30)
    store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    orig = store._build_scope_index

    def slow(members, tokens_map):
        threading.Event().wait(0.3)
        return orig(members, tokens_map)

    monkeypatch.setattr(store, "_build_scope_index", slow)
    import time as _t

    t0 = _t.perf_counter()
    res = store.search("部署脚本 日志", tags=["topic:t1"], warm_wait_ms=30)
    elapsed_ms = (_t.perf_counter() - t0) * 1000
    assert elapsed_ms < 500
    assert res.deadline_hit is True and res.evidence == []
    # the worker keeps building; once it finishes the scope is cached and the
    # next search succeeds without a request-thread build
    assert store.wait_warm(timeout=5)
    res2 = store.search("部署脚本 日志", tags=["topic:t1"], warm_wait_ms=30)
    assert res2.deadline_hit is False
    assert res2.evidence


def test_tiered_scope_budget_exceeded_degrades_zero_traces(store, monkeypatch):
    # Two-phase prewarm: global (and cached scopes) stay usable when a new
    # scope times out; only the un-ready tier gets a zero trace whose budget
    # rolls over. deadline_hit=1, warm_ready=0, global evidence non-empty.
    _seed(store, n=30)
    # B1 (batch7 M1b): a requested scope with ZERO snapshot members is ready
    # immediately (no 0-row index, no wait), so the timeout case needs a
    # NON-empty scope that this test has not warmed yet: rows tagged
    # profile:dev2 exist from the start but only the profile:dev scopes are
    # warmed by the first search below.
    store.add(kind="fact", tags=["profile:dev2"], text="部署脚本 日志 第二条 profile 行 一")
    store.add(kind="fact", tags=["profile:dev2"], text="部署脚本 日志 第二条 profile 行 二")
    store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    orig = store._build_scope_index

    def slow(members, tokens_map):
        threading.Event().wait(0.3)
        return orig(members, tokens_map)

    monkeypatch.setattr(store, "_build_scope_index", slow)
    res = store.tiered_search(
        "部署脚本 日志", session_id="s1", project="p1", profile="dev2",
        warm_wait_ms=30,
    )
    assert res.deadline_hit is True and res.warm_ready is False
    traces = {t.tier: t for t in res.tiers}
    # ready scopes (session/project, global) still produce evidence
    assert traces["session"].searched > 0 and traces["global"].searched > 0
    assert res.evidence, "global evidence must survive a scope timeout"
    # the un-ready tier is a zero trace with its budget carried over
    assert traces["profile"].searched == 0 and traces["profile"].kept == 0
    assert traces["profile"].duration_ms == 0.0
    assert traces["global"].effective_budget == traces["profile"].effective_budget + 3
    assert res.corpus_missing == store.corpus_missing("部署脚本 日志")
    assert store.wait_warm(timeout=5)


def test_tags_cap_relaxed_to_1024_and_tag_len_kept():
    p = _make_provider()
    try:
        many = [f"tag{i}" for i in range(1024)]
        out = json.loads(p.handle_tool_call("memory_search", {"query": "x", "tags": many}))
        assert "error" not in out
        out2 = json.loads(p.handle_tool_call(
            "memory_search", {"query": "x", "tags": ["t"] * 1025}
        ))
        assert "error" in out2 and "1024" in out2["error"]
    finally:
        p.shutdown()
