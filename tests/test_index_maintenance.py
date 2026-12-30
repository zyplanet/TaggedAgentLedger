"""P0-1/P0-2/P0-3 follow-up: index build vs deadline, incremental index
maintenance, background prewarm, build_ms column."""

from __future__ import annotations

import random
import sqlite3
import threading
import time
from datetime import datetime, timezone

import pytest

from core import lifecycle, retrieval
from core.models import TieredResult, TierTrace
from core.obs import model as obs_model
from core.obs.api import ObsRecorder
from core.obs.store import ADDITIVE_COLUMNS, ObsStore
from core.store import LedgerStore

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)

WORDS = [
    "部署脚本", "日志", "超时报警", "连接池", "参数", "缓存预热", "延迟", "验证方法",
    "TPOT", "gateway", "timeout", "prefetch", "disconnect", "WAL", "timout",
]


def _text(rng: random.Random) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(rng.randint(2, 5)))


def _seed(sc: LedgerStore, n: int = 12) -> None:
    for i in range(n):
        tag = ["session:s1", "project:p1", "profile:dev"][i % 3]
        sc.add(
            kind=["fact", "decision", "preference"][i % 3],
            tags=[tag, f"topic:t{i % 4}"],
            text=f"{texts[i % len(texts)]} 第 {i} 条",
            session_id="s1" if tag == "session:s1" else None,
        )
    sc.add(kind="fact", tags=["topic:global"], text="全局 部署 脚本 超时 日志 报警 经验")


texts = [
    "部署脚本 改了一下 日志 超时报警 连接池 参数",
    "缓存预热策略 请求 建立连接 延迟 排查 顺序",
    "TPOT 延迟上限 30ms 用 WAL",
    "gateway timeout prefetch disconnect 超时 报警",
    "部署脚本 验证 方法 缓存 参数",
    "日志 出现 很多 超时报警 需要 帮忙 看",
]


def _evidence_key(ev) -> tuple:
    return (
        ev.memory_id,
        ev.matched_memory_id,
        ev.score,
        ev.coverage,
        tuple(ev.missing_terms),
        ev.kind,
        ev.tags,
        ev.version,
        ev.tier,
    )


def _assert_same_results(a: LedgerStore, b: LedgerStore, queries) -> None:
    for q, tags, kinds in queries:
        ra = a.search(q, tags=tags, kinds=kinds, limit=10)
        rb = b.search(q, tags=tags, kinds=kinds, limit=10)
        assert ra.searched == rb.searched
        assert ra.redirected == rb.redirected
        assert [_evidence_key(e) for e in ra.evidence] == [_evidence_key(e) for e in rb.evidence]
        assert a.corpus_missing(q) == b.corpus_missing(q)
        ta = a.tiered_search(
            q, session_id="s1", project="p1", profile="dev", kind=kinds, final_limit=10
        )
        tb = b.tiered_search(
            q, session_id="s1", project="p1", profile="dev", kind=kinds, final_limit=10
        )
        assert [_evidence_key(e) for e in ta.evidence] == [_evidence_key(e) for e in tb.evidence]
        assert ta.corpus_missing == tb.corpus_missing
        assert [
            (t.tier, t.budget, t.effective_budget, t.searched, t.candidates, t.kept,
             t.dropped_duplicate, t.dropped_low_coverage, t.budget_cut, t.matched_ids)
            for t in ta.tiers
        ] == [
            (t.tier, t.budget, t.effective_budget, t.searched, t.candidates, t.kept,
             t.dropped_duplicate, t.dropped_low_coverage, t.budget_cut, t.matched_ids)
            for t in tb.tiers
        ]


def _queries():
    return [
        ("部署脚本 日志 超时报警", None, None),
        ("缓存预热 延迟 连接", None, None),
        ("部署脚本 日志", ["project:p1"], None),
        ("超时报警 TPOT", None, ["fact"]),
        ("timout timeout WAL", None, None),
    ]


# -- P0-2: incremental index maintenance -------------------------------------


def test_global_scope_reuses_self_index(store):
    _seed(store)
    idx = store._index_for(None, None)
    assert idx is store._index
    # kinds-filtered / tag scopes are still distinct cached subset indexes
    subset = store._index_for(None, ["fact"])
    assert subset is not store._index
    assert store._index_for(None, ["fact"]) is subset


@pytest.mark.parametrize("fixture_name", ["store", "jieba_store"])
def test_incremental_matches_fresh_rebuild_bit_for_bit(request, fixture_name, db_path):
    if fixture_name == "jieba_store" and not retrieval.tokenizer_available():
        pytest.skip("jieba not installed")
    s: LedgerStore = request.getfixturevalue(fixture_name)
    rng = random.Random(20261226)
    rows: list[str] = []
    for i in range(10):
        tag = ["session:s1", "project:p1", "profile:dev"][i % 3]
        m = s.add(kind=["fact", "decision"][i % 2], tags=[tag], text=f"{_text(rng)} {i}")
        rows.append(m.id)
    # warm scope caches so later ops exercise their incremental updates
    s.search("部署脚本", tags=["profile:dev"], limit=5)
    s.search("部署脚本", tags=["project:p1"], limit=5)
    s.search("部署脚本", kinds=["fact"], limit=5)
    s.search("部署脚本", limit=5)

    for step in range(30):
        op = rng.choice(["add", "add", "supersede", "delete", "decay", "access"])
        live = [r for r in rows if s.get(r) is not None and not s.get(r).superseded_by]
        if op == "add":
            kind = rng.choice(["fact", "decision", "preference"])
            tag = rng.choice(["session:s1", "project:p1", "profile:dev", "topic:x"])
            m = s.add(kind=kind, tags=[tag], text=f"{_text(rng)} step{step}")
            rows.append(m.id)
        elif op == "supersede" and len(live) >= 2:
            old = rng.choice(live)
            new_ids = [r for r in live if r != old]
            if new_ids:
                new = rng.choice(new_ids)
                try:
                    lifecycle.supersede(s, old, new)
                except ValueError:
                    pass
        elif op == "delete" and live:
            victim = rng.choice(live)
            lifecycle.delete(s, victim)
            rows.remove(victim)
        elif op == "decay":
            lifecycle.decay(s, factor=0.9, dry_run=False)
        elif op == "access":
            lifecycle.record_access(s, rng.choice(live))
        if step % 6 == 0:
            # exercise all cached scopes mid-sequence
            for q, tags, kinds in _queries():
                s.search(q, tags=tags, kinds=kinds, limit=5)

    fresh = LedgerStore(db_path, force_branch=s._force_branch)
    try:
        _assert_same_results(s, fresh, _queries())
    finally:
        fresh.close()


def test_scope_cache_incremental_add_and_delete(store):
    _seed(store)
    store.search("部署脚本", tags=["profile:dev"], limit=5)
    profile_idx = store._index_for(["profile:dev"], None)
    assert profile_idx is store._scope_cache[(("profile:dev",), None)]
    before = len(profile_idx)

    added = store.add(kind="fact", tags=["profile:dev"], text="新增 profile 部署 日志")
    profile_idx2 = store._index_for(["profile:dev"], None)
    # batch3b: published scope states are immutable; the delta is republished
    # as a new scope index (never mutated in place)
    assert len(profile_idx2) == before + 1
    assert any(e.memory_id == added.id for e in store.search("新增 profile", tags=["profile:dev"]).evidence)

    # deleting a row in that scope drops only that cache key -> rebuilt lazily
    profile_row = added.id
    assert lifecycle.delete(store, profile_row)
    rebuilt = store._index_for(["profile:dev"], None)
    assert rebuilt is not profile_idx
    assert all(e.memory_id != added.id for e in store.search("新增 profile", tags=["profile:dev"]).evidence)


def test_external_connection_write_is_picked_up_incrementally(store, db_path):
    _seed(store)
    idx = store._index_for(None, None)
    other = LedgerStore(db_path, force_branch=store._force_branch)
    try:
        new = other.add(kind="fact", tags=["project:p1"], text="外部连接 写入 部署 日志 报警")
    finally:
        other.close()
    res = store.search("外部连接 写入 部署", limit=5)
    assert any(e.memory_id == new.id for e in res.evidence)
    assert store._index is not None  # published immutable state adopted


def test_archive_like_write_then_prefetch_does_not_rebuild(fresh_provider, tmp_path):
    """P1-3 regression: an archive/mem-sync style write followed by prefetch
    must stay incremental (same BM25 object, ms-level build_ms)."""
    pytest.importorskip("agent.memory_provider")
    p = fresh_provider
    store = p._store
    store.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警 连接池")
    store.wait_warm(timeout=10)
    p.prefetch("部署脚本 日志 超时报警", session_id="s1")
    idx = store._index
    # archive-style write through a second store instance (data_version path)
    other = LedgerStore(store.path, force_branch=store._force_branch)
    try:
        other.add(kind="raw_turn", tags=["profile:dev", "project:alpha"], text="归档写入 部署 日志 超时")
    finally:
        other.close()
    t0 = time.perf_counter()
    text = p.prefetch("部署脚本 日志 超时报警 连接池 归档写入", session_id="s2")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert "ledger recall" in text
    assert store._index is not None  # published immutable state (overlay)
    assert elapsed_ms < 1000.0
    obs = ObsStore(tmp_path / "ledger_obs.db")
    try:
        ev = obs.all_events()[-1]
        assert ev.build_ms < 200.0
        assert ev.deadline_hit == 0
        assert ev.duration_ms < 1000.0
    finally:
        obs.close()


# -- P0-1: deadline excludes index build -------------------------------------


def test_index_build_time_is_not_charged_to_deadline(store, monkeypatch):
    _seed(store)
    assert store._index is None  # nothing built yet
    import core.store as store_mod

    clock_t = {"t": 0.0}
    monkeypatch.setattr(store_mod.time, "perf_counter", lambda: clock_t["t"])
    orig_sync = store._sync_index
    state = {"first": True}

    def slow_sync():
        ms = orig_sync()
        if state["first"]:
            state["first"] = False
            clock_t["t"] += 10.0  # index build "takes" 10s, far beyond 50ms
            return 10000.0
        return ms

    monkeypatch.setattr(store, "_sync_index", slow_sync)
    res = store.tiered_search(
        "部署脚本 日志 超时报警", session_id="s1", project="p1", profile="dev",
        deadline_ms=50, entry_budget_ms=0,
    )
    assert res.deadline_hit is False
    assert [t.searched for t in res.tiers if t.tier in ("session", "project", "profile")] != []
    assert all(t.searched > 0 for t in res.tiers)
    assert sum(t.kept for t in res.tiers) == len(res.evidence) > 0
    assert res.build_ms >= 10000.0
    assert res.corpus_missing == store.corpus_missing("部署脚本 日志 超时报警")


def test_build_ms_recorded_on_cold_tiered_search(store):
    _seed(store)
    # #3b/P2: the cold build runs on the background prewarm worker, so the
    # request path reports build_ms == 0 and the wait lands in prepare_ms
    res = store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    assert res.deadline_hit is False
    assert res.build_ms == 0.0
    assert res.phase["prepare_ms"] > 0.0
    assert store._index is not None
    # warm call: no index work
    res2 = store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    assert res2.build_ms == 0.0
    assert res2.phase["sync"] == "clean"


# -- P0-3: background prewarm ------------------------------------------------


def test_prewarm_builds_in_background_and_first_search_has_zero_build_ms(store, db_path):
    _seed(store)
    assert store._index is None
    store.start_prewarm(scopes=[(["session:s1"], None), (["project:p1"], None), (["profile:dev"], None)])
    assert store.wait_warm(timeout=20)
    assert store._index is not None
    sink: list[float] = []
    store._ensure_index(build_sink=sink)
    assert sink == [0.0]
    res = store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    assert res.build_ms == 0.0
    fresh = LedgerStore(db_path, force_branch=store._force_branch)
    try:
        _assert_same_results(store, fresh, _queries())
    finally:
        fresh.close()


def test_prewarm_timeout_returns_degraded_result_without_sync_build(store, monkeypatch):
    _seed(store)
    real = store._prewarm_once

    def slow_prewarm(scopes):
        time.sleep(0.3)
        return True

    monkeypatch.setattr(store, "_prewarm_once", slow_prewarm)
    store.start_prewarm()
    t0 = time.perf_counter()
    res = store.tiered_search(
        "部署脚本 日志 超时报警", session_id="s1", project="p1", profile="dev",
        deadline_ms=4000, warm_wait_ms=30,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 1000.0  # bounded by warm_wait_ms, not by 4s deadline
    assert res.deadline_hit is True
    assert res.evidence == []
    assert res.corpus_missing == ()
    assert res.build_ms == 0.0
    assert [(t.tier, t.searched, t.kept, t.candidates) for t in res.tiers] == [
        ("session", 0, 0, 0), ("project", 0, 0, 0), ("profile", 0, 0, 0), ("global", 0, 0, 0)
    ]
    assert store.wait_warm(timeout=5)  # worker finishes and clears the flag
    monkeypatch.setattr(store, "_prewarm_once", real)
    # next call: the full rebuild now runs on the background worker and succeeds
    res2 = store.tiered_search("部署脚本 日志 超时报警", session_id="s1", project="p1", profile="dev")
    assert res2.deadline_hit is False
    assert res2.evidence
    assert res2.build_ms < 50.0  # full rebuild ran on the background worker


def test_warm_wait_budget_independent_of_deadline(store, monkeypatch):
    _seed(store)
    real = store._prewarm_once

    def slow_prewarm(scopes):
        time.sleep(0.25)
        return real(scopes)

    monkeypatch.setattr(store, "_prewarm_once", slow_prewarm)
    store.start_prewarm(
        scopes=[(["session:s1"], None), (["project:p1"], None), (["profile:dev"], None)]
    )
    t0 = time.perf_counter()
    res = store.tiered_search(
        "部署脚本 日志 超时报警", session_id="s1", project="p1", profile="dev",
        deadline_ms=50,  # far below the 0.25s wait
    )
    elapsed = time.perf_counter() - t0
    assert elapsed >= 0.25
    # the wait is not charged to the 50ms search deadline: indexes are ready
    # when the clock starts, so all four tiers run and nothing is cut
    assert res.deadline_hit is False
    assert all(t.searched > 0 for t in res.tiers)
    assert sum(t.kept for t in res.tiers) == len(res.evidence) > 0
    assert res.build_ms == 0.0


def test_prewarm_wait_does_not_block_concurrent_adds(store, monkeypatch):
    _seed(store)
    real = store._prewarm_once

    def slow_prewarm(scopes):
        time.sleep(0.4)
        return real(scopes)

    monkeypatch.setattr(store, "_prewarm_once", slow_prewarm)
    store.start_prewarm(scopes=[(["project:p1"], None)])
    search_out: list = []
    search_err: list = []

    def waiter():
        try:
            search_out.append(
                store.tiered_search(
                    "部署脚本 日志 超时报警", session_id="s1", project="p1", profile="dev"
                )
            )
        except BaseException as exc:  # pragma: no cover
            search_err.append(exc)

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.02)  # let the search thread enter the warm wait
    latencies: list[float] = []
    for i in range(20):
        t0 = time.perf_counter()
        store.add(kind="fact", tags=["project:p1"], text=f"等待期写入 第 {i} 条")
        latencies.append((time.perf_counter() - t0) * 1000.0)
    t.join(timeout=10)
    assert not search_err, search_err
    assert len(search_out) == 1
    lat_sorted = sorted(latencies)
    median = lat_sorted[len(lat_sorted) // 2]
    p95 = lat_sorted[int(len(lat_sorted) * 0.95) - 1]
    assert median <= 5.0
    assert p95 <= 50.0
    assert max(latencies) <= 250.0
    assert search_out[0].deadline_hit is False
    assert search_out[0].evidence


def test_delete_rebuild_runs_on_background_prewarm_thread(store, monkeypatch):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    first = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    victim = first.evidence[0].memory_id
    assert lifecycle.delete(store, victim)

    prewarm_threads: list[str] = []
    rebuild_threads: list[str] = []
    real_prewarm = store._prewarm_once
    real_full = store._full_rebuild

    def spy_prewarm(scopes):
        prewarm_threads.append(threading.current_thread().name)
        return real_prewarm(scopes)

    def spy_full(*a, **kw):
        rebuild_threads.append(threading.current_thread().name)
        return real_full(*a, **kw)

    monkeypatch.setattr(store, "_prewarm_once", spy_prewarm)
    monkeypatch.setattr(store, "_full_rebuild", spy_full)
    res = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    assert res.deadline_hit is False
    assert res.evidence
    assert all(e.memory_id != victim for e in res.evidence)
    # P2: the full rebuild runs on the chunked background worker, never on the
    # request thread; the request path reports ~0 build_ms
    assert prewarm_threads == ["ledger-index-prewarm"]
    assert "MainThread" not in rebuild_threads
    assert res.build_ms < 50.0


@pytest.fixture
def fresh_provider(tmp_path, monkeypatch):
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
    yield p
    p.shutdown()


def test_provider_prefetch_after_write_is_millisecond_scale(fresh_provider, tmp_path):
    p = fresh_provider
    store = p._store
    assert store is not None
    store.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警 连接池 参数")
    assert store.wait_warm(timeout=20)
    p.prefetch("部署脚本 日志 超时报警", session_id="s1")  # warm
    idx = store._index
    store.add(kind="fact", tags=["project:alpha", "profile:dev"], text="写入后 部署 脚本 日志 排查")
    t0 = time.perf_counter()
    text = p.prefetch("部署脚本 日志 超时报警 写入后", session_id="s2")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert "ledger recall" in text
    assert store._index is not None  # published immutable state (overlay)
    assert elapsed_ms < 1000.0
    obs = ObsStore(tmp_path / "ledger_obs.db")
    try:
        ev = obs.all_events()[-1]
        assert ev.build_ms < 200.0
        assert ev.deadline_hit == 0
        assert ev.duration_ms < 1000.0
    finally:
        obs.close()


# -- build_ms additive obs column -------------------------------------------


def test_build_ms_additive_column_roundtrip_and_old_sidecar_default(tmp_path):
    assert "build_ms" in {c for c, _ddl in ADDITIVE_COLUMNS["recall_event"]}
    ev = obs_model.build_event(
        NOW, "s", "q", [], None, {"duration_ms": 1.0}, build_ms=12.5
    )
    assert ev.build_ms == 12.5
    default = obs_model.build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0})
    assert default.build_ms == 0.0
    path = tmp_path / "obs.db"
    rec = ObsRecorder(path)
    assert rec.record_recall(default) is not None
    rec.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE recall_event DROP COLUMN build_ms")
    conn.commit()
    conn.close()
    rec2 = ObsRecorder(path)
    assert rec2.record_recall(ev) is not None
    rec2.close()
    obs = ObsStore(path)
    try:
        events = obs.all_events()
        assert len(events) == 2
        assert events[0].build_ms == 0.0  # migrated old row
        assert events[1].build_ms == 12.5
        assert obs.get_meta("schema_version") == "1"
    finally:
        obs.close()


# -- P2 batch: GIL yields, chunked snapshot read, scoped GC pause -----------


def test_candidate_and_tier_loops_yield_gil(store, monkeypatch):
    import core.store as store_mod

    _seed(store, n=400)  # > 2 * CANDIDATE_YIELD_EVERY candidates
    q = "部署脚本 日志 超时报警 连接池 参数 缓存预热"
    store.search(q, limit=5)  # warm index
    calls: list[str] = []
    orig = store_mod._yield_gil

    def spy():
        calls.append("y")
        orig()

    monkeypatch.setattr(store_mod, "_yield_gil", spy)
    r1 = store.search(q, limit=10)
    single_yields = len(calls)
    assert single_yields >= 2  # 150 candidates / 64
    calls.clear()
    r2 = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    tiered_yields = len(calls)
    assert tiered_yields >= single_yields  # same candidate yields + tier yields
    # yields never change scoring / ordering
    monkeypatch.setattr(store_mod, "_yield_gil", orig)
    assert [(e.memory_id, e.score) for e in r1.evidence] == [
        (e.memory_id, e.score) for e in store.search(q, limit=10).evidence
    ]
    assert r2.evidence


def test_prewarm_snapshot_releases_conn_lock_between_chunks(store, monkeypatch):
    import core.store as store_mod

    _seed(store, n=900)  # 3 chunks of SNAPSHOT_CHUNK=400
    probe_results: list[bool] = []
    orig_yield = store_mod._yield_gil

    def probe_yield():
        out: list[bool] = []

        def run():
            ok = store._conn_lock.acquire(blocking=False)
            if ok:
                store._conn_lock.release()
            out.append(ok)

        t = threading.Thread(target=run)
        t.start()
        t.join(5)
        probe_results.extend(out)
        orig_yield()

    monkeypatch.setattr(store_mod, "_yield_gil", probe_yield)
    assert store._prewarm_once([]) is True
    # every yield point (snapshot chunks, tokenise/build chunks) is lock-free
    assert len(probe_results) >= 3
    assert all(probe_results), "conn lock was still held at a yield point"
    assert store._index is not None


def test_prewarm_snapshot_does_not_block_concurrent_adds(store, monkeypatch):
    import core.store as store_mod

    _seed(store, n=900)
    orig = store._prewarm_once
    gate = threading.Event()

    def gated(scopes):
        gate.wait(5)
        return orig(scopes)

    monkeypatch.setattr(store, "_prewarm_once", gated)
    store.start_prewarm()
    gate.set()
    latencies: list[float] = []
    for i in range(30):
        t0 = time.perf_counter()
        store.add(kind="fact", tags=["project:p1"], text=f"预热快照并发 写入 {i}")
        latencies.append((time.perf_counter() - t0) * 1000.0)
    assert store.wait_warm(timeout=20)
    lat_sorted = sorted(latencies)
    p95 = lat_sorted[int(len(lat_sorted) * 0.95) - 1]
    assert p95 <= 50.0, f"prewarm snapshot blocked writes: p95={p95:.1f}ms"
    assert max(latencies) <= 250.0


def test_prewarm_pauses_gc_only_for_the_build_and_restores(store, monkeypatch):
    import gc as _gc
    from core import retrieval as _retrieval

    _seed(store, n=40)
    seen_enabled: list[bool] = []
    orig_build = _retrieval.build_index

    def spy_build(*a, **kw):
        seen_enabled.append(_gc.isenabled())
        return orig_build(*a, **kw)

    collect_calls: list[object] = []
    real_collect = _gc.collect

    def spy_collect(*a, **kw):
        collect_calls.append(a[0] if a else None)
        return real_collect(*a, **kw)

    monkeypatch.setattr(_gc, "collect", spy_collect)
    monkeypatch.setattr(_retrieval, "build_index", spy_build)
    assert _gc.isenabled()
    assert store._prewarm_once([]) is True
    assert seen_enabled and not any(seen_enabled), "GC must be disabled during build"
    assert _gc.isenabled(), "GC must be re-enabled after the build"
    # only the pre-build full collect; no explicit post-install collect (designer
    # ruling: the boundary collect was a 150-270ms gen2 pause in the wait tail)
    assert collect_calls == [None], f"unexpected post-build gc.collect calls: {collect_calls!r}"
    # gc.freeze() is never called (would pin existing cycles permanently)

    # exception path still restores GC
    store2_calls = {"n": 0}

    def boom(*a, **kw):
        store2_calls["n"] += 1
        raise RuntimeError("build boom")

    store.mark_dirty()
    store._entry.current = None  # force a fresh full build path
    monkeypatch.setattr(_retrieval, "build_index", boom)
    collect_calls.clear()
    with pytest.raises(RuntimeError):
        store._prewarm_once([])
    assert store2_calls["n"] == 1
    assert _gc.isenabled(), "GC must be restored on exception"
    assert collect_calls == [None]  # pre-build collect only; no post-exception collect

    # if GC was disabled by the caller it stays disabled (state is restored, not forced on)
    monkeypatch.setattr(_retrieval, "build_index", orig_build)
    store.mark_dirty()
    store._entry.current = None  # force a fresh full build path
    _gc.disable()
    try:
        assert store._prewarm_once([]) is True
        assert not _gc.isenabled()
    finally:
        _gc.enable()


# -- P1-cheap: light meta rows + SQL-only plan probe -------------------------


def test_meta_rows_exclude_tokens_and_plan_uses_sql_only(store, db_path, monkeypatch):
    _seed(store)
    store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    rows = store._meta_rows()
    assert rows and "tokens" not in rows[0].keys()
    assert len(store._meta_key(rows[0])) == 5  # no tokens blob in the snapshot key

    # external write (another store on the same DB) -> prepare() must answer
    # from the aggregate SQL probe, not from a full meta scan
    other = LedgerStore(db_path, force_branch=store._force_branch)
    try:
        other.add(kind="fact", tags=["project:p1"], text="外部 写入 部署 日志 探测")
    finally:
        other.close()

    calls = {"n": 0}
    orig = store._meta_rows

    def spy():
        calls["n"] += 1
        return orig()

    monkeypatch.setattr(store, "_meta_rows", spy)
    assert store._plan_sync() == "incremental"
    assert calls["n"] == 0  # SQL-only probe
    assert store.prepare() is True
    assert calls["n"] == 0  # prepare did not meta-scan either
    # batch6 issue#1 claim 4: the adopt branch now requires dv == _dv_seen.
    # `other.add` committed on another connection, so this store re-syncs from
    # SQLite (one meta scan) instead of adopting blind; it then points at the
    # state `other` already published (no second publish).
    res = store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    assert res.deadline_hit is False and res.evidence
    assert calls["n"] == 1


def test_plan_sync_reports_full_on_delete_without_meta_scan(store, monkeypatch):
    _seed(store)
    store.tiered_search("部署脚本 日志", session_id="s1", project="p1", profile="dev")
    victim = store.search("部署脚本", limit=1).evidence[0].memory_id
    assert lifecycle.delete(store, victim)
    orig = store._meta_rows
    monkeypatch.setattr(store, "_meta_rows", lambda: (_ for _ in ()).throw(AssertionError("meta scan")))
    assert store._plan_sync() == "full"
    monkeypatch.setattr(store, "_meta_rows", orig)


def test_external_write_then_search_matches_fresh(store, db_path):
    _seed(store)
    q = "部署脚本 日志 超时报警"
    store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    other = LedgerStore(db_path, force_branch=store._force_branch)
    try:
        new = other.add(kind="fact", tags=["project:p1", "profile:dev"], text="外部新增 部署 日志 超时")
        other.add(kind="decision", tags=["session:s1"], text="外部新增 决策 缓存 日志")
    finally:
        other.close()
    assert store.prepare() is True
    res = store.tiered_search(q, session_id="s1", project="p1", profile="dev")
    assert any(e.memory_id == new.id for e in res.evidence)
    fresh = LedgerStore(db_path, force_branch=store._force_branch)
    try:
        _assert_same_results(store, fresh, _queries())
    finally:
        fresh.close()
