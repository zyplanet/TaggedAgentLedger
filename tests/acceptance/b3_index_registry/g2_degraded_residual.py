"""batch3 gate G2: degraded-exit residual landing + stale-state fallback
(designer ruling ②③ + batch3c assertion wording).

GATE scenarios (all must pass):
  A1 clean + build_lock held: state is clean, another thread holds the Entry's
     build_lock; prepare eats the entry budget -> degraded scoring must NOT wait
     for build_lock: lock_wait_ms ~ 0, duration_ms <= 7500, kept >= 1, dh=1
     (dh comes from the exhausted prepare budget), evidence complete.
  A2 stale + build_lock held: store A bound its state; store B (same key)
     publishes a newer epoch (add); build_lock is held; A's next search must
     refresh via build_lock, time out, fall back to the STALE frozen snapshot:
     lock_wait_ms ~= wait, dh=1, warm_ready=0, evidence non-empty and NOT
     containing the new row; after the lock is released A adopts the new state
     and sees the row.
  B  same-key load: 4 stores on the same db; one store eats its prepare budget
     and scores degraded, 3 others run tiered_search loops.
INFORMATIONAL (never gates): X_cross_db_contention — 3 different-db cold
builds (GIL storm, not a single-DB shared-index scenario, TARGET-OPEN evidence).

Gate assertions: duration_ms <= 7500, kept >= 1, dh=1, and
searched + deadline_cut == min(candidate_cap, index_rows) when a cap applies
(no query rewriting / term subset allowed on the degraded exit).

Usage: python g2_degraded_residual.py      (venv python = gateway interpreter)
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

PREPARE_EAT_S = 6.6  # default entry 7000ms, reserve 400 -> prepare cap 6600
MARK_NEW = "量子香蕉 ZXQ4411 新增行"


def _warm_store(db: Path):
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch="bigram")
    st.start_prewarm(scopes=[])
    assert st.wait_warm(timeout=30), "warm failed"
    return st


def _eat_prepare(st, seconds: float = PREPARE_EAT_S):
    from core.store import PrepareOutcome

    orig = st._prepare_wait

    def slow(warm_wait_ms=None, scopes=(), *, entry_deadline=None):
        if getattr(st._tls, "search_depth", 0) > 0:
            return orig(warm_wait_ms, scopes, entry_deadline=entry_deadline)
        time.sleep(seconds)
        return PrepareOutcome(True, frozenset(), tuple(st._normalize_scope_keys(scopes)),
                              True, seconds * 1000.0)

    st._prepare_wait = slow  # type: ignore
    return orig


def _degraded_measure(chk: C.Checks, st, q: str, tag: str, gate: bool, rep: int = 0,
                      extra: dict | None = None, index_rows: int | None = None,
                      entry_budget_ms: float | None = None) -> None:
    kwargs = dict(session_id="s-b3", project="general", profile="default",
                  min_coverage=0.05, deadline_ms=4000, warm_wait_ms=7000)
    if entry_budget_ms is not None:
        kwargs["entry_budget_ms"] = entry_budget_ms
    res = st.tiered_search(q, **kwargs)
    g = {t.tier: t for t in res.tiers}["global"]
    row = {"scenario": tag, "rep": rep, "gate": gate, "duration_ms": res.duration_ms,
           "prepare_ms": res.phase["prepare_ms"], "lock_wait_ms": res.phase["lock_wait_ms"],
           "score_s_ms": round(max(0.0, res.duration_ms - res.phase["prepare_ms"]), 1),
           "deadline_hit": bool(res.deadline_hit), "warm_ready": bool(res.warm_ready),
           "count": len(res.evidence), "kept": g.kept, "searched": g.searched,
           "candidate_cap": getattr(g, "candidate_cap", 0),
           "deadline_cut": getattr(g, "deadline_cut", 0)}
    if extra:
        row.update(extra)
    chk.rows.append(row)
    print("sample", ("GATE" if gate else "INFO"), tag, row)
    if gate:
        chk.check(f"g2.{tag}.rep{rep}.duration<=7500", res.duration_ms <= 7500,
                  f"dur={res.duration_ms} S={row['score_s_ms']}")
        chk.check(f"g2.{tag}.rep{rep}.kept>=1", g.kept >= 1 and len(res.evidence) >= 1,
                  f"kept={g.kept} n={len(res.evidence)}")
        chk.check(f"g2.{tag}.rep{rep}.dh=1", res.deadline_hit is True)
        cap = getattr(g, "candidate_cap", 0)
        cut = getattr(g, "deadline_cut", 0)
        pool = min(cap, index_rows) if (cap > 0 and index_rows) else None
        if pool is not None:
            chk.check(f"g2.{tag}.rep{rep}.candidate_pool_is_full_topk",
                      g.searched + cut == pool,
                      f"searched={g.searched} cut={cut} cap={cap} pool={pool}")
    return res


def _cold_loop(db: Path, stop: threading.Event, errs: list) -> None:
    from core.store import LedgerStore

    while not stop.is_set():
        st = LedgerStore(db, force_branch="bigram")
        try:
            st.start_prewarm(scopes=[(["session:x"], None), (["project:p"], None)])
            st.wait_warm(timeout=30)
            st.tiered_search("部署 脚本 日志 超时", session_id="x", project="p", profile="dev",
                             min_coverage=0.05, deadline_ms=4000, warm_wait_ms=7000)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{type(exc).__name__}: {exc}")
        finally:
            st.close()


def _search_loop(db: Path, stop: threading.Event, errs: list, lat: list) -> None:
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch="bigram")
    try:
        while not stop.is_set():
            t0 = time.perf_counter()
            try:
                st.tiered_search("部署 脚本 日志 超时", session_id="x", project="general",
                                 profile="default", min_coverage=0.05, deadline_ms=4000,
                                 warm_wait_ms=7000)
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{type(exc).__name__}: {exc}")
            lat.append((time.perf_counter() - t0) * 1000)
            time.sleep(0.01)
    finally:
        st.close()


def run() -> int:
    from core.store import LedgerStore

    qs = C.queries()
    long_q = [q for k, q in qs.items() if len(q) >= 100]
    chk = C.Checks("g2_degraded_residual")

    work = C.SCRATCH / "_work_g2"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    db = C.asof_copy(work / "ledger.db")
    index_rows = C.row_count(db)
    chk.check("g2.dataset_rows_ok", index_rows == C.FROZEN_ROWS if C.source_db()[1] else index_rows >= 3000,
              f"rows={index_rows}")

    reg, why = C.get_registry()
    chk.check("g2.registry_present", reg is not None, why or "")

    def _reset_key(path: Path) -> None:
        st = _warm_store(path)
        st.close()
        time.sleep(0.05)

    # ---------- A1: clean state, build_lock held (must NOT wait) ----------
    st = _warm_store(db)
    orig = _eat_prepare(st)
    ent = C.entry_of(reg, db, "bigram") if reg is not None else None
    lock = getattr(ent, "build_lock", None) if ent is not None else None
    lock_held = {"v": None}
    th = None
    if lock is not None:
        def holder():
            if lock.acquire(timeout=1.0):
                lock_held["v"] = True
                time.sleep(7.4)
                lock.release()

        th = threading.Thread(target=holder, daemon=True)
        th.start()
        time.sleep(0.05)
    else:
        print("INFO entry.build_lock not exposed; A1 runs without holding the build lock")
    try:
        for rep in range(2):
            res = _degraded_measure(chk, st, long_q[rep % len(long_q)], "A1_clean_lock_held",
                                    gate=True, rep=rep, index_rows=index_rows,
                                    extra={"lock_held": lock_held["v"]})
            chk.check(f"g2.A1_clean_lock_held.rep{rep}.lock_wait_ms~0",
                      res.phase["lock_wait_ms"] < 50.0,
                      f"lock_wait_ms={res.phase['lock_wait_ms']} lock_held={lock_held['v']}")
    finally:
        if th is not None:
            th.join(20)
        st._prepare_wait = orig  # type: ignore
        st.close()
    if lock is not None:
        chk.check("g2.A1.build_lock_was_held", bool(lock_held["v"]), f"lock_held={lock_held['v']}")
    _reset_key(db)

    # ---------- A2: stale required, build_lock held -> stale fallback ----------
    stA = LedgerStore(db, force_branch="bigram")
    stB = LedgerStore(db, force_branch="bigram")
    try:
        stA.start_prewarm(scopes=[])
        assert stA.wait_warm(timeout=30)
        first = stA.tiered_search(long_q[0], session_id="s-b3", project="general",
                                  profile="default", min_coverage=0.05)
        chk.check("g2.A2.baseline_clean", first.deadline_hit is False, f"dh={first.deadline_hit}")
        newm = stB.add(kind="fact", tags=["project:general"], text=MARK_NEW)
        ent = C.entry_of(reg, db, "bigram") if reg is not None else None
        lock = getattr(ent, "build_lock", None) if ent is not None else None
        chk.check("g2.A2.build_lock_exposed", lock is not None)
        release = threading.Event()
        held = threading.Event()
        th2 = None
        if lock is not None:
            def holder2():
                lock.acquire()
                try:
                    held.set()
                    release.wait(3.0)
                finally:
                    lock.release()

            th2 = threading.Thread(target=holder2, daemon=True)
            th2.start()
            held.wait(2.0)
        t0 = time.perf_counter()
        try:
            res = stA.tiered_search(long_q[0], session_id="s-b3", project="general",
                                    profile="default", min_coverage=0.05,
                                    deadline_ms=4000, entry_budget_ms=1000)
        finally:
            el = (time.perf_counter() - t0) * 1000.0
            release.set()
            if th2 is not None:
                th2.join(5.0)
        g = {t.tier: t for t in res.tiers}["global"]
        matched = [i for t in res.tiers for i in getattr(t, "matched_ids", [])]
        row = {"scenario": "A2_stale_lock_timeout", "rep": 0, "gate": True,
               "duration_ms": res.duration_ms, "wall_ms": round(el, 1),
               "lock_wait_ms": res.phase["lock_wait_ms"],
               "deadline_hit": bool(res.deadline_hit), "warm_ready": bool(res.warm_ready),
               "count": len(res.evidence), "kept": g.kept,
               "new_row_in_evidence": newm.id in [e.memory_id for e in res.evidence],
               "new_row_in_tiers": newm.id in matched}
        chk.rows.append(row)
        print("sample GATE A2_stale_lock_timeout", row)
        chk.check("g2.A2.lock_wait_ms_recorded", res.phase["lock_wait_ms"] >= 400.0,
                  f"lock_wait_ms={res.phase['lock_wait_ms']}")
        chk.check("g2.A2.dh=1", res.deadline_hit is True)
        chk.check("g2.A2.wr=0", res.warm_ready is False)
        chk.check("g2.A2.stale_evidence_nonempty", len(res.evidence) >= 1, f"n={len(res.evidence)}")
        chk.check("g2.A2.stale_does_not_see_new_row",
                  newm.id not in [e.memory_id for e in res.evidence] and newm.id not in matched)
        chk.check("g2.A2.duration<=7500", res.duration_ms <= 7500, f"dur={res.duration_ms}")
        # after the lock is released A must adopt the new state and see the row
        time.sleep(0.05)
        seen = stA.search("量子香蕉 ZXQ4411", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
        got = [e.memory_id for e in seen.evidence]
        chk.check("g2.A2.adopts_after_release", newm.id in got, f"ids={got[:3]}")
        chk.check("g2.A2.post_release_clean_dh=0",
                  stA.tiered_search(long_q[0], session_id="s-b3", project="general",
                                    profile="default", min_coverage=0.05).deadline_hit is False)
    finally:
        stA.close()
        stB.close()
    _reset_key(db)

    # ---------- B: same-key load (gate) ----------
    stB = _warm_store(db)
    origB = _eat_prepare(stB)
    stop = threading.Event()
    errs: list[str] = []
    lat: list[float] = []
    bg = [threading.Thread(target=_search_loop, args=(db, stop, errs, lat), daemon=True)
          for _ in range(3)]
    for t in bg:
        t.start()
    time.sleep(0.2)
    try:
        for rep in range(2):
            _degraded_measure(chk, stB, long_q[rep % len(long_q)], "B_same_key_load", gate=True,
                              rep=rep, index_rows=index_rows)
    finally:
        stop.set()
        for t in bg:
            t.join(10)
        stB._prepare_wait = origB  # type: ignore
        stB.close()
    chk.check("g2.B.same_key_workers_no_errors", not errs, f"{errs[:2]}")
    print(f"INFO same-key background tiered_search: n={len(lat)} "
          f"p95={C.pct(lat, 0.95) if lat else 0:.1f}ms")

    # ---------- X: cross-DB cold-build storm (INFORMATIONAL only) ----------
    stX = _warm_store(db)
    origX = _eat_prepare(stX)
    stopX = threading.Event()
    errsX: list[str] = []
    bgX = []
    for k in range(3):
        cdb = C.asof_copy(work / f"crossdb_{k}" / "ledger.db")
        t = threading.Thread(target=_cold_loop, args=(cdb, stopX, errsX), daemon=True)
        t.start()
        bgX.append(t)
    time.sleep(0.2)
    try:
        for rep in range(2):
            _degraded_measure(chk, stX, long_q[rep % len(long_q)], "X_cross_db_contention",
                              gate=False, rep=rep, index_rows=index_rows)
    finally:
        stopX.set()
        for t in bgX:
            t.join(20)
        stX._prepare_wait = origX  # type: ignore
        stX.close()
    return chk.summary()


if __name__ == "__main__":
    raise SystemExit(run())
