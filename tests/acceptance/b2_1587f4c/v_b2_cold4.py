"""Verifier batch2b probe D: 4-instance concurrent cold start on a copy of the
real ledger.db, mirroring the 13:37:28 / 13:37:40 cold-start events.

Run per iteration (fresh copy + fresh process):
    python v_b2_cold4.py <run_idx>
Writes JSON result next to the script: v_b2_cold4_run<idx>.json
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import os
ROOT = Path(os.environ.get("B2_ROOT", "D:/hermes-workspace/hermes-memory"))
sys.path.insert(0, str(ROOT))

from core.query_clean import clean_prefetch_query  # noqa: E402
from core.store import LedgerStore  # noqa: E402

SCRATCH = Path(os.path.dirname(os.path.abspath(__file__)))
LIVE_DB = Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes-memory\ledger.db"))

# four cold-start events from deployment #10 (13:36:39 / 13:37:16 / 13:37:28 / 13:37:40)
CASES = [
    {"tag": "13:36:39", "event_id": 178, "baseline_dur": 5807.059, "baseline_count": 9,
     "session_id": "local-401d92d0ee9e335d969197d917ca95f3c191263a77165aa41a9311b73ec181b0",
     "profile": "default", "project": "general", "query": "我重启了"},
    {"tag": "13:37:16", "event_id": 179, "baseline_dur": 7424.028, "baseline_count": 4,
     "session_id": "local-de36eedf0ca2137c39675014dc8c820c576959c1d17c791f48be8e3c3d9cedeb",
     "profile": "default", "project": "general", "query": None},
    {"tag": "13:37:28", "event_id": 180, "baseline_dur": 10085.764, "baseline_count": 1,
     "session_id": "local-fdc784dea3fc938027bfc2517b5d73b00557d84ba14e106c145faf5f61a37d52",
     "profile": "default", "project": "general", "query": None},
    {"tag": "13:37:40", "event_id": 181, "baseline_dur": 7279.998, "baseline_count": 0,
     "session_id": "local-13b86f44662eec19edb4d19a33635183190b1fedc021cb611757249dc8028792",
     "profile": "default", "project": "general", "query": None},
]


def load_queries() -> None:
    obs = Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes-memory\ledger_obs.db"))
    c = sqlite3.connect(f"file:{obs}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    for case in CASES:
        if case["query"] is not None:
            continue
        r = c.execute(
            "SELECT query_used_trim FROM recall_event WHERE id = ?", (case["event_id"],)).fetchone()
        case["query"] = r["query_used_trim"]
    c.close()


AS_OF = os.environ.get("B2_COLD_ASOF", "2026-12-27T05:37:40+00:00")


def backup_live(dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        p = Path(str(dest) + suf)
        if p.exists():
            p.unlink()
    src = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dest))
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    if AS_OF:
        # apples-to-apples with the 13:37:40 baseline: drop rows created after it
        d = sqlite3.connect(str(dest))
        with d:
            d.execute("DELETE FROM memories WHERE created_at > ?", (AS_OF,))
        d.close()


def run(run_idx: int) -> dict:
    load_queries()
    workdir = SCRATCH / f"b2_cold_run{run_idx}"
    if workdir.exists():
        shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True, exist_ok=True)
    db = workdir / "ledger.db"
    backup_live(db)

    n_inst = int(os.environ.get("B2_COLD_N", str(len(CASES))))
    active = CASES[:n_inst]
    results: list[dict] = [dict() for _ in active]
    barrier = threading.Barrier(len(active))

    def worker(i: int) -> None:
        case = active[i]
        used = clean_prefetch_query(case["query"]).text
        barrier.wait()
        t0 = time.perf_counter()
        st = LedgerStore(db, force_branch="bigram")
        try:
            res = st.tiered_search(
                used, session_id=case["session_id"], project=case["project"],
                profile=case["profile"], min_coverage=0.05, deadline_ms=4000,
                warm_wait_ms=7000,
            )
            wall = (time.perf_counter() - t0) * 1000.0
            tr = {t.tier: t for t in res.tiers}
            results[i] = {
                "tag": case["tag"], "baseline_dur": case["baseline_dur"],
                "baseline_count": case["baseline_count"],
                "wall_ms": round(wall, 1), "duration_ms": res.duration_ms,
                "deadline_hit": bool(res.deadline_hit), "warm_ready": bool(res.warm_ready),
                "count": len(res.evidence), "build_ms": res.build_ms,
                "phase": res.phase,
                "tiers": {n: {"searched": tr[n].searched, "kept": tr[n].kept,
                              "dur": tr[n].duration_ms} for n in tr},
                "query_len": len(used),
            }
        except Exception as exc:  # pragma: no cover
            results[i] = {"tag": case["tag"], "error": f"{type(exc).__name__}: {exc}"}
        finally:
            st.close()

    threads = [threading.Thread(target=worker, args=(i,), name=f"cold{i}") for i in range(len(active))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    durs = [r.get("duration_ms") for r in results]
    counts = [r.get("count") for r in results]
    out = {
        "run": run_idx,
        "interpreter": sys.executable,
        "results": results,
        "max_duration_ms": max(d for d in durs if d is not None),
        "min_duration_ms": min(d for d in durs if d is not None),
        "all_lt_8000": all(d is not None and d < 8000 for d in durs),
        "none_gt_7500": all(d is not None and d <= 7500 for d in durs),
        "no_empty_recall": all(c is not None and c > 0 for c in counts),
    }
    (SCRATCH / f"v_b2_cold4_run{run_idx}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    idx = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    o = run(idx)
    print(json.dumps({k: v for k, v in o.items() if k != "results"}, ensure_ascii=False))
    for r in o["results"]:
        print(" ", r["tag"], "dur=", r["duration_ms"], "wall=", r["wall_ms"], "dh=", r["deadline_hit"],
              "wr=", r["warm_ready"], "n=", r["count"], "build=", r["build_ms"], "phase=", r["phase"])
