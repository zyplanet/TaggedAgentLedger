"""P0-A/P0-B tests: per-index query-term reuse, prefetch cleaning, deadline,
additive obs columns (query_used_* / deadline_hit)."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone

import pytest

from core import retrieval
from core.obs import model as obs_model
from core.obs.api import ObsRecorder
from core.obs.store import ADDITIVE_COLUMNS, ObsStore
from core.query_clean import clean_prefetch_query
from core.store import (
    DEFAULT_SEARCH_DEADLINE_MS,
    ENV_SEARCH_DEADLINE_MS,
    LedgerStore,
    parse_search_deadline,
)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)

# recall_event columns as they were BEFORE the P0-B additive columns; an old
# CLI reads rows by these names and must not break on the new ones.
OLD_RECALL_COLUMNS = (
    "ts", "day", "session_id", "profile", "project", "query_hash", "query_trim",
    "query_len", "query_terms", "query_lines", "count", "candidates", "skipped_ledger",
    "coverage_min", "coverage_max", "outcome", "error", "duration_ms",
    "search_ms", "search_source", "tiers_json", "items_json",
    "corpus_missing_json", "missed_json", "cold_start", "origin",
)


def _seed(store: LedgerStore, n: int = 6) -> None:
    texts = [
        "部署脚本 改了一下 日志 超时报警 连接池 参数",
        "缓存预热策略 请求 建立连接 延迟 排查 顺序",
        "TPOT 延迟上限 30ms 用 WAL",
        "gateway timeout prefetch disconnect 超时 报警",
        "部署脚本 验证 方法 缓存 参数",
        "日志 出现 很多 超时报警 需要 帮忙 看",
    ]
    for i in range(n):
        tag = ["session:s1", "project:p1", "profile:dev"][i % 3]
        store.add(
            kind="fact",
            tags=[tag, f"topic:t{i}"],
            text=f"{texts[i % len(texts)]} 第 {i} 条",
            session_id="s1" if tag == "session:s1" else None,
        )
    store.add(kind="fact", tags=["topic:global"], text="全局 部署 脚本 超时 日志 报警 经验")


# -- index cache is not invalidated by ledger writes -------------------------


def test_ledger_writes_do_not_invalidate_bm25_index(store):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    res = store.search(q, limit=5)
    assert res.evidence
    ev = res.evidence[0]
    idx = store._index_for(None, None)
    # prefetch hot path: claim + record happen every turn and must not force a
    # full index rebuild on the next search
    assert store.claim_injections("s1", [(ev.memory_id, ev.version)]) == [
        (ev.memory_id, ev.version, None)
    ]
    assert store._index_for(None, None) is idx
    store.record_injections("s1", [(ev.memory_id, ev.version, 7)])
    assert store._index_for(None, None) is idx
    store.set_watermark("dev", "s1", 10)
    assert store._index_for(None, None) is idx


def test_memory_writes_update_index_incrementally_and_delete_rebuilds(store):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    first = store.search(q, limit=5)
    idx = store._index_for(None, None)
    assert idx is store._index  # P0-2: global scope reuses self._index
    victim = first.evidence[-1].memory_id
    from core import lifecycle

    added = store.add(kind="fact", tags=["project:p1"], text="新增 部署 脚本 日志 行")
    # incremental add_document: same BM25 object, no full rebuild
    assert store._index is idx
    assert any(e.memory_id == added.id for e in store.search("新增 部署 日志", limit=10).evidence)
    # supersede keeps the same object too (set_document in place)
    updated = store.add(kind="fact", tags=["project:p1"], text="替换 部署 脚本 日志 行")
    assert lifecycle.supersede(store, added.id, updated.id)
    ok = store.search("替换 部署 日志", limit=10)
    assert store._index is idx
    assert any(e.memory_id == updated.id for e in ok.evidence)
    # physical delete of an indexed row cannot be applied incrementally
    # (vendor has no remove): the next sync rebuilds the global index
    assert lifecycle.delete(store, victim)
    res = store.search(q, limit=10)
    assert store._index is not idx
    assert all(e.memory_id != victim for e in res.evidence)


# -- P0-A: query terms computed once per index call --------------------------


def test_expanded_terms_computed_once_per_index_call(store, monkeypatch):
    _seed(store)
    q = (
        "部署脚本 改了一下 日志 超时报警 连接池 参数 缓存预热 延迟 排查 顺序 验证 方法 "
        "timout disconnect zzqqxx "
    ) * 20
    calls: dict[int, int] = {}
    orig = retrieval.expanded_query_terms

    def counting(index, query):
        calls[id(index)] = calls.get(id(index), 0) + 1
        return orig(index, query)

    monkeypatch.setattr(retrieval, "expanded_query_terms", counting)
    res = store.search(q, limit=50)
    assert res.evidence
    assert calls and max(calls.values()) == 1

    calls.clear()
    tiered = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    assert tiered.evidence
    # One call per distinct scope index (4 tiers max), never per candidate.
    assert calls
    assert max(calls.values()) == 1
    assert sum(calls.values()) <= 4


@pytest.mark.parametrize("fixture_name", ["store", "jieba_store"])
def test_precomputed_coverage_matches_per_call_reference(request, fixture_name):
    if fixture_name == "jieba_store" and not retrieval.tokenizer_available():
        pytest.skip("jieba not installed")
    s: LedgerStore = request.getfixturevalue(fixture_name)
    _seed(s)
    q = "部署脚本 超时报警 timout 缓存预热 zzqqxx TPOT"
    res = s.search(q, limit=50)
    assert res.evidence
    index = s._index_for(None, None)
    for ev in res.evidence:
        default = retrieval.coverage_fields(index, ev.matched_memory_id, q)
        pre = retrieval.coverage_fields(
            index, ev.matched_memory_id, q, q_terms=retrieval.expanded_query_terms(index, q)
        )
        assert default == pre
        assert ev.coverage == default[0]
        assert ev.missing_terms == default[1]


def test_coverage_fields_empty_q_terms_short_circuits(store):
    _seed(store)
    index = store._index_for(None, None)
    mid = next(iter(index._order))
    assert retrieval.coverage_fields(index, mid, "whatever", q_terms=[]) == (0.0, ())


def test_corpus_missing_terms_param_matches_default(store):
    _seed(store)
    q = "部署脚本 zzqqxx 不存在词条 缓存预热 xxyyzz"
    store._ensure_index()
    index = store._index
    assert index is not None
    terms = [index.normalize(t) for t in index.query_fn(q)]
    assert store.corpus_missing(q) == store.corpus_missing(q, terms=terms)
    assert store.corpus_missing(q)  # the unseen ASCII words really are missing


# -- deadline ----------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _install_fake_clock(monkeypatch) -> _Clock:
    import core.store as store_mod

    clock = _Clock()
    monkeypatch.setattr(store_mod.time, "perf_counter", clock)
    return clock


def _advance_after_first_search(store: LedgerStore, monkeypatch, clock: _Clock, jump: float = 10.0):
    orig = store.search
    state = {"done": False}

    def wrapped(*args, **kwargs):
        out = orig(*args, **kwargs)
        if not state["done"]:
            state["done"] = True
            clock.t += jump
        return out

    monkeypatch.setattr(store, "search", wrapped)


def _advance_every_search(store: LedgerStore, monkeypatch, clock: _Clock, jump: float):
    orig = store.search

    def wrapped(*args, **kwargs):
        out = orig(*args, **kwargs)
        clock.t += jump
        return out

    monkeypatch.setattr(store, "search", wrapped)


def test_tiered_search_deadline_hit_between_tiers(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警 连接池"
    store.search(q)  # warm indexes (real clock)
    clock = _install_fake_clock(monkeypatch)
    _advance_after_first_search(store, monkeypatch, clock)

    res = store.tiered_search(
        q, session_id="s1", project="p1", profile="dev", deadline_ms=50
    )
    assert res.deadline_hit is True
    assert res.corpus_missing == store.corpus_missing(q) == ()
    traces = {t.tier: t for t in res.tiers}
    assert list(traces) == ["session", "project", "profile", "global"]
    assert traces["session"].kept > 0  # ran before the deadline
    assert traces["session"].kept <= traces["session"].candidates
    for name in ("project", "profile", "global"):
        t = traces[name]
        assert (t.searched, t.candidates, t.kept, t.dropped_duplicate) == (0, 0, 0, 0)
    # event-level identity candidates == sum(kept) still holds
    assert sum(t.kept for t in res.tiers) == 2 == len(res.evidence)


def test_tiered_search_deadline_hit_before_first_tier(store):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    store.search(q)  # warm indexes
    res = store.tiered_search(
        q, session_id="s1", project="p1", profile="dev", deadline_ms=1e-6
    )
    assert res.deadline_hit is True
    assert res.evidence == []
    assert res.corpus_missing == store.corpus_missing(q) == ()
    assert len(res.tiers) == 4
    for t in res.tiers:
        assert (t.searched, t.candidates, t.kept, t.dropped_duplicate) == (0, 0, 0, 0)
    assert [t.budget for t in res.tiers] == [2, 3, 2, 3]
    assert [t.effective_budget for t in res.tiers] == [2, 5, 7, 10]


def test_deadline_hit_does_not_clear_corpus_missing(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警 zzqqxx"
    store.search(q)  # warm
    expected_missing = store.corpus_missing(q)
    assert "zzqqxx" in expected_missing
    clock = _install_fake_clock(monkeypatch)
    _advance_after_first_search(store, monkeypatch, clock)
    res = store.tiered_search(q, session_id="s1", project="p1", profile="dev", deadline_ms=50)
    assert res.deadline_hit is True
    # corpus_missing is computed normally (unseen terms included), no linkage
    assert res.corpus_missing == expected_missing


def test_all_tiers_completed_past_deadline_is_not_a_hit(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警 zzqqxx"
    store.search(q)  # warm
    expected_missing = store.corpus_missing(q)
    assert "zzqqxx" in expected_missing
    clock = _install_fake_clock(monkeypatch)
    # every tier starts before the 50ms deadline (0, 15, 30, 45ms) but the
    # total elapsed time ends past it (60ms): all four tiers ran, so this is
    # NOT a deadline hit and corpus_missing must not be dropped
    _advance_every_search(store, monkeypatch, clock, jump=0.015)
    res = store.tiered_search(q, session_id="s1", project="p1", profile="dev", deadline_ms=50)
    assert [t.tier for t in res.tiers] == ["session", "project", "profile", "global"]
    assert all(t.searched > 0 for t in res.tiers)
    assert res.deadline_hit is False
    assert res.corpus_missing == expected_missing


def test_tiered_search_deadline_zero_disables(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    store.search(q)  # warm
    clock = _install_fake_clock(monkeypatch)
    _advance_after_first_search(store, monkeypatch, clock, jump=100.0)
    res = store.tiered_search(
        q, session_id="s1", project="p1", profile="dev", deadline_ms=0,
        entry_budget_ms=0,
    )
    assert res.deadline_hit is False
    assert all(t.searched > 0 for t in res.tiers if t.tier in ("session", "project"))
    # corpus_missing is not skipped when the deadline is disabled
    assert res.corpus_missing == store.corpus_missing(q)


def test_tiered_search_no_deadline_equals_baseline_semantics(store):
    _seed(store)
    q = "部署脚本 日志 超时报警 连接池"
    warm = store.tiered_search(q, session_id="s1", project="p1", profile="dev", deadline_ms=0)
    res = store.tiered_search(q, session_id="s1", project="p1", profile="dev", deadline_ms=0)
    assert res.deadline_hit is False
    assert res.corpus_missing == store.corpus_missing(q)
    assert [e.memory_id for e in res.evidence] == [e.memory_id for e in warm.evidence]
    assert [(e.memory_id, e.score, e.coverage) for e in res.evidence] == [
        (e.memory_id, e.score, e.coverage) for e in warm.evidence
    ]


def test_deadline_env_parse():
    assert parse_search_deadline(None) == (DEFAULT_SEARCH_DEADLINE_MS, None)
    assert parse_search_deadline("") == (DEFAULT_SEARCH_DEADLINE_MS, None)
    assert parse_search_deadline("100") == (100.0, None)
    assert parse_search_deadline("0") == (0.0, None)
    for bad in ("abc", "-5", "nan", "inf", True):
        value, warning = parse_search_deadline(bad)
        assert value == DEFAULT_SEARCH_DEADLINE_MS
        assert warning and "invalid LEDGER_SEARCH_DEADLINE_MS" in warning


def test_tiered_search_deadline_reads_env(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    store.search(q)  # warm
    clock = _install_fake_clock(monkeypatch)
    _advance_after_first_search(store, monkeypatch, clock, jump=10.0)

    monkeypatch.setenv(ENV_SEARCH_DEADLINE_MS, "50")  # 50ms < 10s jump -> hits
    res = store.tiered_search(
        q, session_id="s1", project="p1", profile="dev", entry_budget_ms=0
    )
    assert res.deadline_hit is True

    clock.t = 0.0
    monkeypatch.setenv(ENV_SEARCH_DEADLINE_MS, "30000")  # 30s > 10s jump -> no hit
    res2 = store.tiered_search(
        q, session_id="s1", project="p1", profile="dev", entry_budget_ms=0
    )
    assert res2.deadline_hit is False


# -- obs additive columns ----------------------------------------------------


def test_build_event_used_query_defaults_to_raw():
    raw = "  查询 Query "
    ev = obs_model.build_event(NOW, "s", raw, [], None, {"duration_ms": 1.0})
    assert ev.query_used_trim == ev.query_trim == "查询 query"
    assert ev.query_used_len == ev.query_len == len(raw)
    assert ev.query_used_flags == ""
    assert ev.deadline_hit == 0
    assert ev.outcome == "empty"


def test_build_event_records_used_query_flags_and_deadline():
    raw = "长" * 2000
    used = clean_prefetch_query(raw)
    ev = obs_model.build_event(
        NOW,
        "s",
        raw,
        [],
        None,
        {"duration_ms": 1.0},
        used_query=used.text,
        used_flags=used.flags,
        deadline_hit=True,
    )
    assert ev.query_len == 2000 and ev.query_trim == raw[: obs_model.MAX_QUERY_TRIM]
    assert ev.query_used_len == used.used_len <= 800
    assert ev.query_used_trim == obs_model.norm_query(used.text)[: obs_model.MAX_QUERY_TRIM]
    assert ev.query_used_flags == "truncated"
    assert ev.deadline_hit == 1
    assert ev.outcome == "empty"  # deadline_hit never changes the outcome tristate
    assert ev.query_hash == obs_model.query_hash(obs_model.norm_query(raw))


def test_obs_store_roundtrip_new_columns(tmp_path):
    path = tmp_path / "obs.db"
    rec = ObsRecorder(path)
    ev = obs_model.build_event(
        NOW,
        "s",
        "长" * 2000,
        [],
        None,
        {"duration_ms": 1.0},
        used_query="short text",
        used_flags=("last_user", "truncated"),
        deadline_hit=True,
    )
    assert rec.record_recall(ev) is not None
    rec.close()
    obs = ObsStore(path)
    try:
        got = obs.all_events()
        assert len(got) == 1
        assert got[0].query_used_trim == "short text"
        assert got[0].query_used_len == len("short text")
        assert got[0].query_used_flags == "last_user,truncated"
        assert got[0].deadline_hit == 1
        assert obs.get_meta("schema_version") == "1"
    finally:
        obs.close()


def test_old_sidecar_migrates_new_columns_with_defaults(tmp_path):
    path = tmp_path / "obs.db"
    rec = ObsRecorder(path)
    old = obs_model.build_event(NOW, "s", "旧 事件", [], None, {"duration_ms": 1.0})
    assert rec.record_recall(old) is not None
    rec.close()
    conn = sqlite3.connect(path)
    for col in ("query_used_trim", "query_used_len", "query_used_flags", "deadline_hit"):
        conn.execute(f"ALTER TABLE recall_event DROP COLUMN {col}")
    conn.commit()
    conn.close()

    rec2 = ObsRecorder(path)
    new = obs_model.build_event(
        NOW, "s", "新 事件", [], None, {"duration_ms": 1.0},
        used_query=" cleaned ", used_flags=("truncated",), deadline_hit=True,
    )
    assert rec2.record_recall(new) is not None
    rec2.close()
    obs = ObsStore(path)
    try:
        events = obs.all_events()
        assert len(events) == 2
        first, second = events
        assert (
            first.query_used_trim,
            first.query_used_len,
            first.query_used_flags,
            first.deadline_hit,
        ) == ("", 0, "", 0)
        assert second.query_used_trim == "cleaned"
        assert second.query_used_len == len(" cleaned ")
        assert second.query_used_flags == "truncated"
        assert second.deadline_hit == 1
        assert obs.get_meta("schema_version") == "1"
        cols = {r[1] for r in obs._conn.execute("PRAGMA table_info(recall_event)").fetchall()}
        assert {"query_used_trim", "query_used_len", "query_used_flags", "deadline_hit"} <= cols
    finally:
        obs.close()


def test_old_cli_row_reader_tolerates_new_columns():
    ev = obs_model.build_event(
        NOW, "s", "q", [], None, {"duration_ms": 1.0},
        used_query="u", used_flags=("truncated",), deadline_hit=True,
    )
    full = dict(zip(obs_model.ROW_COLUMNS, ev.to_row()))
    old_row = {k: full[k] for k in OLD_RECALL_COLUMNS}
    parsed = obs_model.row_to_event(old_row)
    assert parsed.query_trim == ev.query_trim and parsed.query_len == ev.query_len
    assert (parsed.query_used_trim, parsed.query_used_len, parsed.query_used_flags, parsed.deadline_hit) == (
        "",
        0,
        "",
        0,
    )


def test_new_columns_registered_as_additive():
    names = {c for c, _ddl in ADDITIVE_COLUMNS["recall_event"]}
    assert {"query_used_trim", "query_used_len", "query_used_flags", "deadline_hit"} <= names


# -- provider: prefetch entry cleaning + obs plumbing ------------------------


def _init_provider(p, **overrides):
    kwargs = {
        "hermes_home": "C:/scratch/profiles/dev",
        "platform": "cli",
        "agent_context": "primary",
        "agent_workspace": "hermes",
        "cwd": "C:/work/alpha",
        "resumed": False,
        "message_count": 0,
    }
    kwargs.update(overrides)
    p.initialize("s1", **kwargs)
    return p


def _provider_cls():
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    return LedgerProvider


def test_prefetch_long_query_records_used_columns(tmp_path, db_path):
    LedgerProvider = _provider_cls()
    p = LedgerProvider()
    _init_provider(p)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警 连接池 参数")
        store.add(kind="fact", tags=["project:alpha"], text="缓存预热 延迟 排查 顺序 验证 方法")
        raw = ("部署脚本 日志 超时报警 连接池 参数 缓存预热 " * 500)[:8000]
        used = clean_prefetch_query(raw)
        assert used.flags == ("truncated",)

        text = p.prefetch(raw, session_id="s1")
        assert "ledger recall" in text
        last = p._last_recall
        assert last is not None
        assert last["query"] == used.text
        assert len(last["query"]) <= 800

        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            events = obs.all_events()
            assert len(events) == 1
            ev = events[0]
            assert ev.query_len == 8000
            assert ev.query_trim == obs_model.norm_query(raw)[: obs_model.MAX_QUERY_TRIM]
            assert ev.query_hash == obs_model.query_hash(obs_model.norm_query(raw))
            assert ev.query_used_trim == obs_model.norm_query(used.text)[: obs_model.MAX_QUERY_TRIM]
            assert ev.query_used_len == used.used_len <= 800
            assert ev.query_used_flags == "truncated"
            assert ev.deadline_hit == 0
            assert ev.duration_ms < 5000.0
        finally:
            obs.close()
    finally:
        p.shutdown()


def test_prefetch_noop_query_used_equals_raw(tmp_path, db_path):
    LedgerProvider = _provider_cls()
    p = LedgerProvider()
    _init_provider(p)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms 用 WAL")
        q = "TPOT 延迟上限"
        assert p.prefetch(q, session_id="s1")
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            ev = obs.all_events()[-1]
            assert ev.query_used_len == ev.query_len == len(q)
            assert ev.query_used_trim == ev.query_trim
            assert ev.query_used_flags == ""
            assert ev.deadline_hit == 0
        finally:
            obs.close()
    finally:
        p.shutdown()


def test_queue_prefetch_cache_key_uses_used_query(tmp_path, db_path):
    LedgerProvider = _provider_cls()
    p = LedgerProvider()
    _init_provider(p)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警 连接池")
        raw = ("部署脚本 日志 超时报警 连接池 " * 500)[:8000]
        p.queue_prefetch(raw, session_id="s1")
        assert p.prefetch(raw, session_id="s1")
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            ev = obs.all_events()[-1]
            assert ev.search_source == "cache"
            assert ev.query_used_flags == "truncated"
            assert ev.query_used_len <= 800
        finally:
            obs.close()
    finally:
        p.shutdown()


def test_memory_search_tool_passes_tool_deadline(db_path, monkeypatch):
    LedgerProvider = _provider_cls()
    p = LedgerProvider()
    _init_provider(p)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms")
        seen: dict = {}
        orig = store.tiered_search

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return orig(*args, **kwargs)

        monkeypatch.setattr(store, "tiered_search", spy)
        out = json.loads(p.handle_tool_call("memory_search", {"query": "TPOT", "tiers": True}))
        assert out["count"] >= 1
        # P1-1: the tool uses its own loose deadline (default 2000ms), no longer 0
        assert seen.get("deadline_ms") == 2000.0
        assert out["deadline_hit"] is False
        assert out["query_truncated"] is False
        assert out["query_used_len"] == len("TPOT")
    finally:
        p.shutdown()


def test_invalid_deadline_env_surfaces_config_warning(db_path, monkeypatch):
    monkeypatch.setenv(ENV_SEARCH_DEADLINE_MS, "abc")
    LedgerProvider = _provider_cls()
    p = LedgerProvider()
    _init_provider(p)
    try:
        assert p._deadline_ms == DEFAULT_SEARCH_DEADLINE_MS
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert "invalid LEDGER_SEARCH_DEADLINE_MS" in (stats.get("config_warning") or "")
    finally:
        p.shutdown()


def test_prefetch_8k_warm_is_fast(tmp_path, db_path):
    LedgerProvider = _provider_cls()
    p = LedgerProvider()
    _init_provider(p)
    try:
        store = p._store
        assert store is not None
        for i in range(40):
            store.add(
                kind="fact",
                tags=["project:alpha"],
                text=f"部署脚本 日志 超时报警 连接池 参数 缓存预热 延迟 第 {i} 条",
            )
        p.prefetch("部署脚本 日志 超时报警", session_id="s1")  # warm
        raw = ("部署脚本 日志 超时报警 连接池 参数 缓存预热 延迟 " * 400)[:8000]
        t0 = time.perf_counter()
        p.prefetch(raw, session_id="s1")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 2000.0
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            ev = obs.all_events()[-1]
            assert ev.deadline_hit == 0
            assert ev.duration_ms < 2000.0
        finally:
            obs.close()
    finally:
        p.shutdown()
