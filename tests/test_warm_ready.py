"""warm_ready additive column + invariant + raw_turn 8000-char truncation."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.models import TieredResult  # noqa: F401
from core.obs.model import ROW_COLUMNS, build_event
from core.store import LedgerStore

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def test_warm_ready_build_event_and_invariant():
    assert "warm_ready" in ROW_COLUMNS
    ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, deadline_hit=True, warm_ready=False)
    assert ev.deadline_hit == 1 and ev.warm_ready == 0
    ok = build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, deadline_hit=False)
    assert ok.deadline_hit == 0 and ok.warm_ready == 1
    with pytest.raises(AssertionError):
        build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, deadline_hit=False, warm_ready=False)


def test_tiered_search_warm_ready_flags(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "wr.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署 脚本 日志 超时报警")
        st.start_prewarm(scopes=[])
        assert st.wait_warm(timeout=10)
        ok = st.tiered_search("部署 脚本 日志", session_id="s1", project="alpha", profile="dev")
        assert ok.deadline_hit is False and ok.warm_ready is True
        monkeypatch.setattr(st, "prepare", lambda *a, **k: False)
        deg = st.tiered_search("部署 脚本 日志", session_id="s1", project="alpha", profile="dev")
        assert deg.deadline_hit is True and deg.warm_ready is False
    finally:
        st.close()


def test_raw_turn_truncated_to_8000_head_tail(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "rt.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    from adapter.provider import LedgerProvider

    p = LedgerProvider()
    try:
        p.initialize("s1", hermes_home=str(tmp_path), platform="cli", agent_context="primary",
                     agent_workspace="hermes", cwd="C:/work/alpha", resumed=False, message_count=0)
        user = "甲" * 5000
        assistant = "乙" * 5000
        p.sync_turn(user, assistant, session_id="s1")
        rows = [m for m in p._store.live_rows() if m.kind == "raw_turn"]
        assert rows
        text = rows[-1].text
        assert len(text) == 8000
        assert text[4000] == "\n"
        assert text.startswith("甲") and text.endswith("乙")
    finally:
        p.shutdown()


# -- two-phase prewarm (global installed first) -------------------------------


def test_two_phase_partial_returns_global_evidence(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "tp.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警 连接池")
        st.start_prewarm(scopes=[])
        assert st.wait_warm(timeout=10)
        assert st._index is not None
        monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        res = st.tiered_search(
            "部署脚本 日志 超时", session_id="sess-new", project="proj-new",
            profile="prof-new", warm_wait_ms=20,
        )
        assert res.deadline_hit is True and res.warm_ready is False
        assert res.evidence, "global evidence must survive the scope timeout"
        traces = {t.tier: t for t in res.tiers}
        for name in ("session", "project", "profile"):
            assert traces[name].searched == 0 and traces[name].kept == 0
            assert traces[name].duration_ms == 0.0
        # carry_over passes the unspent budgets down to the global tier
        assert [traces[n].effective_budget for n in ("session", "project", "profile", "global")] == [2, 5, 7, 10]
        assert traces["global"].searched > 0 and traces["global"].kept > 0
        assert res.corpus_missing == st.corpus_missing("部署脚本 日志 超时")
        assert res.phase["prepare_ms"] >= 15
        assert set(res.phase) == {"prepare_ms", "lock_wait_ms", "tiers_ms", "other_ms", "sync", "dirty"}
    finally:
        st.close()


def test_two_phase_global_not_ready_degrades_empty(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "tp0.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警")
        monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev", warm_wait_ms=20,
        )
        assert res.deadline_hit is True and res.warm_ready is False
        assert res.evidence == [] and res.corpus_missing == ()
        assert all(t.searched == 0 and t.kept == 0 for t in res.tiers)
        assert [t.effective_budget for t in res.tiers] == [2, 5, 7, 10]
        assert res.phase["prepare_ms"] >= 15
    finally:
        st.close()


def test_warm_store_new_scope_partial_has_global_evidence(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "tp2.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["session:s1"], text="部署脚本 日志 超时报警")
        st.start_prewarm(scopes=[(["session:s1"], None)])
        assert st.wait_warm(timeout=10)
        # a scope cache hit + a missing scope: only the missing tier degrades
        monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        st._warming = False
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="brand-new", profile="dev",
            warm_wait_ms=15,
        )
        assert res.deadline_hit is True and res.warm_ready is False
        traces = {t.tier: t for t in res.tiers}
        assert traces["session"].searched > 0 and traces["session"].kept > 0
        assert traces["project"].searched == 0 and traces["project"].duration_ms == 0.0
        assert res.evidence
    finally:
        st.close()


# -- ENTRY_BUDGET_MS wall-clock entry budget ----------------------------------


def test_entry_budget_constant_and_env(monkeypatch):
    import core.store as store_mod

    assert store_mod.ENTRY_BUDGET_MS == 7000.0
    assert store_mod.ENTRY_GLOBAL_RESERVE_MS == 400.0
    assert store_mod.ENTRY_BUDGET_MIN_MS == 500.0
    assert store_mod.ENTRY_BUDGET_MAX_MS == 30000.0
    monkeypatch.delenv(store_mod.ENV_ENTRY_BUDGET_MS, raising=False)
    assert store_mod.resolve_entry_budget_ms() == 7000.0
    monkeypatch.setenv(store_mod.ENV_ENTRY_BUDGET_MS, "500")
    assert store_mod.resolve_entry_budget_ms() == 500.0
    monkeypatch.setenv(store_mod.ENV_ENTRY_BUDGET_MS, "30000")
    assert store_mod.resolve_entry_budget_ms() == 30000.0
    # env/config path is clamped to [500, 30000]: out-of-range falls back to
    # 7000 with a warning (env can never disable the budget online)
    for bad in ("499", "30001", "0", "-5", "abc", "nan", "inf"):
        monkeypatch.setenv(store_mod.ENV_ENTRY_BUDGET_MS, bad)
        assert store_mod.resolve_entry_budget_ms() == 7000.0
        value, warning = store_mod.parse_entry_budget_ms(bad)
        assert value == 7000.0 and warning and "LEDGER_ENTRY_BUDGET_MS" in warning
    # explicit kwarg path (tests/internal): <=0 disables, small values untouched
    assert store_mod.resolve_entry_budget_ms(0) == 0.0
    assert store_mod.resolve_entry_budget_ms(80) == 80.0


def test_entry_budget_lock_wait_is_recorded(tmp_path):
    """batch3c: a clean published state scores WITHOUT waiting on build_lock;
    a stale store waits for build_lock within the entry budget and falls back
    to its last frozen state (deadline_hit=1, warm_ready=0, lock_wait recorded).
    """
    import threading
    import time as _t

    db = tmp_path / "lock.db"
    st = LedgerStore(db, force_branch="bigram")
    other = LedgerStore(db, force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警")
        st.tiered_search("部署 日志", session_id="s1", project="alpha", profile="dev")

        # --- clean state: holding build_lock does not block the reader -------
        held = threading.Event()
        release = threading.Event()

        def holder():
            with st._entry.build_lock:
                held.set()
                release.wait(2.0)

        th = threading.Thread(target=holder)
        th.start()
        assert held.wait(2.0)
        try:
            clean = st.tiered_search(
                "部署 日志", session_id="s1", project="alpha", profile="dev",
                entry_budget_ms=1000,
            )
            assert clean.deadline_hit is False and clean.warm_ready is True
            assert clean.evidence
            assert clean.phase["lock_wait_ms"] < 20.0
        finally:
            release.set()
            th.join(2.0)

        # --- manufacture stale via another store, then hold build_lock ------
        new = other.add(
            kind="fact", tags=["project:alpha"], text="量子香蕉 陈旧 快照 词条"
        )
        held2 = threading.Event()
        release2 = threading.Event()

        def holder2():
            with st._entry.build_lock:
                held2.set()
                release2.wait(3.0)

        th2 = threading.Thread(target=holder2)
        th2.start()
        assert held2.wait(2.0)
        try:
            t0 = _t.perf_counter()
            stale = st.tiered_search(
                "部署 日志", session_id="s1", project="alpha", profile="dev",
                entry_budget_ms=800,
            )
            elapsed_ms = (_t.perf_counter() - t0) * 1000.0
            assert stale.deadline_hit is True and stale.warm_ready is False
            assert stale.evidence, "stale frozen snapshot must still produce evidence"
            assert new.id not in [e.memory_id for e in stale.evidence]
            # entry 800 + reserve 400 = 1200ms hard ceiling; prepare consumes
            # ~entry-reserve (400ms), wait stops at hard - now - quota (~600ms)
            assert stale.phase["lock_wait_ms"] >= 400.0
            assert elapsed_ms < 1600.0
        finally:
            release2.set()
            th2.join(2.0)
        # once the lock is free the same call refreshes and sees the new row
        ok = st.tiered_search(
            "量子香蕉", session_id="s1", project="alpha", profile="dev",
            entry_budget_ms=1000,
        )
        assert ok.deadline_hit is False
        assert new.id in [e.memory_id for e in ok.evidence]
    finally:
        st.close()
        other.close()


def test_entry_budget_caps_prepare_wait(tmp_path, monkeypatch):
    import time as _t

    st = LedgerStore(tmp_path / "cap.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警")
        monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        t0 = _t.perf_counter()
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            warm_wait_ms=5000, entry_budget_ms=80,
        )
        elapsed_ms = (_t.perf_counter() - t0) * 1000.0
        assert res.deadline_hit is True and res.warm_ready is False
        assert res.evidence == []
        assert elapsed_ms < 1000.0  # warm_wait_ms=5000 was capped by the entry budget
        # 80ms entry budget, reserve = min(400, budget/2) = 40ms -> prepare waits ~40ms
        assert 25.0 <= res.phase["prepare_ms"] < 500.0
    finally:
        st.close()


def test_entry_budget_tier_checkpoint_sets_deadline_hit(tmp_path, monkeypatch):
    import time as _t

    st = LedgerStore(tmp_path / "tier.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["session:s1"], text="部署脚本 日志 超时报警")
        st.add(kind="fact", tags=["project:alpha"], text="项目 部署 日志 超时")
        st.add(kind="fact", tags=["topic:other"], text="全局 部署 日志 超时")
        st.tiered_search("部署 日志", session_id="s1", project="alpha", profile="dev")
        orig = st.search
        calls = {"n": 0}

        def slow(*args, **kwargs):
            out = orig(*args, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                _t.sleep(0.2)
            return out

        monkeypatch.setattr(st, "search", slow)
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            deadline_ms=4000, entry_budget_ms=150,
        )
        assert res.deadline_hit is True
        # every index was ready -> warm_ready stays 1 (only wall clock tripped)
        assert res.warm_ready is True
        traces = {t.tier: t for t in res.tiers}
        assert traces["session"].kept > 0
        assert traces["global"].searched == 0 and traces["global"].kept == 0
        assert set(res.phase) == {"prepare_ms", "lock_wait_ms", "tiers_ms", "other_ms", "sync", "dirty"}
    finally:
        st.close()


def test_prepare_wait_shrinks_with_entry_remaining(tmp_path, monkeypatch):
    """prepare's wait is min(warm_wait_ms, entry remaining - reserve): a short
    warm_wait_ms is honoured, a long one shrinks to the entry cap."""
    import time as _t

    st1 = LedgerStore(tmp_path / "p1.db", force_branch="bigram")
    st2 = LedgerStore(tmp_path / "p2.db", force_branch="bigram")
    try:
        for st in (st1, st2):
            st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警")
            monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        r_short = st1.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            warm_wait_ms=50, entry_budget_ms=1200,
        )
        r_long = st2.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            warm_wait_ms=6000, entry_budget_ms=1200,
        )
        assert r_short.deadline_hit and r_short.warm_ready is False and r_short.evidence == []
        assert r_long.deadline_hit and r_long.warm_ready is False and r_long.evidence == []
        # short: bounded by warm_wait_ms=50; long: bounded by entry-reserve=800ms
        assert 30.0 <= r_short.phase["prepare_ms"] < 300.0
        assert 650.0 <= r_long.phase["prepare_ms"] < 1150.0
        assert r_long.duration_ms < 1250.0
    finally:
        st1.close()
        st2.close()


def test_global_only_fallback_when_lock_times_out(tmp_path):
    """batch3c: holding build_lock with a clean published state does not
    block readers; no silent global-only degradation and lock_wait ~ 0."""
    import threading
    import time as _t

    st = LedgerStore(tmp_path / "go.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警")
        st.tiered_search("部署 日志", session_id="s1", project="alpha", profile="dev")
        held = threading.Event()

        def holder():
            with st._entry.build_lock:
                held.set()
                _t.sleep(0.5)

        th = threading.Thread(target=holder)
        th.start()
        assert held.wait(2.0)
        t0 = _t.perf_counter()
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            deadline_ms=4000, entry_budget_ms=1000,
        )
        elapsed_ms = (_t.perf_counter() - t0) * 1000.0
        th.join(2.0)
        assert res.deadline_hit is False and res.warm_ready is True
        assert res.evidence
        assert res.phase["lock_wait_ms"] < 20.0
        assert elapsed_ms < 400.0
        traces = {t.tier: t for t in res.tiers}
        assert traces["global"].searched > 0
    finally:
        st.close()


def test_global_only_after_prepare_timeout_and_lock_timeout(tmp_path, monkeypatch):
    """prepare timed out with global ready: clean state scores immediately
    (lock_wait ~ 0, no search lock); non-global tiers degrade to zero traces
    with carry-over rollover and warm_ready=False."""
    import time as _t

    from core.store import PrepareOutcome

    st = LedgerStore(tmp_path / "go2.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署脚本 日志 超时报警")
        st.tiered_search("部署 日志", session_id="s1", project="alpha", profile="dev")
        orig_prepare = st.prepare

        def partial_prepare(warm_wait_ms=None, scopes=(), *, entry_deadline=None, detail=False):
            out = orig_prepare(warm_wait_ms, scopes, entry_deadline=entry_deadline, detail=True)
            assert isinstance(out, PrepareOutcome)
            if detail:
                return PrepareOutcome(True, frozenset(), out.requested, True, 1.0)
            return False

        monkeypatch.setattr(st, "prepare", partial_prepare)
        t0 = _t.perf_counter()
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            deadline_ms=4000, entry_budget_ms=1000,
        )
        elapsed_ms = (_t.perf_counter() - t0) * 1000.0
        assert res.deadline_hit is True and res.warm_ready is False
        assert res.evidence, "global evidence must survive prepare timeout"
        traces = {t.tier: t for t in res.tiers}
        for name in ("session", "project", "profile"):
            assert traces[name].searched == 0 and traces[name].kept == 0
            assert traces[name].duration_ms == 0.0
        assert [traces[n].effective_budget for n in ("session", "project", "profile", "global")] == [2, 5, 7, 10]
        assert traces["global"].searched > 0 and traces["global"].kept > 0
        assert res.phase["lock_wait_ms"] < 20.0
        assert elapsed_ms < 1200.0
    finally:
        st.close()


def test_prepare_loop_deadline_bounded_by_wait_slice(tmp_path, monkeypatch):
    """prepare runs ONE _plan_sync and the loop only polls in-memory flags;
    the deadline check bounds overshoot to at most one 20ms wait slice."""
    import core.store as store_mod

    st = LedgerStore(tmp_path / "pb.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署 日志 超时")
        monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        clock = {"t": 0.0}
        monkeypatch.setattr(store_mod.time, "perf_counter", lambda: clock["t"])
        plan_calls = {"n": 0}
        orig_plan = st._plan_sync

        def spy_plan():
            plan_calls["n"] += 1
            return orig_plan()

        monkeypatch.setattr(st, "_plan_sync", spy_plan)

        def fake_wait(timeout=None):
            clock["t"] += 0.02  # each wait slice costs 20ms of fake time
            return False

        monkeypatch.setattr(st, "wait_warm", fake_wait)
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            warm_wait_ms=100, entry_budget_ms=0,
        )
        assert res.deadline_hit is True and res.warm_ready is False and res.evidence == []
        assert plan_calls["n"] == 1, "prepare must not re-run _plan_sync in the loop"
        assert 100.0 <= res.phase["prepare_ms"] <= 150.0
    finally:
        st.close()


def test_prepare_slow_plan_counts_inside_budget(tmp_path, monkeypatch):
    import time as _t

    st = LedgerStore(tmp_path / "ps.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署 日志 超时")
        monkeypatch.setattr(st, "start_prewarm", lambda *a, **k: None)
        orig_plan = st._plan_sync
        calls = {"n": 0}

        def slow_plan():
            calls["n"] += 1
            if calls["n"] == 1:
                _t.sleep(0.05)  # one slow plan probe, charged inside the budget
            return orig_plan()

        monkeypatch.setattr(st, "_plan_sync", slow_plan)
        t0 = _t.perf_counter()
        res = st.tiered_search(
            "部署 日志", session_id="s1", project="alpha", profile="dev",
            warm_wait_ms=120, entry_budget_ms=0,
        )
        elapsed_ms = (_t.perf_counter() - t0) * 1000.0
        assert calls["n"] == 1
        assert res.deadline_hit is True and res.evidence == []
        # 50ms plan + ~70ms wait = ~120ms; re-probing each loop would overshoot
        assert elapsed_ms < 240.0
        assert res.phase["prepare_ms"] < 220.0
    finally:
        st.close()


def test_searched_counts_scored_and_keeps_partial_on_deadline(tmp_path, monkeypatch):
    from core import retrieval
    import core.store as store_mod

    st = LedgerStore(tmp_path / "sc.db", force_branch="bigram")
    try:
        for i in range(5):
            st.add(kind="fact", tags=["project:p"], text=f"部署脚本 日志 超时 报警 第 {i} 条")
        st.search("部署脚本 日志", tags=["project:p"], limit=5)  # warm
        clock = {"t": 0.0}
        monkeypatch.setattr(store_mod.time, "perf_counter", lambda: clock["t"])
        orig_cov = retrieval.coverage_fields

        def slow_cov(*a, **kw):
            out = orig_cov(*a, **kw)
            clock["t"] += 0.1  # one candidate costs 100ms
            return out

        monkeypatch.setattr(retrieval, "coverage_fields", slow_cov)
        res = st.search("部署脚本 日志", tags=["project:p"], limit=10, deadline_ms=50)
        assert res.deadline_hit is True
        # searched = candidates actually scored (not len(index)); the unscored
        # tail is visible in deadline_cut, and the scored candidate is kept
        assert res.searched == 1
        assert res.deadline_cut >= 4
        assert res.candidate_cap == 0
        assert len(res.evidence) == 1
    finally:
        st.close()


def test_degraded_global_candidate_cap_normal_path_untruncated(tmp_path, monkeypatch):
    from core.store import PrepareOutcome, DEGRADED_GLOBAL_CANDIDATE_CAP

    assert DEGRADED_GLOBAL_CANDIDATE_CAP == 1500
    st = LedgerStore(tmp_path / "cap1500.db", force_branch="bigram")
    try:
        with st.batch():
            for i in range(1600):
                st.add(kind="fact", tags=["project:alpha"], text=f"部署脚本 日志 超时报警 第 {i} 条")
        norm = st.tiered_search("部署脚本 日志", session_id="s1", project="alpha", profile="dev")
        nt = {t.tier: t for t in norm.tiers}
        # normal path: top_k=searched (no candidate cap), all candidates scored
        assert nt["global"].candidate_cap == 0
        assert nt["global"].searched == 1600
        assert nt["global"].deadline_cut == 0
        assert nt["global"].kept >= 1

        orig_prepare = st.prepare

        def partial_prepare(warm_wait_ms=None, scopes=(), *, entry_deadline=None, detail=False):
            out = orig_prepare(warm_wait_ms, scopes, entry_deadline=entry_deadline, detail=True)
            assert isinstance(out, PrepareOutcome)
            if detail:
                return PrepareOutcome(True, frozenset(), out.requested, True, 1.0)
            return False

        monkeypatch.setattr(st, "prepare", partial_prepare)
        deg = st.tiered_search("部署脚本 日志", session_id="s1", project="alpha", profile="dev")
        assert deg.deadline_hit is True and deg.warm_ready is False
        assert deg.evidence, "degraded exit must still return global evidence"
        dt = {t.tier: t for t in deg.tiers}
        g = dt["global"]
        assert g.candidate_cap == 1500
        assert 0 < g.searched <= 1500
        assert g.candidates > 0 and g.kept >= 1
        assert g.deadline_cut == 0
        assert g.kept == min(10, g.effective_budget)
        for name in ("session", "project", "profile"):
            assert dt[name].searched == 0 and dt[name].kept == 0
            assert dt[name].duration_ms == 0.0
    finally:
        st.close()


def test_degraded_floor_bounds_cost_at_hard_deadline(tmp_path, monkeypatch):
    """Fake-clock check for the batch2d contract: with the lock acquired 1ms
    before hard_deadline, the degraded global pass still hits the floor
    guarantee (searched>=100, kept>=1) inside the 7500ms wall and its lock
    retry timeout leaves the scoring quota out of the lock wait."""
    import core.store as store_mod
    from core.store import (
        DEGRADED_GLOBAL_CANDIDATE_CAP,
        DEGRADED_GLOBAL_FLOOR_CANDIDATES,
        DEGRADED_SCORE_QUOTA_MS,
        PrepareOutcome,
    )

    assert DEGRADED_SCORE_QUOTA_MS == 200.0
    assert DEGRADED_GLOBAL_FLOOR_CANDIDATES == 100
    st = LedgerStore(tmp_path / "floor.db", force_branch="bigram")
    try:
        with st.batch():
            for i in range(1600):
                st.add(kind="fact", tags=["project:alpha"], text=f"部署脚本 日志 超时报警 第 {i} 条")
        st.tiered_search("部署脚本 日志", session_id="s1", project="alpha", profile="dev")  # warm
        clock = {"t": 0.0}
        monkeypatch.setattr(store_mod.time, "perf_counter", lambda: clock["t"])
        orig_prepare = st.prepare

        def timed_out_prepare(warm_wait_ms=None, scopes=(), *, entry_deadline=None, detail=False):
            out = orig_prepare(warm_wait_ms, scopes, entry_deadline=entry_deadline, detail=True)
            if detail:
                # entry_budget 1000ms -> reserve 400ms -> hard_deadline 1400ms;
                # jump to hard_deadline - 1ms with global ready, prepare timed out
                clock["t"] = 1.399
                return PrepareOutcome(True, frozenset(), out.requested, True, 1.0)
            return False

        monkeypatch.setattr(st, "prepare", timed_out_prepare)
        res = st.tiered_search(
            "部署脚本 日志", session_id="s1", project="alpha", profile="dev",
            warm_wait_ms=6000, entry_budget_ms=1000,
        )
        # batch3c: scoring no longer waits on a search lock; the clean state
        # is used directly (lock_wait_ms == 0) and the wall only cuts candidates
        assert res.phase["lock_wait_ms"] == 0.0
        assert res.duration_ms <= 7500.0
        assert res.deadline_hit is True and res.warm_ready is False
        assert res.evidence
        g = {t.tier: t for t in res.tiers}["global"]
        assert g.kept >= 1
        assert g.searched >= DEGRADED_GLOBAL_FLOOR_CANDIDATES
        assert g.candidate_cap in (DEGRADED_GLOBAL_CANDIDATE_CAP, 3000)
        for name in ("session", "project", "profile"):
            tt = {t.tier: t for t in res.tiers}[name]
            assert tt.searched == 0 and tt.kept == 0
    finally:
        st.close()
