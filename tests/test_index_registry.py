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
        assert st["warm_threads"] == 1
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
        captured: list[tuple[IndexState, list[str]]] = []
        errors: list[BaseException] = []
        stop = threading.Event()
        orig_sr = B._search_run

        def spy(*args, **kwargs):
            st = getattr(B._tls, "read_state", None)
            res = orig_sr(*args, **kwargs)
            if st is not None:
                captured.append((st, [e.memory_id for e in res.evidence]))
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
        epochs = [st.epoch for st, _ids in captured]
        assert epochs == sorted(epochs)  # published epochs never go backwards
        nonempty = 0
        for st, ids in captured:
            assert isinstance(st, IndexState)
            for mid in ids:
                # every returned evidence id belongs to the ONE captured
                # immutable state snapshot (no torn dict / epoch mixture)
                assert mid in st.rows
            if ids:
                nonempty += 1
        assert nonempty > 0
        assert epochs[-1] >= epochs[0]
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
