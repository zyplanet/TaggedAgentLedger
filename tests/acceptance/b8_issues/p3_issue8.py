"""Probe #8 — prewarm request-set convergence + LRU eviction (contract §4).

Deterministic checks (no timing gates):
  G8-1   cap=2: three sequential scope prepares -> len(_warm_scope_keys) <= 2,
         evicted key not in _warm_scope_keys, _build_scope_index calls == 3
  G8-2   re-requesting the evicted scope -> exactly +1 build, len <= 2,
         wait_warm True
  G8-3   cap=2, one prepare requesting 4 scopes -> len <= 2, wait_warm True,
         builds == 4 (one per scope, no eviction storm)
  G8-4   _clear_scopes()/_drop_scope() keep request-set keys (invalidation is
         not eviction) and the next prewarm rebuilds the scopes
  G8-5   concurrency: one thread loops prepare on new/old scopes while another
         loops wait_warm(2.0) for ~1.2s -> no RuntimeError, no silent worker
         abort (final wait_warm(2.0) is True), len(_warm_scope_keys) <= cap+1
  G8-6   B1 linkage: cap=2, three EMPTY scopes -> ready_scopes has them, no
         zero-row _build_scope_index call, len(_warm_scope_keys) <= 2
  G8-BENCH  frozen protocol (contract §4.5): 5000 rows / 45 session scopes /
         MAX_SCOPE_CACHE=16; global ready first; only prepare 45 times; gate
         arm impl=rust: total < 1000ms, worst < 100ms, builds <= 46, after
         every prepare len(_warm_scope_keys) <= 16; final wait_warm(2.0) True
         and entry.warming False; 3 repetitions, median + raw samples

Run:  python3 tests/acceptance/b8_issues/p3_issue8.py [--json OUT]
"""

from __future__ import annotations

import logging
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json, prepare_sys_path  # noqa: E402

prepare_sys_path()

CAP_DEFAULT = 16


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def _seed(db: Path, scopes: list[str], per_scope: int = 10, extra_tag: str = "project:p8") -> None:
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            for s in scopes:
                for i in range(per_scope):
                    st.add(kind="fact", tags=[s, extra_tag],
                           text=f"部署 脚本 日志 检索 预热 作用域 {s} 行 {i} w{s}{i}")
    finally:
        st.close()


def _seed_even(db: Path, total: int = 5000, n_scopes: int = 45) -> None:
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            for i in range(total):
                s = f"session:s{i % n_scopes:02d}"
                st.add(kind="fact", tags=[s],
                       text=f"部署 脚本 日志 检索 预热 作用域 行 {i} {s} 词{i % 97}")
    finally:
        st.close()


def _spy_scope_build():
    from core.store import LedgerStore

    calls: list[int] = []
    orig = LedgerStore._build_scope_index

    def spy(self, members, tokens_map):
        calls.append(len(members) if hasattr(members, "__len__") else -1)
        return orig(self, members, tokens_map)

    LedgerStore._build_scope_index = spy

    def restore():
        LedgerStore._build_scope_index = orig

    return calls, restore


def _scope(tag: str):
    return (([tag], None))


def _prep(st, tag: str, *, wait_ms: float = 6600, detail: bool = True):
    return st.prepare(warm_wait_ms=wait_ms, scopes=[( [tag], None )], detail=detail)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p3_issue8")
    tmp = Path(tempfile.mkdtemp(prefix="b8_i8_"))

    from core.store import LedgerStore

    orig_cap = LedgerStore.MAX_SCOPE_CACHE
    cap_log = _Capture()
    root_logger = logging.getLogger()
    root_logger.addHandler(cap_log)
    try:
        # ---- G8-1 cap=2 sequential ------------------------------------------
        LedgerStore.MAX_SCOPE_CACHE = 2
        db1 = tmp / "g81.db"
        _seed(db1, ["session:s0", "session:s1", "session:s2"], per_scope=10)
        calls, restore = _spy_scope_build()
        st = LedgerStore(db1, force_branch="bigram")
        try:
            st.prepare(warm_wait_ms=6600)
            assert st.wait_warm(20)
            for s in ("session:s0", "session:s1", "session:s2"):
                _prep(st, s)
                st.wait_warm(20)
            keys = st._warm_scope_keys
            key0 = st._scope_key(["session:s0"], None)
            rec.check(
                "G8-1",
                len(keys) <= 2 and key0 not in keys and len(calls) == 3 and st.wait_warm(20),
                f"cap=2 sequential: len(warm_scope_keys)={len(keys)} s0_evicted={key0 not in keys} "
                f"build_calls={len(calls)} (expected 3) warm={st.wait_warm(20)}",
            )
            # ---- G8-2 re-request evicted -------------------------------------
            before = len(calls)
            _prep(st, "session:s0")
            st.wait_warm(20)
            keys2 = st._warm_scope_keys
            rec.check(
                "G8-2",
                len(calls) == before + 1 and len(keys2) <= 2 and st.wait_warm(20),
                f"re-request evicted scope: build delta={len(calls) - before} (expected 1) "
                f"len(keys)={len(keys2)} warm={st.wait_warm(20)}",
            )
        finally:
            restore()
            st.close()

        # ---- G8-3 one prepare requesting 4 scopes (cap 2) --------------------
        db3 = tmp / "g83.db"
        _seed(db3, [f"session:s{i}" for i in range(4)], per_scope=8)
        calls, restore = _spy_scope_build()
        st = LedgerStore(db3, force_branch="bigram")
        try:
            st.prepare(warm_wait_ms=6600)
            assert st.wait_warm(20)
            before = len(calls)
            st.prepare(
                warm_wait_ms=6600,
                scopes=[(["session:s%d" % i], None) for i in range(4)],
            )
            warm = st.wait_warm(20)
            keys = st._warm_scope_keys
            delta = len(calls) - before
            rec.check(
                "G8-3",
                len(keys) <= 2 and warm and delta == 4,
                f"one prepare x4 scopes cap=2: builds={delta} (expected 4) len(keys)={len(keys)} warm={warm}",
            )
        finally:
            restore()
            st.close()

        # ---- G8-4 clear/drop keep request-set keys ---------------------------
        db4 = tmp / "g84.db"
        _seed(db4, ["session:s0", "session:s1"], per_scope=8)
        calls, restore = _spy_scope_build()
        st = LedgerStore(db4, force_branch="bigram")
        try:
            st.prepare(warm_wait_ms=6600)
            assert st.wait_warm(20)
            for s in ("session:s0", "session:s1"):
                _prep(st, s)
                st.wait_warm(20)
            keys_before = set(st._warm_scope_keys)
            st._clear_scopes()
            keys_after_clear = set(st._warm_scope_keys)
            key0 = st._scope_key(["session:s0"], None)
            st._drop_scope(key0)
            keys_after_drop = set(st._warm_scope_keys)
            before = len(calls)
            st.start_prewarm(scopes=[(["session:s0"], None)])
            warm = st.wait_warm(20)
            rebuilt = len(calls) - before
            rec.check(
                "G8-4",
                keys_before == keys_after_clear == keys_after_drop and len(keys_after_clear) == 2
                and warm and rebuilt >= 1,
                f"invalidation keeps request-set keys: before={len(keys_before)} "
                f"after_clear={len(keys_after_clear)} after_drop={len(keys_after_drop)} "
                f"rebuilt={rebuilt} warm={warm}",
            )
        finally:
            restore()
            st.close()

        # ---- G8-5 concurrency ------------------------------------------------
        db5 = tmp / "g85.db"
        _seed(db5, [f"session:s{i}" for i in range(6)], per_scope=6)
        st = LedgerStore(db5, force_branch="bigram")
        errors: list[str] = []
        stop = threading.Event()
        try:
            st.prepare(warm_wait_ms=6600)
            assert st.wait_warm(20)

            def requester():
                i = 0
                while not stop.is_set():
                    tag = f"session:s{i % 6}"
                    try:
                        st.prepare(warm_wait_ms=20, scopes=[([tag], None)])
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{type(exc).__name__}: {exc}")
                        return
                    i += 1

            def waiter():
                while not stop.is_set():
                    try:
                        st.wait_warm(2.0)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{type(exc).__name__}: {exc}")
                        return

            t1 = threading.Thread(target=requester, daemon=True)
            t2 = threading.Thread(target=waiter, daemon=True)
            t1.start()
            t2.start()
            time.sleep(1.2)
            stop.set()
            t1.join(timeout=5)
            t2.join(timeout=5)
            st.start_prewarm(scopes=[(["session:s3"], None)])
            final_warm = st.wait_warm(3.0)
            keys = st._warm_scope_keys
            rec.check(
                "G8-5",
                not errors and final_warm and len(keys) <= 2 + 1,
                f"concurrency 1.2s: errors={errors[:3]} final_warm={final_warm} "
                f"len(keys)={len(keys)} (<= cap+1=3)",
            )
        finally:
            st.close()

        # ---- G8-6 B1 empty scopes with cap=2 ---------------------------------
        db6 = tmp / "g86.db"
        _seed(db6, ["project:p1"], per_scope=0)
        # put a few rows matching only project:p1 (no session tags)
        from core.store import LedgerStore as _LS

        st = _LS(db6, force_branch="bigram")
        with st.batch():
            for i in range(4):
                st.add(kind="fact", tags=["project:p1"], text=f"部署 脚本 日志 全局行 {i}")
        calls, restore = _spy_scope_build()
        try:
            st.prepare(warm_wait_ms=6600)
            assert st.wait_warm(20)
            out = st.prepare(
                warm_wait_ms=6600,
                scopes=[(["session:nope0"], None), (["session:nope1"], None), (["session:nope2"], None)],
                detail=True,
            )
            st.wait_warm(20)
            requested = set(getattr(out, "requested", ()) or ())
            ready = set(getattr(out, "ready_scopes", ()) or ())
            zero_row = [n for n in calls if n == 0]
            keys = st._warm_scope_keys
            rec.check(
                "G8-6",
                len(requested) == 3 and requested <= ready and not zero_row and len(keys) <= 2,
                f"B1 empty scopes under cap=2: requested={len(requested)} ready={len(ready)} "
                f"zero_row_builds={len(zero_row)} len(keys)={len(keys)}",
            )
        finally:
            restore()
            st.close()

        # ---- G8-BENCH frozen protocol ---------------------------------------
        from core import _backend

        probe_ok = bool(_backend.backend().probe())
        bench_db = tmp / "bench45.db"
        _seed_even(bench_db, total=5000, n_scopes=45)
        reps = []
        LedgerStore.MAX_SCOPE_CACHE = CAP_DEFAULT
        for rep in range(3):
            calls, restore = _spy_scope_build()
            st = LedgerStore(bench_db, force_branch="bigram")
            try:
                st.prepare(warm_wait_ms=6600)
                assert st.wait_warm(30), "global warm did not settle before the timed loop"
                calls.clear()
                durs: list[float] = []
                key_violations = 0
                for i in range(45):
                    t0 = time.perf_counter()
                    st.prepare(
                        warm_wait_ms=6600,
                        scopes=[(["session:s%02d" % i], None)],
                        detail=True,
                    )
                    durs.append((time.perf_counter() - t0) * 1000.0)
                    if len(st._warm_scope_keys) > CAP_DEFAULT:
                        key_violations += 1
                final_warm = st.wait_warm(2.0)
                warming = bool(getattr(st._entry, "warming", False))
                reps.append({
                    "total_ms": round(sum(durs), 2),
                    "worst_ms": round(max(durs), 2),
                    "builds": len(calls),
                    "key_violations": key_violations,
                    "final_warm": bool(final_warm),
                    "warming": warming,
                })
            finally:
                restore()
                st.close()
        tot_med = statistics.median(r["total_ms"] for r in reps)
        worst_med = statistics.median(r["worst_ms"] for r in reps)
        build_med = statistics.median(r["builds"] for r in reps)
        gate_ok = (
            tot_med < 1000.0 and worst_med < 100.0 and build_med <= 46
            and all(r["key_violations"] == 0 for r in reps)
            and all(r["final_warm"] and not r["warming"] for r in reps)
        )
        msg = (f"bench 5000 rows/45 scopes/cap16: total_med={tot_med:.1f}ms (<1000) "
               f"worst_med={worst_med:.1f}ms (<100) builds_med={build_med:.0f} (<=46) "
               f"reps={reps} arm={'rust' if probe_ok else 'python(INFO)'}")
        if probe_ok:
            rec.check("G8-BENCH", gate_ok, msg)
        else:
            rec.info("G8-BENCH", "python gate arm only (rust probe False); " + msg)
    finally:
        LedgerStore.MAX_SCOPE_CACHE = orig_cap
        root_logger.removeHandler(cap_log)
        if cap_log.records:
            rec.info("G8-ERRLOG", f"ERROR log records during probe: {len(cap_log.records)}")

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p3_issue8", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
