"""batch3 gate G3: single-flight prewarm + refcount lifecycle (designer §4/§6/§8.3-8.4).

Asserts:
  * two stores on the same db+branch share ONE build: build_count == 1,
    build_count == 1, warm_workers_active <= 1 (spawned is diagnostic), epoch >= 1
  * second store's search reuses the published state (build_count/epoch unchanged)
  * A.close() leaves B working with no rebuild; close() is idempotent
  * both closed -> Entry removed (registry no longer lists the key); a later
    store builds again from epoch 1
  * closing a store while its prewarm is still warming cancels it: the cancelled
    build must NOT publish a state (entry gone; next store builds fresh)

Usage: python g3_refcount_single_flight.py      (venv python)
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def run() -> int:
    from core.store import LedgerStore

    C.queries()
    chk = C.Checks("g3_refcount_single_flight")
    reg, why = C.get_registry()
    chk.check("g3.registry_present", reg is not None, why or "")
    if reg is None:
        return chk.summary()

    work = C.SCRATCH / "_work_g3"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    db = C.asof_copy(work / "ledger.db")

    # --- attach 2 stores, single flight build
    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        A.start_prewarm(scopes=[])
        assert A.wait_warm(timeout=30)
        st = C.stats_for(reg, db, "bigram") if reg else {}
        print("stats after A warm:", json.dumps(st, default=str)[:300])
        chk.check("g3.build_count_1_after_A", int(st.get("build_count", -1)) == 1, f"{st.get('build_count')}")
        chk.check("g3.warm_workers_active_0_after_warm",
                  int(st.get("warm_workers_active", -1)) == 0, f"{st.get('warm_workers_active')}")
        chk.check("g3.warm_workers_spawned_ge_1",
                  int(st.get("warm_workers_spawned", 0)) >= 1, f"{st.get('warm_workers_spawned')}")
        ep1 = int(st.get("epoch", 0))
        chk.check("g3.epoch_ge_1", ep1 >= 1, f"epoch={ep1}")

        rB = B.tiered_search("我重启了", session_id="x", project="general", profile="default",
                             min_coverage=0.0)
        st2 = C.stats_for(reg, db, "bigram") if reg else {}
        print("stats after B search:", json.dumps(st2, default=str)[:300])
        chk.check("g3.B_search_reuses_state_no_rebuild",
                  int(st2.get("build_count", -1)) == 1 and int(st2.get("epoch", 0)) == ep1,
                  f"build_count={st2.get('build_count')} epoch={st2.get('epoch')}")
        chk.check("g3.B_search_nonempty", len(rB.evidence) > 0, f"n={len(rB.evidence)}")

        # --- A close: B keeps working, no rebuild; close is idempotent
        A.close()
        A.close()
        rB2 = B.tiered_search("我重启了", session_id="x", project="general", profile="default",
                              min_coverage=0.0)
        st3 = C.stats_for(reg, db, "bigram") if reg else {}
        chk.check("g3.B_works_after_A_close_and_no_rebuild",
                  len(rB2.evidence) > 0 and int(st3.get("build_count", -1)) == 1,
                  f"n={len(rB2.evidence)} build_count={st3.get('build_count')}")
    finally:
        try:
            B.close()
        except Exception:  # noqa: BLE001
            pass
    time.sleep(0.05)
    st4 = C.stats_for(reg, db, "bigram") if reg else {}
    ents = C.registry_entries(reg) if reg else {}
    key_gone = not any(str(Path(db).resolve()).replace("\\", "/").lower() in str(k).replace("\\", "/").lower()
                       for k in (ents if isinstance(ents, dict) else {}))
    chk.check("g3.entry_removed_after_both_closed", key_gone and not st4.get("refs", 0),
              f"stats={json.dumps(st4, default=str)[:200]}")

    # --- fresh store after full release builds again (epoch restarts at 1)
    D = LedgerStore(db, force_branch="bigram")
    try:
        D.start_prewarm(scopes=[])
        assert D.wait_warm(timeout=30)
        st5 = C.stats_for(reg, db, "bigram") if reg else {}
        print("stats after rebuild:", json.dumps(st5, default=str)[:300])
        chk.check("g3.rebuild_after_release_build_count_1_epoch_1",
                  int(st5.get("build_count", -1)) == 1 and int(st5.get("epoch", 0)) == 1,
                  f"build_count={st5.get('build_count')} epoch={st5.get('epoch')}")
    finally:
        D.close()

    # --- cancel-while-warming must not publish
    db2 = C.asof_copy(work / "cancel.db")
    E = LedgerStore(db2, force_branch="bigram")
    try:
        E.start_prewarm(scopes=[])
        time.sleep(0.01)  # let the worker enter the build, far from done
        E.close()
    except Exception as exc:  # noqa: BLE001
        chk.check("g3.close_while_warming_no_raise", False, f"{type(exc).__name__}: {exc}")
    time.sleep(0.2)
    ents2 = C.registry_entries(reg) if reg else {}
    leaked = any(str(Path(db2).resolve()).replace("\\", "/").lower() in str(k).replace("\\", "/").lower()
                 for k in (ents2 if isinstance(ents2, dict) else {}))
    chk.check("g3.cancelled_build_not_published_entry_gone", not leaked)
    F = LedgerStore(db2, force_branch="bigram")
    try:
        F.start_prewarm(scopes=[])
        ok = F.wait_warm(timeout=30)
        stf = C.stats_for(reg, db2, "bigram") if reg else {}
        chk.check("g3.store_after_cancel_builds_fresh",
                  ok and int(stf.get("build_count", -1)) == 1 and int(stf.get("epoch", 0)) == 1,
                  f"ok={ok} stats={json.dumps(stf, default=str)[:200]}")
    finally:
        F.close()

    # --- 4 concurrent attaches share one build (designer §8.3)
    db3 = C.asof_copy(work / "four.db")
    stores = [LedgerStore(db3, force_branch="bigram") for _ in range(4)]
    try:
        for s in stores:
            s.start_prewarm(scopes=[])
        for s in stores:
            assert s.wait_warm(timeout=30)
        stx = C.stats_for(reg, db3, "bigram") if reg else {}
        chk.check("g3.four_attaches_single_build",
                  int(stx.get("build_count", -1)) == 1
                  and int(stx.get("warm_workers_active", 0)) <= 1
                  and int(stx.get("warm_workers_spawned", 0)) >= 1,
                  json.dumps(stx, default=str)[:200])
    finally:
        for s in stores:
            s.close()
    return chk.summary()


if __name__ == "__main__":
    raise SystemExit(run())
