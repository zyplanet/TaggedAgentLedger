"""batch3 gate G4: immutable base + overlay increments; readers never hold
_search_lock (designer §3/§6/§8.5).

Asserts on a synthetic store (fast, deterministic):
  * write via store A publishes a NEW epoch (state swapped, not mutated in place)
  * store B (same db, same registry key) sees the added row on its next search
    without a rebuild (build_count unchanged)
  * deleting the row makes it disappear from B's results (removed_ids honored)
  * holding the registry Entry's build_lock for 500ms does NOT block scoring:
    concurrent readers finish with p95 < 500ms and no errors
  * 3 reader threads scoring continuously while a single add happens: add
    wall time max <= 500ms (release_gate concurrent_add budget)
  * INFO (non-blocking): overlay compaction threshold move is reported

Usage: python g4_overlay_incremental.py      (venv python)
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

MARK_ADD = "量子香蕉 ZXQ9981 独有词组"
MARK_DEL = "火山荔枝 ZXQ7742 待删除"


def run() -> int:
    from core import lifecycle
    from core.store import LedgerStore

    chk = C.Checks("g4_overlay_incremental")
    reg, why = C.get_registry()
    chk.check("g4.registry_present", reg is not None, why or "")
    if reg is None:
        return chk.summary()

    work = C.SCRATCH / "_work_g4"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    db = work / "g4.db"

    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(400):
                A.add(kind="fact", tags=["project:g4"], text=f"部署 脚本 日志 超时 记录 {i}")
        A.start_prewarm(scopes=[])
        assert A.wait_warm(timeout=30)
        st0 = C.stats_for(reg, db, "bigram")
        ep0, bc0 = int(st0.get("epoch", 0)), int(st0.get("build_count", 0))
        print("baseline stats:", json.dumps(st0, default=str)[:200])
        chk.check("g4.epoch_ge_1", ep0 >= 1, f"epoch={ep0}")
        chk.check("g4.build_count_1", bc0 == 1, f"build_count={bc0}")

        # add via A -> new epoch published, B sees it without rebuild
        m = A.add(kind="fact", tags=["project:g4"], text=MARK_ADD)
        st1 = C.stats_for(reg, db, "bigram")
        ep1, bc1 = int(st1.get("epoch", 0)), int(st1.get("build_count", 0))
        print("after add stats:", json.dumps(st1, default=str)[:200])
        chk.check("g4.add_publishes_new_epoch", ep1 > ep0, f"epoch {ep0} -> {ep1}")
        rB = B.search("量子香蕉 ZXQ9981", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
        ids = [e.memory_id for e in rB.evidence]
        chk.check("g4.B_sees_added_row_without_rebuild",
                  m.id in ids and int(C.stats_for(reg, db, "bigram").get("build_count", 0)) == bc0,
                  f"ids={ids[:3]} build_count={C.stats_for(reg, db, 'bigram').get('build_count')}")
        # B's read must be a single published state whose epoch == registry epoch
        ent0 = C.entry_of(reg, db, "bigram")
        cur0 = None
        if ent0 is not None:
            for attr in ("current", "state"):
                cand = getattr(ent0, attr, None)
                if cand is not None and hasattr(cand, "epoch"):
                    cur0 = cand
                    break
        if cur0 is not None and hasattr(cur0, "epoch"):
            chk.check("g4.read_state_epoch_equals_published", int(cur0.epoch) == ep1,
                      f"state.epoch={cur0.epoch} registry.epoch={ep1}")

        # publish-on-write (designer ruling): every single add/delete return must
        # strictly advance epoch; epoch counts published states, not dirty marks.
        seq = []
        prev = ep1
        for k in range(4):
            A.add(kind="fact", tags=["project:g4"], text=f"逐条发布 校验 {k}")
            cur = int(C.stats_for(reg, db, "bigram").get("epoch", 0))
            seq.append((prev, cur))
            prev = cur
        print("epoch chain after 4 single adds:", seq)
        chk.check("g4.each_single_add_epoch_strictly_grows",
                  all(b > a for a, b in seq), f"{seq}")

        # delete via A -> B no longer returns it
        md = A.add(kind="fact", tags=["project:g4"], text=MARK_DEL)
        ep_before_del = int(C.stats_for(reg, db, "bigram").get("epoch", 0))
        rB1 = B.search("火山荔枝 ZXQ7742", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
        chk.check("g4.added_before_delete_seen", md.id in [e.memory_id for e in rB1.evidence],
                  f"n={len(rB1.evidence)}")
        lifecycle.delete(A, md.id)
        ep_after_del = int(C.stats_for(reg, db, "bigram").get("epoch", 0))
        chk.check("g4.delete_publishes_new_epoch", ep_after_del > ep_before_del,
                  f"{ep_before_del} -> {ep_after_del}")
        rB2 = B.search("火山荔枝 ZXQ7742", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
        chk.check("g4.deleted_row_gone_from_B",
                  md.id not in [e.memory_id for e in rB2.evidence], f"ids={[e.memory_id for e in rB2.evidence]}")

        # a cancelled warming build must not publish and must not consume an epoch
        dbc = work / "g4_cancel.db"
        D = LedgerStore(dbc, force_branch="bigram")
        D.start_prewarm(scopes=[])
        time.sleep(0.01)
        D.close()
        time.sleep(0.2)
        E = LedgerStore(dbc, force_branch="bigram")
        try:
            E.start_prewarm(scopes=[])
            okE = E.wait_warm(timeout=30)
            ste = C.stats_for(reg, dbc, "bigram")
            chk.check("g4.cancelled_warming_no_epoch_no_publish",
                      okE and int(ste.get("epoch", 0)) == 1 and int(ste.get("build_count", 0)) == 1,
                      f"ok={okE} stats={json.dumps(ste, default=str)[:160]}")
        finally:
            E.close()

        # readers not blocked while the entry's build_lock is held
        ent = C.entry_of(reg, db, "bigram")
        lock = getattr(ent, "build_lock", None) if ent is not None else None
        if lock is None:
            print("INFO no entry.build_lock exposed; skipping lock-hold construction")
            chk.check("g4.build_lock_exposed", False, "entry.build_lock missing from registry")
        else:
            held = threading.Event()

            def holder():
                lock.acquire()
                try:
                    held.set()
                    time.sleep(0.5)
                finally:
                    lock.release()

            th = threading.Thread(target=holder)
            th.start()
            assert held.wait(2.0)
            lat = []
            errs = []
            for _ in range(15):
                t0 = time.perf_counter()
                try:
                    B.search("部署 脚本 日志 超时", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
                except Exception as exc:  # noqa: BLE001
                    errs.append(str(exc))
                lat.append((time.perf_counter() - t0) * 1000)
            th.join(5.0)
            print(f"reader latency while build_lock held: n={len(lat)} p50={C.pct(lat, 0.5):.1f} "
                  f"p95={C.pct(lat, 0.95):.1f} max={max(lat):.1f}")
            chk.check("g4.readers_not_blocked_by_build_lock",
                      not errs and C.pct(lat, 0.95) < 500, f"p95={C.pct(lat, 0.95):.1f}ms errs={errs[:1]}")

        # 3 readers scoring continuously while one add happens: add <= 500ms
        stop = threading.Event()
        rlat: list[float] = []
        rerr: list[str] = []

        def reader():
            while not stop.is_set():
                t0 = time.perf_counter()
                try:
                    B.search("部署 脚本 日志 超时", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
                except Exception as exc:  # noqa: BLE001
                    rerr.append(str(exc))
                rlat.append((time.perf_counter() - t0) * 1000)

        rths = [threading.Thread(target=reader, daemon=True) for _ in range(3)]
        for t in rths:
            t.start()
        time.sleep(0.2)
        add_ms = []
        for k in range(10):
            t0 = time.perf_counter()
            A.add(kind="fact", tags=["project:g4"], text=f"并发写入 新行 {k} 香蕉 9")
            add_ms.append((time.perf_counter() - t0) * 1000)
            time.sleep(0.02)
        stop.set()
        for t in rths:
            t.join(5)
        print(f"concurrent add: n={len(add_ms)} p50={C.pct(add_ms,0.5):.1f} "
              f"max={max(add_ms):.1f}ms ; reader samples={len(rlat)} p95={C.pct(rlat,0.95):.1f}ms")
        chk.check("g4.concurrent_add_max<=500ms", max(add_ms) <= 500.0, f"max={max(add_ms):.1f}ms")
        chk.check("g4.readers_no_errors", not rerr, f"{rerr[:2]}")
        chk.check("g4.reader_p95<1000ms", len(rlat) > 0 and C.pct(rlat, 0.95) < 1000.0,
                  f"p95={C.pct(rlat, 0.95):.1f}ms n={len(rlat)}")

        # one call = ONE frozen IndexState (designer batch3c rule 2): another
        # store publishing mid-call must not leak into this call's four tiers.
        MARK_MID = "中途发布 ZXQ5520 新行"
        orig_search = A.search
        state = {"done": False, "new_id": None}

        def hooked_search(*a, **k):
            out = orig_search(*a, **k)
            if not state["done"]:
                state["done"] = True
                state["new_id"] = B.add(kind="fact", tags=["project:g4"], text=MARK_MID).id
            return out

        A.search = hooked_search  # type: ignore
        try:
            res = A.tiered_search("部署 脚本 日志 超时", session_id="s-one", project="g4",
                                  profile="dev", min_coverage=0.0)
        finally:
            A.search = orig_search  # type: ignore
        ev_ids = [e.memory_id for e in res.evidence]
        tier_ids = [i for t in res.tiers for i in getattr(t, "matched_ids", [])]
        chk.check("g4.one_call_one_state_no_midpublish_leak",
                  state["done"] and state["new_id"] not in ev_ids and state["new_id"] not in tier_ids,
                  f"mid_id={state['new_id']} in_ev={state['new_id'] in ev_ids} in_tiers={state['new_id'] in tier_ids}")
        nxt = A.tiered_search("中途发布 ZXQ5520", session_id="s-one", project="g4",
                              profile="dev", min_coverage=0.0)
        chk.check("g4.next_call_sees_midpublished_row",
                  state["new_id"] in [e.memory_id for e in nxt.evidence]
                  or state["new_id"] in [i for t in nxt.tiers for i in getattr(t, "matched_ids", [])],
                  f"mid_id={state['new_id']}")

        # concurrent vendor BM25 read must equal serial (designer batch3c rule 3)
        entx = C.entry_of(reg, db, "bigram")
        stx_obj = None
        for attr in ("current", "state"):
            cand = getattr(entx, attr, None) if entx is not None else None
            if cand is not None:
                stx_obj = cand
                break
        idx = getattr(stx_obj, "base", None) if stx_obj is not None else None
        if idx is None:
            idx = getattr(A, "_index", None)
        if idx is None:
            chk.check("g4.vendor_index_accessible", False, "no frozen index exposed")
        else:
            q = "部署 脚本 日志 超时"
            serial = idx.search(q, top_k=len(idx))
            outs: list = [None] * 8
            errs_c: list[str] = []
            bar = threading.Barrier(8)

            def rd(i: int):
                try:
                    bar.wait()
                    for _ in range(3):
                        outs[i] = idx.search(q, top_k=len(idx))
                except Exception as exc:  # noqa: BLE001
                    errs_c.append(f"{type(exc).__name__}: {exc}")

            rths2 = [threading.Thread(target=rd, args=(i,)) for i in range(8)]
            for t in rths2:
                t.start()
            for t in rths2:
                t.join(20)
            same = all(o == serial for o in outs)
            chk.check("g4.concurrent_vendor_read_equals_serial", same and not errs_c,
                      f"n={len(serial)} errs={errs_c[:1]} equal={same}")

        # INFO: compaction presence
        stx = C.stats_for(reg, db, "bigram")
        print("INFO final stats:", json.dumps(stx, default=str)[:300])
        chk.check("g4.epoch_monotonic_after_writes", int(stx.get("epoch", 0)) > ep1,
                  f"epoch={stx.get('epoch')}")
    finally:
        A.close()
        B.close()
    return chk.summary()


if __name__ == "__main__":
    raise SystemExit(run())
