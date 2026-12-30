"""Probe B — M1b cold-start prewarm budget (contract §3: B1 empty scope ready,
B2 budget layering, B4 exit gate is post-restart and lives in p7).

B1 (empty scope ready immediately):
  B1-0  contract symbols present (`SCOPE_WAIT_CAP_MS`)
  B1-a  three empty requested scopes (only global-matchable rows): prepare(
        warm_wait_ms=6600, scopes=3, detail=True) -> global_ready, not timed_out,
        ready_scopes == the 3 keys, and NO zero-row build_index call is made;
        wait_ms within 50ms of the no-scopes prepare
  B1-b  same payload tiered_search: session/project/profile searched==0,
        warm_ready=1, deadline_hit=0, global tier has evidence
  B1-c  writing one row with project: tag -> next search project tier searched>=1
        and recalls that row (empty -> non-empty is not stuck)
  B1-d  B1-a..c on both backends (rust and python) when core._backend exists
B2 (budget layering):
  B2-1  constants: PREPARE_WAIT_CEIL_MS == _warm_budget_ms() == 6600,
        SCOPE_WAIT_CAP_MS == 2500, HARD_CEIL_MS == 7400,
        7400 + 20 < 7500 < 8000; defaults 7000/7000/400 unchanged
  B2-2  slow non-empty scope (5s) + fast global: prepare(detail=True) elapsed in
        [2500, 2900]ms, global_ready=True, timed_out=True, ready_scopes subset;
        then tiered_search < 4000ms, global evidence, deadline_hit=1, warm_ready=0
  B2-3  slow global: tiered_search(warm_wait_ms=300, entry_budget_ms=700) <
        300 + 400 + 25 ms, zero evidence, deadline_hit=1, warm_ready=0
  B2-4  existing tests/test_warm_budget.py + tests/test_warm_ready.py green
        (subprocess pytest)

Run:  python3 tests/acceptance/b7_issue1/p1_m1b.py [--json OUT]
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import (  # noqa: E402
    ROOT,
    Recorder,
    artifact_present,
    emit_json,
    force_python_backend,
    force_rust_backend,
)

sys.path.insert(0, str(ROOT))

SCOPES3 = [
    (["session:s1"], None),
    (["project:p1"], None),
    (["profile:u1"], None),
]


def _seed_global_only(st, n: int = 5) -> None:
    """Rows that match ONLY the global layer (none of the 3 requested scopes)."""
    with st.batch():
        for i in range(n):
            st.add(kind="fact", tags=["project:other"], text=f"全局 命中 语料 条目 {i} globalkey")


def _count_empty_build_index():
    """Spy on retrieval.build_index for zero-row calls."""
    from core import retrieval

    state = {"empty_calls": 0, "total_calls": 0}
    orig = retrieval.build_index

    def spy(items, *a, **kw):
        lst = list(items) if not isinstance(items, list) else items
        state["total_calls"] += 1
        if len(lst) == 0:
            state["empty_calls"] += 1
        return orig(lst, *a, **kw)

    retrieval.build_index = spy
    return state, (lambda: setattr(retrieval, "build_index", orig))


def _tier(res, name: str):
    for t in res.tiers:
        if t.tier == name:
            return t
    return None


def _b1_arm(rec, tag: str, tmp: Path, arm: str) -> None:
    from core.store import LedgerStore

    db = tmp / f"b1_{arm}.db"
    st = LedgerStore(db, force_branch="bigram")
    try:
        _seed_global_only(st, 5)
        spy_state, restore = _count_empty_build_index()
        try:
            t0 = time.perf_counter()
            out = st.prepare(warm_wait_ms=6600, scopes=SCOPES3, detail=True)
            elapsed = (time.perf_counter() - t0) * 1000.0
        finally:
            restore()
        requested = set(out.requested)
        rec.check(
            f"{tag}-B1-a1",
            bool(out.global_ready) and not out.timed_out and out.ready_scopes == requested,
            f"[{arm}] global_ready={out.global_ready} timed_out={out.timed_out} "
            f"ready_scopes={sorted(str(k) for k in out.ready_scopes)} wait_ms={out.wait_ms}",
        )
        rec.check(
            f"{tag}-B1-a2",
            spy_state["empty_calls"] == 0,
            f"[{arm}] zero-row build_index calls during prepare={spy_state['empty_calls']} "
            f"(total build_index calls={spy_state['total_calls']}; must not build a 0-row index)",
        )
        # compare with a no-scopes prepare on an identical fresh db
        db2 = tmp / f"b1_{arm}_noscope.db"
        st2 = LedgerStore(db2, force_branch="bigram")
        try:
            _seed_global_only(st2, 5)
            out2 = st2.prepare(warm_wait_ms=6600, detail=True)
        finally:
            st2.close()
        delta = abs(float(out.wait_ms) - float(out2.wait_ms))
        rec.check(
            f"{tag}-B1-a3",
            delta <= 50.0,
            f"[{arm}] wait_ms scopes3={out.wait_ms} no-scopes={out2.wait_ms} delta={delta:.2f}ms (<=50ms)",
        )
        # B1-b tiered_search: empty scopes searched==0, global evidence
        res = st.tiered_search(
            "globalkey", session_id="s1", project="p1", profile="u1", warm_wait_ms=4000
        )
        searched = {t.tier: t.searched for t in res.tiers}
        rec.check(
            f"{tag}-B1-b",
            res.warm_ready is True
            and res.deadline_hit is False
            and all(searched.get(n, 0) == 0 for n in ("session", "project", "profile"))
            and bool(res.evidence)
            and (searched.get("global", 0) > 0),
            f"[{arm}] warm_ready={res.warm_ready} deadline_hit={res.deadline_hit} "
            f"searched={searched} evidence={len(res.evidence)}",
        )
        # B1-c write a project:p1 row -> project tier sees it
        new_mem = st.add(kind="fact", tags=["project:p1"], text="新写入 项目 作用域 探针 rowprojone")
        res2 = st.tiered_search(
            "rowprojone", session_id="s1", project="p1", profile="u1", warm_wait_ms=4000
        )
        searched2 = {t.tier: t.searched for t in res2.tiers}
        ids2 = {ev.memory_id for ev in res2.evidence}
        rec.check(
            f"{tag}-B1-c",
            searched2.get("project", 0) >= 1 and new_mem.id in ids2,
            f"[{arm}] after write: project searched={searched2.get('project')} "
            f"recalled={new_mem.id in ids2} evidence={len(res2.evidence)}",
        )
    finally:
        st.close()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p1_m1b")
    import tempfile

    from core import store as store_mod
    from core.store import LedgerStore

    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p1_"))
    delivered = hasattr(store_mod, "SCOPE_WAIT_CAP_MS")
    if not delivered:
        rec.red(
            "B1-0",
            "core.store has no SCOPE_WAIT_CAP_MS (M1b budget layering not delivered)",
        )
        rec.red("B1-a", "empty-scope-ready checks pending M1b")
        rec.red("B2-1", "budget-layering constants pending M1b")
    else:
        # ---- B1 on available backends ------------------------------------
        arms = []
        bm = None
        try:
            import core._backend as _bm  # noqa: F401

            bm = _bm
        except Exception:
            bm = None
        if bm is None:
            rec.red("B1-d0", "core._backend missing (Rust backend not merged): rust/python dual-arm B1 pending")
        if bm is not None:
            rust_backend = force_rust_backend() if artifact_present() else None
            if rust_backend is None:
                rec.red("B1-d1", "Rust artifact/backend probe unavailable: rust arm B1 pending")
            else:
                _b1_arm(rec, "B1", tmp, "rust")
            restore, _ = force_python_backend()
            try:
                _b1_arm(rec, "B1py", tmp, "python")
            finally:
                restore()
        else:
            _b1_arm(rec, "B1py", tmp, "python")

        # ---- B2-1 constants ----------------------------------------------
        budget = LedgerStore._warm_budget_ms()
        cap = getattr(store_mod, "SCOPE_WAIT_CAP_MS", None)
        hard = getattr(store_mod, "HARD_CEIL_MS", None)
        prep_ceil = getattr(store_mod, "PREPARE_WAIT_CEIL_MS", None)
        rec.check(
            "B2-1a",
            float(budget) == 6600.0 and cap == 2500.0 and hard == 7400.0 and prep_ceil == 6600.0,
            f"_warm_budget_ms={budget} SCOPE_WAIT_CAP_MS={cap} HARD_CEIL_MS={hard} "
            f"PREPARE_WAIT_CEIL_MS={prep_ceil}",
        )
        rec.check(
            "B2-1b",
            getattr(store_mod, "DEFAULT_WARM_WAIT_MS", None) == 7000.0
            and getattr(store_mod, "ENTRY_BUDGET_MS", None) == 7000.0
            and getattr(store_mod, "ENTRY_GLOBAL_RESERVE_MS", None) == 400.0,
            f"defaults warm={store_mod.DEFAULT_WARM_WAIT_MS} entry={store_mod.ENTRY_BUDGET_MS} "
            f"reserve={store_mod.ENTRY_GLOBAL_RESERVE_MS} unchanged",
        )
        rec.check(
            "B2-1c",
            hard is not None and (hard + 20 < 7500 < 8000),
            f"invariant {hard} + 20 < 7500 < 8000",
        )

        # ---- B2-2 slow scope + fast global --------------------------------
        db = tmp / "b2_scope.db"
        st = LedgerStore(db, force_branch="bigram")
        orig_build_scope = LedgerStore._build_scope_index
        try:
            with st.batch():
                for i in range(12):
                    st.add(
                        kind="fact",
                        tags=["session:s1", "project:p1", "profile:u1"],
                        text=f"部署 日志 条目 {i} scopeuniquekey",
                    )
            sleep_on = {"active": True}

            def slow_scope(self, members, tokens_map):
                if members and sleep_on["active"]:
                    time.sleep(5.0)
                return orig_build_scope(self, members, tokens_map)

            LedgerStore._build_scope_index = slow_scope
            t0 = time.perf_counter()
            out = st.prepare(warm_wait_ms=6600, scopes=SCOPES3, detail=True)
            elapsed = (time.perf_counter() - t0) * 1000.0
            rec.check(
                "B2-2a",
                bool(out.global_ready) and bool(out.timed_out) and 2450.0 <= elapsed <= 2950.0,
                f"prepare wait={elapsed:.1f}ms global_ready={out.global_ready} "
                f"timed_out={out.timed_out} ready_scopes={len(out.ready_scopes)}/{len(out.requested)} "
                f"(expected ~2500ms then partial-ready degrade)",
            )
            t1 = time.perf_counter()
            res = st.tiered_search("scopeuniquekey", session_id="s1", project="p1", profile="u1")
            total = (time.perf_counter() - t1) * 1000.0
            rec.check(
                "B2-2b",
                total < 4000.0 and res.deadline_hit is True and res.warm_ready is False
                and bool(res.evidence),
                f"tiered_search total={total:.1f}ms deadline_hit={res.deadline_hit} "
                f"warm_ready={res.warm_ready} evidence={len(res.evidence)} (global evidence kept)",
            )
        finally:
            sleep_on["active"] = False
            LedgerStore._build_scope_index = orig_build_scope
            st.close()

        # ---- B2-3 slow global: bounded zero-evidence degrade ---------------
        db = tmp / "b2_global.db"
        st = LedgerStore(db, force_branch="bigram")
        try:
            with st.batch():
                for i in range(12):
                    st.add(kind="fact", tags=["project:p1"], text=f"全局 慢 语料 {i} slowglobalkey")
            from core import retrieval

            orig_bi = retrieval.build_index

            def slow_build(items, *a, **kw):
                time.sleep(2.0)
                return orig_bi(items, *a, **kw)

            retrieval.build_index = slow_build
            try:
                t0 = time.perf_counter()
                res = st.tiered_search(
                    "slowglobalkey", session_id="s1", project="p1", profile="u1",
                    warm_wait_ms=300, entry_budget_ms=700,
                )
                elapsed = (time.perf_counter() - t0) * 1000.0
            finally:
                retrieval.build_index = orig_bi
            rec.check(
                "B2-3",
                elapsed < (300 + 400 + 25) and res.deadline_hit is True
                and res.warm_ready is False and not res.evidence,
                f"slow global: elapsed={elapsed:.1f}ms < 725ms, deadline_hit={res.deadline_hit} "
                f"warm_ready={res.warm_ready} evidence={len(res.evidence)} (zero-evidence degrade)",
            )
        finally:
            st.close()

    # ---- B2-4 existing warm tests green -----------------------------------
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_warm_budget.py", "tests/test_warm_ready.py", "-q"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=300,
    )
    tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-1:] or [""]
    rec.check("B2-4", proc.returncode == 0, f"pytest warm_budget/warm_ready rc={proc.returncode}: {tail[0]}")

    payload = {"probe": "p1_m1b", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
