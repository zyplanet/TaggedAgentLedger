"""batch3b IndexRegistry contract tests.

Covers the designer acceptance matrix deterministically in-repo:
  * four instances on the same (db, branch) share ONE single-flight build;
  * refcounted close: A closing never affects B; last release removes the
    entry; a fresh attach rebuilds with epoch restarting at 1;
  * close while warming cancels the build (no publish, no epoch consumed);
  * publish-on-write: every add/delete publishes a new frozen IndexState and
    epoch == entry.current.epoch (publish-only, never a dirty mark);
  * immutable base + overlay: published base is never mutated; delta lands in
    overlay_ids / removed_ids; readers see B's writes without a rebuild;
  * lock-free readers: holding entry.build_lock does not block scoring;
  * concurrent stress: reader scoring while a writer does 200 add/delete/new
    scope ops -- no exceptions, every returned evidence id comes from the ONE
    captured immutable state (no torn/epoch-mixed rows).
"""

from __future__ import annotations

import dataclasses
import threading
import time

import pytest

from core import lifecycle
from core.index_registry import IndexState, registry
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


def _warm(store: LedgerStore) -> None:
    store.start_prewarm(scopes=[])
    assert store.wait_warm(timeout=20)


def test_single_flight_four_instances_share_one_build(tmp_path):
    db = tmp_path / "sf.db"
    seed = LedgerStore(db, force_branch="bigram")
    try:
        with seed.batch():
            for i in range(40):
                seed.add(kind="fact", tags=["project:p"], text=f"预热 单飞 测试 行 {i}")
    finally:
        seed.close()
    stores = [LedgerStore(db, force_branch="bigram") for _ in range(4)]
    try:
        barrier = threading.Barrier(4)
        errs: list[BaseException] = []

        def worker(s: LedgerStore) -> None:
            try:
                barrier.wait(5)
                s.start_prewarm(scopes=[])
                assert s.wait_warm(timeout=20)
            except BaseException as exc:  # pragma: no cover
                errs.append(exc)

        ths = [threading.Thread(target=worker, args=(s,)) for s in stores]
        for t in ths:
            t.start()
        for t in ths:
            t.join(20)
        assert not errs, errs
        st = _stats_for(db)
        assert st["build_count"] == 1
        assert st["warm_workers_spawned"] == 1
        assert st["warm_workers_active"] == 0
        assert st["epoch"] >= 1
    finally:
        for s in stores:
            s.close()


def test_refcount_close_and_rebuild_epoch_restart(tmp_path):
    db = tmp_path / "rc.db"
    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(30):
                A.add(kind="fact", tags=["project:p"], text=f"引用 计数 压力 行 {i}")
        _warm(A)
        ep = int(_stats_for(db)["epoch"])
        # A closing leaves B working on the same published state, no rebuild
        A.close()
        A.close()  # idempotent
        r = B.search("引用 计数", limit=5, deadline_ms=0, entry_budget_ms=0)
        assert r.evidence
        st = _stats_for(db)
        assert st["build_count"] == 1
        assert int(st["epoch"]) == ep
        assert _entry_for(db) is not None
    finally:
        B.close()
    assert _entry_for(db) is None
    # fresh attach after full release rebuilds from scratch: epoch == 1
    C = LedgerStore(db, force_branch="bigram")
    try:
        _warm(C)
        st = _stats_for(db)
        assert st["build_count"] == 1
        assert st["epoch"] == 1
        assert isinstance(C._entry.current, IndexState)
        assert C._entry.current.epoch == 1
    finally:
        C.close()


def test_cancel_warming_consumes_no_epoch_and_never_publishes(tmp_path):
    db = tmp_path / "cancel.db"
    seed = LedgerStore(db, force_branch="bigram")
    try:
        with seed.batch():
            for i in range(120):
                seed.add(kind="fact", tags=["project:p"], text=f"取消 预热 测试 行 {i}")
    finally:
        seed.close()
    D = LedgerStore(db, force_branch="bigram")
    D.start_prewarm(scopes=[])
    time.sleep(0.005)
    D.close()
    time.sleep(0.2)
    assert _entry_for(db) is None
    E = LedgerStore(db, force_branch="bigram")
    try:
        _warm(E)
        st = _stats_for(db)
        assert st["build_count"] == 1
        assert st["epoch"] == 1
        assert E._entry.current.epoch == 1
    finally:
        E.close()


def test_publish_on_write_epoch_and_immutable_base_overlay(tmp_path):
    db = tmp_path / "pub.db"
    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(160):
                A.add(kind="fact", tags=["project:p"], text=f"发布 状态 初始 行 {i}")
        _warm(A)
        entry = _entry_for(db)
        assert entry is not None
        st0 = entry.current
        assert isinstance(st0, IndexState)
        assert st0.epoch == entry.epoch
        with pytest.raises(dataclasses.FrozenInstanceError):
            st0.epoch = 999  # type: ignore[misc]
        bc0 = int(_stats_for(db)["build_count"])
        ep0 = entry.epoch

        m = A.add(kind="fact", tags=["project:p"], text="量子香蕉 发布 独有 词条")
        assert entry.epoch == ep0 + 1
        assert entry.current.epoch == entry.epoch
        assert entry.current.base is st0.base  # immutable base reused
        assert entry.current.overlay is not None
        assert m.id in entry.current.overlay_ids
        assert not entry.current.removed_ids
        # B sees the added row without triggering a rebuild
        rB = B.search("量子香蕉 发布", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0)
        assert m.id in [e.memory_id for e in rB.evidence]
        assert int(_stats_for(db)["build_count"]) == bc0

        # every single add/delete return strictly advances the published epoch
        prev = entry.epoch
        for k in range(3):
            A.add(kind="fact", tags=["project:p"], text=f"逐条 发布 校验 {k}")
            assert entry.epoch > prev
            assert entry.current.epoch == entry.epoch
            prev = entry.epoch
        md = A.add(kind="fact", tags=["project:p"], text="火山荔枝 待删除 词条")
        ep_before_del = entry.epoch
        assert md.id in [
            e.memory_id
            for e in B.search("火山荔枝", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0).evidence
        ]
        assert lifecycle.delete(A, md.id)
        assert entry.epoch > ep_before_del
        assert md.id in entry.current.removed_ids
        assert md.id not in entry.current.rows
        assert md.id not in [
            e.memory_id
            for e in B.search("火山荔枝", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0).evidence
        ]
    finally:
        A.close()
        B.close()


def test_holding_build_lock_does_not_block_readers(tmp_path):
    db = tmp_path / "lock.db"
    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(120):
                A.add(kind="fact", tags=["project:p"], text=f"锁 读 测试 行 {i}")
        _warm(A)
        entry = _entry_for(db)
        assert entry is not None
        held = threading.Event()

        def holder() -> None:
            with entry.build_lock:
                held.set()
                time.sleep(0.4)

        th = threading.Thread(target=holder)
        th.start()
        assert held.wait(2)
        lat: list[float] = []
        errs: list[BaseException] = []
        for _ in range(12):
            t0 = time.perf_counter()
            try:
                r = B.search("锁 读 测试", limit=5, deadline_ms=0, entry_budget_ms=0)
                assert r.evidence
            except BaseException as exc:  # pragma: no cover
                errs.append(exc)
            lat.append((time.perf_counter() - t0) * 1000.0)
        th.join(2)
        assert not errs, errs
        lat.sort()
        assert lat[int(len(lat) * 0.95) - 1] < 250.0
    finally:
        A.close()
        B.close()


def test_reader_writer_stress_no_torn_state_or_mixed_epochs(tmp_path):
    db = tmp_path / "stress.db"
    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(160):
                A.add(kind="fact", tags=["project:p"], text=f"压力 并发 测试 初始 行 {i}")
        _warm(A)
        captured: list[tuple[int, IndexState, list[str]]] = []
        errors: list[BaseException] = []
        stop = threading.Event()
        orig_sr = B._search_run

        def spy(*args, **kwargs):
            st = getattr(B._tls, "read_state", None)
            res = orig_sr(*args, **kwargs)
            if st is not None:
                captured.append((threading.get_ident(), st, [e.memory_id for e in res.evidence]))
            return res

        B._search_run = spy  # type: ignore[method-assign]

        def reader() -> None:
            try:
                while not stop.is_set():
                    B.search(
                        "压力 并发 测试",
                        limit=50,
                        include_superseded=True,
                        deadline_ms=0,
                        entry_budget_ms=0,
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def writer() -> None:
            try:
                for i in range(200):
                    m = A.add(
                        kind="fact",
                        tags=["project:p", f"session:s{i % 5}"],
                        text=f"压力 并发 测试 写入 {i}",
                    )
                    if i % 4 == 3:
                        lifecycle.delete(A, m.id)
                    if i % 10 == 0:
                        A.search(
                            f"压力 并发 {i}",
                            tags=[f"project:new{i % 3}"],
                            limit=2,
                            deadline_ms=0,
                            entry_budget_ms=0,
                        )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        rths = [threading.Thread(target=reader, daemon=True) for _ in range(2)]
        wth = threading.Thread(target=writer, daemon=True)
        for t in rths:
            t.start()
        wth.start()
        wth.join(60)
        stop.set()
        for t in rths:
            t.join(20)
        B._search_run = orig_sr  # type: ignore[method-assign]
        assert not errors, errors[:3]
        assert captured, "reader produced no samples"
        by_thread: dict[int, list[int]] = {}
        for tid, st, _ids in captured:
            by_thread.setdefault(tid, []).append(st.epoch)
        for tid, eps in by_thread.items():
            assert eps == sorted(eps), f"thread {tid}: published epochs went backwards"
        epochs = [st.epoch for _tid, st, _ids in captured]
        nonempty = 0
        for _tid, st, ids in captured:
            assert isinstance(st, IndexState)
            for mid in ids:
                # every returned evidence id belongs to the ONE captured
                # immutable state snapshot (no torn dict / epoch mixture)
                assert mid in st.rows
            if ids:
                nonempty += 1
        assert nonempty > 0
        assert max(epochs) >= min(epochs)
    finally:
        A.close()
        B.close()


def test_external_contract_phase_and_obs_columns_unchanged(tmp_path):
    from core.obs import model as obs_model
    from core.obs import store as obs_store

    row_cols = set(obs_model.ROW_COLUMNS)
    additive = {c for t in obs_store.ADDITIVE_COLUMNS.values() for c, _ddl in t}
    for bad in ("candidate_cap", "deadline_cut", "epoch", "warm_ready_epoch"):
        assert bad not in row_cols
        assert bad not in additive
    assert obs_model.PHASE_KEYS == (
        "prepare_ms", "lock_wait_ms", "tiers_ms", "other_ms", "sync", "dirty"
    )
    db = tmp_path / "obskeys.db"
    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            for i in range(10):
                st.add(kind="fact", tags=["project:p"], text=f"字段 契约 测试 行 {i}")
        r = st.tiered_search(
            "字段 契约", session_id="s1", project="p", profile="dev",
            deadline_ms=0, entry_budget_ms=0,
        )
        assert set(r.phase) == set(obs_model.PHASE_KEYS)
        assert r.deadline_hit is False
        assert r.evidence
    finally:
        st.close()

def test_tiered_search_one_call_one_frozen_state(tmp_path):
    """batch3c: one tiered_search binds ONE IndexState at entry; a concurrent
    publish from another store mid-call must not tear the four tier views."""
    db = tmp_path / "onecall.db"
    A = LedgerStore(db, force_branch="bigram")
    B = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(40):
                A.add(
                    kind="fact",
                    tags=["session:s1", "project:p", "profile:dev"],
                    text=f"部署 脚本 日志 冻结 快照 行 {i}",
                )
        A.start_prewarm(scopes=[(["session:s1"], None), (["project:p"], None), (["profile:dev"], None)])
        assert A.wait_warm(timeout=20)
        r0 = A.tiered_search(
            "部署 脚本 日志", session_id="s1", project="p", profile="dev",
            deadline_ms=0, entry_budget_ms=0,
        )
        assert r0.evidence
        old_state = A._entry.current
        old_ids = set(old_state.rows)
        new_ids: list[str] = []

        orig_run = A._search_run
        fired = {"n": 0}

        def spy(*args, **kwargs):
            fired["n"] += 1
            if fired["n"] == 1:
                m = B.add(
                    kind="fact",
                    tags=["session:s1", "project:p", "profile:dev"],
                    text="量子香蕉 新 纪元 部署 脚本 日志",
                )
                new_ids.append(m.id)
            return orig_run(*args, **kwargs)

        A._search_run = spy  # type: ignore[method-assign]
        try:
            res = A.tiered_search(
                "部署 脚本 日志", session_id="s1", project="p", profile="dev",
                deadline_ms=0, entry_budget_ms=0,
            )
        finally:
            A._search_run = orig_run  # type: ignore[method-assign]
        assert new_ids and new_ids[0] not in old_ids
        assert A._entry.current.epoch > old_state.epoch  # the publish happened
        assert res.evidence
        matched_all: list[str] = []
        for trace in res.tiers:
            matched_all.extend(trace.matched_ids)
            for mid in trace.matched_ids:
                assert mid in old_ids
                assert mid != new_ids[0]
        assert matched_all, "all four tiers should have matched ids for the fixture"
        for ev in res.evidence:
            assert ev.memory_id in old_ids
            assert ev.memory_id != new_ids[0]
    finally:
        A.close()
        B.close()


def test_concurrent_vendor_search_equals_serial(tmp_path):
    """batch3c: shared immutable BM25 is safe for concurrent readers: 8
    threads x index.search(top_k=1500) equal the serial result bit-for-bit."""
    from concurrent.futures import ThreadPoolExecutor

    db = tmp_path / "conc_read.db"
    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            for i in range(240):
                st.add(kind="fact", tags=["project:p"], text=f"并发 读取 共享 索引 行 {i} 日志")
        _warm(st)
        state = st._entry.current
        assert isinstance(state, IndexState)
        index = state.index
        query = "并发 读取 共享 索引 日志"
        serial = index.search(query, top_k=1500)
        assert serial

        def one_run(_i: int):
            out = index.search(query, top_k=1500)
            assert out == serial
            return len(out)

        with ThreadPoolExecutor(max_workers=8) as pool:
            counts = list(pool.map(one_run, range(8 * 3)))
        assert counts and all(c == len(serial) for c in counts)
    finally:
        st.close()


def test_no_published_state_is_the_only_zero_evidence_case(tmp_path, monkeypatch):
    """batch3c: with entry.current is None (never published) even a ready
    prepare cannot score -> zero evidence; only state absence yields empty."""
    from core.store import PrepareOutcome

    db = tmp_path / "nostate.db"
    st = LedgerStore(db, force_branch="bigram")
    try:
        assert st._entry.current is None

        def ready_prepare(warm_wait_ms=None, scopes=(), *, entry_deadline=None, detail=False):
            return PrepareOutcome(True, frozenset(), (), False, 0.0)

        monkeypatch.setattr(st, "prepare", ready_prepare)
        res = st.tiered_search(
            "部署 脚本", session_id="s1", project="p", profile="dev",
            deadline_ms=0, entry_budget_ms=0,
        )
        assert res.evidence == []
        assert res.deadline_hit is True and res.warm_ready is False
        assert res.phase["lock_wait_ms"] == 0.0
        assert all(t.searched == 0 and t.kept == 0 for t in res.tiers)
    finally:
        st.close()

def test_scope_only_requests_keep_warm_workers_active_le_1(tmp_path, monkeypatch):
    """batch3d: scope-only rebuilds share the single active prewarm worker;
    concurrent scope requests never spawn a second worker (peak active <= 1)."""
    import time as _t

    db = tmp_path / "scope_sf.db"
    A = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(40):
                A.add(
                    kind="fact",
                    tags=["session:s0", "project:p0", "profile:dev"],
                    text=f"单飞 作用域 重建 行 {i}",
                )
        _warm(A)
        entry = _entry_for(db)
        assert entry is not None
        orig_once = A._prewarm_once
        gate = threading.Event()

        def slow_once(scopes):
            gate.wait(2.0)
            return orig_once(scopes)

        monkeypatch.setattr(A, "_prewarm_once", slow_once)
        barrier = threading.Barrier(6)
        errs: list[BaseException] = []

        def requester(i: int) -> None:
            try:
                barrier.wait(5)
                A.start_prewarm(scopes=[([f"session:s{i}"], None), (["project:p0"], None)])
            except BaseException as exc:  # pragma: no cover
                errs.append(exc)

        ths = [threading.Thread(target=requester, args=(i,)) for i in range(6)]
        for t in ths:
            t.start()
        # let the single worker block on the gate, then sample active workers
        for _ in range(50):
            st = _stats_for(db)
            if st.get("warm_workers_active") == 1:
                break
            _t.sleep(0.005)
        assert _stats_for(db).get("warm_workers_active") == 1
        gate.set()
        peak = 0
        for _ in range(100):
            peak = max(peak, int(_stats_for(db).get("warm_workers_active", 0)))
            if not A._warming:
                break
            _t.sleep(0.005)
        for t in ths:
            t.join(10)
        assert not errs, errs
        assert peak <= 1
        assert A.wait_warm(timeout=20)
        state = entry.current
        assert state is not None
        for i in range(6):
            assert (("session:s" + str(i),), None) in state.scopes
        st_final = _stats_for(db)
        assert st_final["build_count"] == 1
        assert st_final["warm_workers_active"] == 0
        assert st_final["warm_workers_spawned"] >= 1
    finally:
        A.close()
