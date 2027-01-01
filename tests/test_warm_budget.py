"""batch4 contract 2 tests: prewarm budget priced in tokens + capacity decision.

Covers designer §5:
  * est_build_ms rounding/monotonicity + module constant read at call time;
  * stats: warm_tokens_global == sum(len(tokens[id])) over state.row_order,
    warm_est_global_ms == est_build_ms(tokens_global), warm_est_scopes_ms;
  * capacity: over budget -> start_prewarm still completes (background
    self-heal), the first search returns within budget+20ms with
    deadline_hit=1, a later search is warm (warm_ready / no deadline_hit) and
    has evidence; over-budget WARNING logged once per entry;
  * normal capacity: warm_over_budget False and tiered_search has no
    deadline_hit after prewarm;
  * scope order: stats()["warm_scope_order"] sorted by est ascending, tie by
    label, independent of request order / set hash order.
"""

from __future__ import annotations

import shutil
import time

import pytest

from core import store as store_mod
from core.index_registry import registry
from core.store import LedgerStore


def _entry_for(db_path, branch="bigram"):
    want = str(db_path.resolve())
    for entry in registry.entries.values():
        if entry.key[0] == want and entry.key[1] == branch:
            return entry
    return None


def _stats_for(db_path, branch="bigram"):
    want = str(db_path.resolve())
    for k, v in registry.stats().items():
        if want.replace("\\", "/").lower() in k.lower().replace("\\", "/") and branch in k:
            return v
    return {}


def _seed(st: LedgerStore, n: int = 60, words: int = 4) -> None:
    with st.batch():
        for i in range(n):
            st.add(
                kind="fact",
                tags=["project:p"],
                text=f"部署 脚本 日志 行 {i} " + " ".join(f"w{i}_{j}" for j in range(words)),
            )


def test_est_build_ms_rounding_and_monotonic(monkeypatch):
    est = store_mod.est_build_ms
    assert est(0) == 0.0
    assert est(1) == pytest.approx(1.2)
    assert est(999) == pytest.approx(1.2)
    assert est(1000) == pytest.approx(1.2)
    assert est(1001) == pytest.approx(2.4)
    assert est(1_000_001) == pytest.approx(1001 * 1.2)
    samples = [0, 1, 999, 1000, 1001, 5000, 1_000_001]
    vals = [est(n) for n in samples]
    assert vals == sorted(vals)
    # calibration is read at call time (tests can monkeypatch it)
    monkeypatch.setattr(store_mod, "WARM_COST_MS_PER_1K_TOKENS", 2.5)
    assert est(1000) == pytest.approx(2.5)
    assert est(2001) == pytest.approx(7.5)


def test_tokens_global_and_normal_capacity_stats(tmp_path):
    db = tmp_path / "wb.db"
    st = LedgerStore(db, force_branch="bigram")
    try:
        _seed(st, n=60, words=4)
        st.start_prewarm(scopes=[])
        assert st.wait_warm(20)
        state = _entry_for(db).current
        tokens_global = sum(len(state.tokens[mid]) for mid in state.row_order)
        stats = _stats_for(db)
        assert stats["warm_tokens_global"] == tokens_global
        # contract C4: the model is priced for the backend that builds
        assert stats["warm_est_global_ms"] == pytest.approx(
            store_mod.est_build_ms(tokens_global, rust=LedgerStore._warm_cost_rust())
        )
        assert stats["warm_est_scopes_ms"] == 0.0
        assert stats["warm_over_budget"] is False
        assert stats["warm_scope_order"] == []

        res = st.tiered_search("部署 脚本 日志", session_id="s1", project="p", profile="dev",
                               deadline_ms=0, entry_budget_ms=0)
        assert res.deadline_hit is False
        assert res.evidence
    finally:
        st.close()


def test_over_budget_self_heals_and_first_search_is_bounded(tmp_path, monkeypatch, caplog):
    # tiny warm wait -> budget = min(0.1ms, 6600ms) = 0.1ms, so any non-empty
    # corpus is over capacity under BOTH cost tiers (python 1.2 / rust 0.25
    # per 1k tokens; contract C4 pricing)
    monkeypatch.setenv(store_mod.ENV_WARM_WAIT_MS, "0.1")
    db = tmp_path / "ob.db"
    st = LedgerStore(db, force_branch="bigram")
    try:
        _seed(st, n=40, words=4)
        # keep the background global build busy so the first search really
        # hits the (1ms) budget instead of racing a finished warm-up
        orig_build = LedgerStore._build_scope_index

        def slow_build(self, members, tokens_map):
            if self is st:
                time.sleep(0.15)
            return orig_build(self, members, tokens_map)

        monkeypatch.setattr(LedgerStore, "_build_scope_index", slow_build)
        with caplog.at_level("WARNING"):
            st.start_prewarm(scopes=[])
            t0 = time.perf_counter()
            first = st.search("部署 脚本 日志", limit=5, entry_budget_ms=7000)
            dur_ms = (time.perf_counter() - t0) * 1000.0
        entry = _entry_for(db)
        budget_ms = min(0.1, store_mod.ENTRY_BUDGET_MS - store_mod.ENTRY_GLOBAL_RESERVE_MS)
        # behavior upper bound: first search returns within budget + 20ms
        # (+20ms CI slack: the worker thread may not even have started yet)
        assert dur_ms <= budget_ms + 20.0 + 20.0, dur_ms
        assert first.deadline_hit is True

        # background build keeps going and publishes -> self-heal; the
        # capacity accounting lands before any index is built
        assert st.wait_warm(20)
        assert entry.warm_over_budget is True
        warnings = [rec for rec in caplog.records if "over budget" in rec.getMessage()]
        assert len(warnings) == 1
        stats = _stats_for(db)
        assert stats["warm_over_budget"] is True
        assert stats["warm_tokens_global"] > 0
        second = st.search("部署 脚本 日志", limit=5, entry_budget_ms=7000)
        assert second.deadline_hit is False
        assert second.evidence
    finally:
        st.close()


def test_scope_order_is_deterministic_and_est_ascending(tmp_path):
    def build(db_path):
        st = LedgerStore(db_path, force_branch="bigram")
        # scope token totals: session 4 x 100 = 400 -> est 1.2
        #                       project 8 x 200 = 1600 -> est 2.4
        #                       profile 12 x 300 = 3600 -> est 4.8
        rows = [(["session:s1"], 100, 4), (["project:p"], 200, 8), (["profile:dev"], 300, 12)]
        with st.batch():
            for tags, words, n in rows:
                for i in range(n):
                    st.add(
                        kind="fact", tags=tags,
                        text=" ".join(f"{tags[0].replace(':', '_')}_{i}_{j}" for j in range(words)),
                    )
        return st

    db_a = tmp_path / "wo_a.db"
    A = build(db_a)
    try:
        A.start_prewarm(scopes=[])
        assert A.wait_warm(20)
        state = _entry_for(db_a).current
        tokens = {mid: len(state.tokens[mid]) for mid in state.row_order}
        assert sum(tokens.values()) == 5600
        # request the same three scopes in the "big first" order
        A.start_prewarm(scopes=[(["profile:dev"], None), (["project:p"], None), (["session:s1"], None)])
        assert A.wait_warm(20)
        order_a = _stats_for(db_a)["warm_scope_order"]
        expected = ["session:s1|*", "project:p|*", "profile:dev|*"]
        assert order_a == expected
        stats = _stats_for(db_a)
        assert stats["warm_tokens_global"] == 5600
        rust = LedgerStore._warm_cost_rust()
        assert stats["warm_est_global_ms"] == pytest.approx(store_mod.est_build_ms(5600, rust=rust))
        assert stats["warm_est_scopes_ms"] == pytest.approx(
            store_mod.est_build_ms(400, rust=rust)
            + store_mod.est_build_ms(1600, rust=rust)
            + store_mod.est_build_ms(3600, rust=rust)
        )
        assert stats["warm_over_budget"] is False
    finally:
        A.close()

    # independent second store on a copy of the same rows, request order reversed
    db_b = tmp_path / "wo_b.db"
    shutil.copyfile(db_a, db_b)
    B = LedgerStore(db_b, force_branch="bigram")
    try:
        B.start_prewarm(scopes=[(["session:s1"], None), (["profile:dev"], None), (["project:p"], None)])
        assert B.wait_warm(20)
        assert _stats_for(db_b)["warm_scope_order"] == ["session:s1|*", "project:p|*", "profile:dev|*"]
    finally:
        B.close()
