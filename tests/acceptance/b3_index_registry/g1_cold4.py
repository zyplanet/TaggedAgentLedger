"""batch3 gate G1: 4-instance concurrent cold start on the as-of 6976-row DB.

Mirrors the deployment #10 cold-start events 178-181 (13:36:39 / 13:37:16 /
13:37:28 / 13:37:39).  Four threads, one process (like 4 providers in the
gateway), each builds its own LedgerStore on the SAME db file and runs
tiered_search with the provider's real parameters.

Gate (designer §8.1 + §8.3):
  * empty recall (count == 0) MUST be 0
  * no duration_ms > 7500, and every duration_ms < 8000
  * registry: build_count == 1, warm_threads == 1 for the shared key
Per-sample raw columns printed: tag, warm_ready, deadline_hit, count, duration_ms.

Usage: python g1_cold4.py [run_idx]      (venv python = gateway interpreter)
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402


def run(run_idx: int) -> int:
    from core.store import LedgerStore  # noqa: E402

    C.queries()
    chk = C.Checks("g1_cold4_run%d" % run_idx)
    work = C.SCRATCH / f"_work_g1_run{run_idx}"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    db = C.asof_copy(work / "ledger.db")
    rows_src, frozen = C.source_db()
    n_rows = _count(db)
    print(f"dataset rows={n_rows} source={rows_src} frozen_asof={frozen}")
    chk.check("g1.dataset_rows_ok",
              n_rows == C.FROZEN_ROWS if frozen else n_rows >= 3000,
              f"rows={n_rows} frozen={frozen} source={rows_src}")

    results: list[dict] = [dict() for _ in C.BASELINE_CASES]
    barrier = threading.Barrier(len(C.BASELINE_CASES))
    peak = {"active": 0, "sampling": True}
    reg_for_sampler, _ = C.get_registry()

    def sampler() -> None:
        while peak["sampling"]:
            n = 0
            if reg_for_sampler is not None:
                s = C.stats_for(reg_for_sampler, db, "bigram")
                n = int(s.get("warm_workers_active", 0) or 0)
                if not n:
                    n = sum(1 for t in threading.enumerate()
                            if t.name == "ledger-index-prewarm" and t.is_alive())
            else:
                n = sum(1 for t in threading.enumerate()
                        if t.name == "ledger-index-prewarm" and t.is_alive())
            peak["active"] = max(peak["active"], n)
            time.sleep(0.02)

    def worker(i: int) -> None:
        case = C.BASELINE_CASES[i]
        barrier.wait()
        t0 = time.perf_counter()
        st = LedgerStore(db, force_branch="bigram")
        try:
            res = st.tiered_search(
                case["query"], session_id=case["session_id"], project=case["project"],
                profile=case["profile"], min_coverage=0.05, deadline_ms=4000,
                warm_wait_ms=7000,
            )
            wall = (time.perf_counter() - t0) * 1000.0
            results[i] = {
                "tag": case["tag"], "wall_ms": round(wall, 1),
                "duration_ms": res.duration_ms, "deadline_hit": bool(res.deadline_hit),
                "warm_ready": bool(res.warm_ready), "count": len(res.evidence),
                "phase": res.phase,
                "tiers": {t.tier: {"searched": t.searched, "kept": t.kept,
                                   "candidate_cap": getattr(t, "candidate_cap", 0),
                                   "deadline_cut": getattr(t, "deadline_cut", 0)}
                          for t in res.tiers},
            }
        except Exception as exc:  # noqa: BLE001
            results[i] = {"tag": case["tag"], "error": f"{type(exc).__name__}: {exc}"}
        finally:
            st.close()

    sth = threading.Thread(target=sampler, name="sampler", daemon=True)
    sth.start()
    ths = [threading.Thread(target=worker, args=(i,), name=f"cold{i}")
           for i in range(len(C.BASELINE_CASES))]
    for t in ths:
        t.start()
    for t in ths:
        t.join(120)
    peak["sampling"] = False
    sth.join(2.0)
    print("peak warm_workers_active (registry, sampled 20ms):", peak["active"])

    for r in results:
        r["wall_ms"] = r.get("wall_ms")
        chk.rows.append(r)
        print("sample tag=%s wr=%s dh=%s count=%s duration_ms=%s wall_ms=%s"
              % (r.get("tag"), r.get("warm_ready"), r.get("deadline_hit"),
                 r.get("count"), r.get("duration_ms"), r.get("wall_ms")))
    errs = [r.get("error") for r in results if r.get("error")]
    chk.check("g1.no_thread_errors", not errs, f"{errs}")
    durs = [r.get("duration_ms") for r in results if r.get("duration_ms") is not None]
    counts = [r.get("count") for r in results if r.get("count") is not None]
    chk.check("g1.all_four_samples", len(durs) == 4 and len(counts) == 4)
    chk.check("g1.no_empty_recall", len(counts) == 4 and all(c > 0 for c in counts),
              f"counts={counts}")
    chk.check("g1.no_duration_gt_7500", all(d <= 7500 for d in durs),
              f"max={max(durs) if durs else None}")
    chk.check("g1.all_duration_lt_8000", all(d < 8000 for d in durs),
              f"max={max(durs) if durs else None}")

    reg, why = C.get_registry()
    chk.check("g1.registry_present", reg is not None, why or "")
    if reg is not None:
        st = C.stats_for(reg, db, "bigram")
        print("registry stats:", json.dumps(st, ensure_ascii=False, default=str)[:400])
        chk.check("g1.build_count_eq_1", int(st.get("build_count", -1)) == 1, f"{st.get('build_count')}")
        # batch3d口径: build_count==1 (invariant) and warm_workers_active<=1
        # (enforced by the registry); warm_workers_spawned is diagnostic only.
        chk.check("g1.peak_warm_workers_active_le_1", peak["active"] <= 1,
                  f"peak_active={peak['active']} final_active={st.get('warm_workers_active')} "
                  f"spawned={st.get('warm_workers_spawned')}")
        chk.check("g1.warm_workers_active_0_at_end",
                  int(st.get("warm_workers_active", -1)) == 0, f"{st.get('warm_workers_active')}")
        chk.check("g1.warm_workers_spawned_ge_1",
                  int(st.get("warm_workers_spawned", 0)) >= 1, f"{st.get('warm_workers_spawned')}")
        chk.check("g1.epoch_monotonic_gt0", int(st.get("epoch", 0)) >= 1, f"{st.get('epoch')}")
    return chk.summary()


def _count(db: Path) -> int:
    import sqlite3

    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return int(c.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
    finally:
        c.close()


if __name__ == "__main__":
    idx = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    raise SystemExit(run(idx))
