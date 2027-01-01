"""batch7 / issue #1 M1b (contract B1 + B2, tests/test_b7_m1b.py).

B1  a requested scope with ZERO snapshot members is ready immediately:
    no 0-row ``build_index`` call, ``ready_scopes`` contains the key, tiered
    search reports ``searched=0`` for that tier with ``warm_ready=1`` /
    ``deadline_hit=0`` and global evidence; a later write that makes the scope
    non-empty is NOT stuck (next search builds it and recalls the row).
    Runs on both backends (Rust kernel and Python fallback).
B2  budget layering: SCOPE_WAIT_CAP_MS=2500 caps the EXTRA wait for scope
    indexes after the global index is ready (still truncated by the prepare
    ceiling); constants and the frozen invariants hold; a slow non-empty scope
    degrades partial-ready at ~2500ms, a slow global stays inside
    warm_wait + reserve, and the existing warm budget/ready suites stay green.
"""

from __future__ import annotations

import time

import pytest

from core import _backend
from core import store as store_mod
from core.store import LedgerStore

SCOPES3 = [
    (["session:s1"], None),
    (["project:p1"], None),
    (["profile:u1"], None),
]


def _seed_global_only(st: LedgerStore, n: int = 5) -> None:
    with st.batch():
        for i in range(n):
            st.add(kind="fact", tags=["project:other"], text=f"全局 命中 语料 条目 {i} globalkey")


class _SpyBuildIndex:
    def __init__(self):
        from core import retrieval

        self.state = {"empty": 0, "total": 0}
        self._orig = retrieval.build_index
        state = self.state
        orig = self._orig

        def spy(items, *a, **kw):
            lst = list(items) if not isinstance(items, list) else items
            state["total"] += 1
            if len(lst) == 0:
                state["empty"] += 1
            return orig(lst, *a, **kw)

        retrieval.build_index = spy

    def restore(self):
        from core import retrieval

        retrieval.build_index = self._orig


def _tier(res, name):
    for t in res.tiers:
        if t.tier == name:
            return t
    return None


def _backend_arm(arm: str, monkeypatch):
    """Force the Rust arm (artifact present) or the Python arm (no artifact)."""
    if arm == "rust":
        backend = _backend.reset_backend()
        # no silent skip: the Rust artifact ships with the repo (contract)
        assert backend.probe(), f"rust backend not available: {backend.reason!r}"
        return
    monkeypatch.setattr(_backend, "artifact_candidates", lambda: [])
    backend = _backend.reset_backend()
    assert not backend.probe()


@pytest.mark.parametrize("arm", ["rust", "python"])
def test_b1_empty_requested_scopes_ready_without_zero_row_build(tmp_path, monkeypatch, arm):
    _backend_arm(arm, monkeypatch)
    try:
        db = tmp_path / f"b1_{arm}.db"
        st = LedgerStore(db, force_branch="bigram")
        try:
            _seed_global_only(st, 5)
            spy = _SpyBuildIndex()
            try:
                t0 = time.perf_counter()
                out = st.prepare(warm_wait_ms=6600, scopes=SCOPES3, detail=True)
                # 1) three empty requested scopes: global ready, not timed out,
                #    every requested key marked ready
                assert out.global_ready is True
                assert out.timed_out is False
                assert out.ready_scopes == set(out.requested)
                assert len(out.requested) == 3
                # 2) no 0-row index was built
                assert spy.state["empty"] == 0
                assert spy.state["total"] >= 1
                # 3) same wait as a no-scopes prepare (within 50ms)
                db2 = tmp_path / f"b1_{arm}_noscope.db"
                st2 = LedgerStore(db2, force_branch="bigram")
                try:
                    _seed_global_only(st2, 5)
                    out2 = st2.prepare(warm_wait_ms=6600, detail=True)
                finally:
                    st2.close()
                assert abs(float(out.wait_ms) - float(out2.wait_ms)) <= 50.0
            finally:
                spy.restore()
            # 4) tiered_search: empty scopes searched=0, warm, global evidence
            res = st.tiered_search(
                "globalkey", session_id="s1", project="p1", profile="u1", warm_wait_ms=4000
            )
            assert res.warm_ready is True
            assert res.deadline_hit is False
            for name in ("session", "project", "profile"):
                tier = _tier(res, name)
                assert tier is not None and tier.searched == 0, name
            assert _tier(res, "global").searched > 0
            assert res.evidence
            # 5) empty -> non-empty is not stuck: write a project:p1 row, the
            #    next search builds the scope and recalls it
            with st.batch():
                added = st.add(kind="fact", tags=["project:p1"], text="行 项目 召回 rowprojone")
            added_id = getattr(added, "id", added)
            res2 = st.tiered_search(
                "rowprojone", session_id="s1", project="p1", profile="u1", warm_wait_ms=4000
            )
            proj = _tier(res2, "project")
            assert proj is not None and proj.searched >= 1
            assert any(ev.memory_id == added_id for ev in res2.evidence)
        finally:
            st.close()
    finally:
        _backend.reset_backend()


def test_b2_constants_and_frozen_invariants():
    assert store_mod.SCOPE_WAIT_CAP_MS == 2500.0
    assert store_mod.PREPARE_WAIT_CEIL_MS == 6600.0
    assert store_mod.HARD_CEIL_MS == 7400.0
    assert store_mod.DEFAULT_WARM_WAIT_MS == 7000.0
    assert store_mod.ENTRY_BUDGET_MS == 7000.0
    assert store_mod.ENTRY_GLOBAL_RESERVE_MS == 400.0
    assert LedgerStore._warm_budget_ms() == 6600.0
    assert store_mod.HARD_CEIL_MS + 20 < 7500 < 8000


def test_b2_slow_scope_degrades_at_the_scope_wait_cap(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "b2_scope.db", force_branch="bigram")
    orig_build_scope = LedgerStore._build_scope_index
    sleep_on = {"active": True}
    try:
        with st.batch():
            for i in range(12):
                st.add(
                    kind="fact",
                    tags=["session:s1", "project:p1", "profile:u1"],
                    text=f"部署 日志 条目 {i} scopeuniquekey",
                )

        def slow_scope(self, members, tokens_map):
            if members and sleep_on["active"]:
                time.sleep(5.0)
            return orig_build_scope(self, members, tokens_map)

        monkeypatch.setattr(LedgerStore, "_build_scope_index", slow_scope)
        t0 = time.perf_counter()
        out = st.prepare(warm_wait_ms=6600, scopes=SCOPES3, detail=True)
        elapsed = (time.perf_counter() - t0) * 1000.0
        assert out.global_ready is True
        assert out.timed_out is True
        assert 2450.0 <= elapsed <= 2950.0, elapsed
        assert out.ready_scopes < set(out.requested)
        # the next tiered search is bounded by the same cap and keeps the
        # global evidence (partial-ready degrade, deadline_hit=1, warm_ready=0)
        t1 = time.perf_counter()
        res = st.tiered_search("scopeuniquekey", session_id="s1", project="p1", profile="u1")
        total = (time.perf_counter() - t1) * 1000.0
        assert total < 4000.0, total
        assert res.deadline_hit is True
        assert res.warm_ready is False
        assert res.evidence
    finally:
        sleep_on["active"] = False
        monkeypatch.setattr(LedgerStore, "_build_scope_index", orig_build_scope)
        st.close()


def test_b2_slow_global_stays_inside_warm_wait_plus_reserve(tmp_path, monkeypatch):
    from core import retrieval

    st = LedgerStore(tmp_path / "b2_global.db", force_branch="bigram")
    try:
        with st.batch():
            for i in range(12):
                st.add(kind="fact", tags=["project:p1"], text=f"全局 慢 语料 {i} slowglobalkey")
        orig_bi = retrieval.build_index

        def slow_build(items, *a, **kw):
            time.sleep(2.0)
            return orig_bi(items, *a, **kw)

        monkeypatch.setattr(retrieval, "build_index", slow_build)
        t0 = time.perf_counter()
        res = st.tiered_search(
            "slowglobalkey", session_id="s1", project="p1", profile="u1",
            warm_wait_ms=300, entry_budget_ms=700,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        assert elapsed < (300 + 400 + 25), elapsed
        assert res.deadline_hit is True
        assert res.warm_ready is False
        assert res.evidence == []
        assert _tier(res, "global").searched == 0
    finally:
        st.close()
