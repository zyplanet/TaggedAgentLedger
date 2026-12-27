"""batch4 contract 1 tests: overlay layer chain + background merge (IndexRegistry).

Covers the designer §3 invariants / §5 acceptance matrix in-repo:
  * layer ids pairwise disjoint, overlay_ids == union, overlay_ids ∩ removed_ids == ∅;
  * published OverlayLayer.index objects are never mutated (stats frozen);
  * epoch is publish-only (merge/overlay publish +1), build_count only on a
    fresh base build (never on merge / overlay publish);
  * scoring parity: 9 single-doc layers + union-stat views == one overlay
    rebuilt over the union (scores bit-for-bit, ids equal up to score ties);
  * background merge converges (2*|L[i+1]| < |L[i]| after settling), keeps
    concurrent writes' rows searchable, never publishes after cancel;
  * compaction race: a write published while compaction builds is not lost
    (compaction discards its result instead of overwriting the new epoch);
  * soft perf: 400-row store, 50 x 8000-char raw_turn adds -> p50 <= 50 ms,
    p95 <= 150 ms (recorded).
"""

from __future__ import annotations

import math
import threading
import time

import pytest

from core import lifecycle, retrieval
from core.index_registry import CombinedIndex, OverlayLayer, registry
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


def _mk_store(tmp_path, name: str, n: int = 160):
    db = tmp_path / name
    st = LedgerStore(db, force_branch="bigram")
    with st.batch():
        for i in range(n):
            st.add(kind="fact", tags=["project:p"], text=f"层链 不变量 初始 行 {i}")
    return db, st


def _check_invariants(st) -> None:
    seen: set[str] = set()
    for layer in st.layers:
        assert layer.ids
        assert not (layer.ids & seen), "layer ids must be pairwise disjoint"
        assert layer.ids == frozenset(layer.index._order), "layer ids must match its BM25 docs"
        seen |= layer.ids
    assert st.overlay_ids == frozenset(seen)
    assert not (st.overlay_ids & st.removed_ids)
    assert all(mid in st.rows for mid in st.overlay_ids)


def test_mixed_writes_keep_layer_invariants_and_frozen_layers(tmp_path):
    db, A = _mk_store(tmp_path, "mix.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        assert entry is not None
        watched: dict[int, tuple] = {}

        def watch() -> None:
            for layer in entry.current.layers:
                idx = layer.index
                if id(idx) not in watched:
                    watched[id(idx)] = (idx, idx._n, idx._avgdl, dict(idx._df), list(idx._lens))

        watch()
        bc0 = int(_stats_for(db)["build_count"])
        ep0 = entry.epoch

        # add (hint path): one new single-doc layer
        a1 = A.add(kind="fact", tags=["project:p"], text="层链 新增 甲 文档")
        watch()
        _check_invariants(entry.current)
        assert a1.id in entry.current.overlay_ids
        assert entry.current.layers[-1].ids == frozenset({a1.id})

        # change via supersede (meta-diff path)
        old = A.add(kind="fact", tags=["project:p"], text="替换 旧 文档 内容")
        new = A.add(kind="fact", tags=["project:p"], text="替换 新 文档 内容")
        assert lifecycle.supersede(A, old.id, new.id)
        watch()
        _check_invariants(entry.current)

        # delete (hint path, removed ids)
        d = A.add(kind="fact", tags=["project:p"], text="待删 文档 内容")
        assert lifecycle.delete(A, d.id)
        watch()
        _check_invariants(entry.current)
        assert d.id in entry.current.removed_ids and d.id not in entry.current.overlay_ids

        # a new-scope query publishes a scope-only state and must keep the chain
        layers_before = entry.current.layers
        A.search("层链 新增 甲", tags=["project:other"], limit=2, deadline_ms=0, entry_budget_ms=0)
        assert entry.current.layers == layers_before
        assert all(a is b for a, b in zip(entry.current.layers, layers_before))

        # frozen layers: no watched index had its corpus stats touched
        for idx, n, avgdl, df, lens in watched.values():
            assert idx._n == n and idx._avgdl == avgdl
            assert dict(idx._df) == df and idx._lens == lens

        # epoch publish-only, build_count only on a full base build
        assert entry.epoch > ep0 and entry.current.epoch == entry.epoch
        assert int(_stats_for(db)["build_count"]) == bc0
        # removed row invisible, new row visible
        hit = [e.memory_id for e in
               A.search("待删 文档", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0).evidence]
        assert d.id not in hit
        hit2 = [e.memory_id for e in
                A.search("替换 新 文档", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0).evidence]
        assert new.id in hit2
        st = _stats_for(db)
        for key in ("layers", "overlay_ids", "removed_ids", "merges", "compactions"):
            assert key in st, key
        assert st["layers"] == len(entry.current.layers)
        assert st["overlay_ids"] == len(entry.current.overlay_ids)
    finally:
        A.close()


def _score_groups(res):
    """Group consecutive equal scores so tie reordering (different _order) is allowed."""
    out: list[tuple[float, set[str]]] = []
    for doc_id, score in res:
        if out and out[-1][0] == score:
            out[-1][1].add(doc_id)
        else:
            out.append((score, {doc_id}))
    return [(score, frozenset(ids)) for score, ids in out]


def test_layer_chain_scores_bit_for_bit_like_single_overlay(tmp_path):
    db, A = _mk_store(tmp_path, "equiv.db")
    try:
        A.OVERLAY_MAX_LAYERS = 100  # keep every add as its own single-doc layer
        _warm(A)
        entry = _entry_for(db)
        added: list[str] = []
        for k in range(9):
            text = (
                f"alpha beta gamma delta epsilon zeta eta theta unique{k} marker{k} "
                + ("quantum ledger publish recall token " * 12)
            )
            m = A.add(kind="fact", tags=["project:p"], text=text)
            added.append(m.id)
        st = entry.current
        assert len(st.layers) == 9
        assert all(len(layer.ids) == 1 for layer in st.layers)
        assert st.overlay_ids == frozenset(added)

        rebuilt = retrieval.build_index(
            [(mid, st.tokens[mid]) for mid in sorted(st.overlay_ids)],
            force_branch="bigram",
        )
        manual = CombinedIndex(
            base=st.base,
            layers=(OverlayLayer(ids=st.overlay_ids, index=rebuilt, epoch=0),),
            overlay_ids=st.overlay_ids,
            removed_ids=st.removed_ids,
        )
        queries = [
            "alpha beta gamma delta epsilon zeta",           # >= proximity_min_terms ascii terms
            "quantum ledger publish recall token",
            "alpha beta gamma delta epsilon zeta eta theta unique4 marker4",
            "unique7 marker7",
            "层链 不变量 初始 行",                            # base-only query
        ]
        for q in queries:
            got = st.index.search(q, top_k=9)
            want = manual.search(q, top_k=9)
            assert [s for _, s in got] == [s for _, s in want], q
            assert _score_groups(got) == _score_groups(want), q
        # strict-order probe on a unique token
        top = st.index.search("unique4 marker4", top_k=3)
        assert top and top[0][0] == added[4]
    finally:
        A.close()


def test_layer_merge_converges_with_concurrent_writes(tmp_path):
    db, A = _mk_store(tmp_path, "merge.db")
    B = LedgerStore(db, force_branch="bigram")
    try:
        _warm(A)
        entry = _entry_for(db)
        assert entry is not None
        bc0 = int(_stats_for(db)["build_count"])
        ep0 = entry.epoch
        added: list[str] = []
        errs: list[BaseException] = []

        def writer() -> None:
            try:
                for k in range(15):
                    m = B.add(kind="fact", tags=["project:p"],
                              text=f"归并 独有 并发{k} 标记 词条")
                    added.append(m.id)
            except BaseException as exc:  # pragma: no cover
                errs.append(exc)

        th = threading.Thread(target=writer)
        th.start()
        for k in range(15):
            m = A.add(kind="fact", tags=["project:p"], text=f"归并 独有 主{k} 标记 词条")
            added.append(m.id)
        th.join(30)
        assert not errs, errs

        deadline = time.time() + 20
        while time.time() < deadline and entry.merging:
            time.sleep(0.01)
        # one deterministic synchronous pass settles the chain (no eligible pair left)
        entry.merging = True
        A._merge_entry(entry)
        st = entry.current
        for cur, nxt in zip(st.layers, st.layers[1:]):
            assert 2 * len(nxt.ids) < len(cur.ids)
        assert len(st.layers) <= int(math.log2(len(st.overlay_ids))) + 1
        _check_invariants(st)

        assert entry.merges > 0
        assert int(_stats_for(db)["build_count"]) == bc0  # merges never bump build_count
        assert st.epoch == entry.epoch and entry.epoch > ep0
        # no row lost under concurrent writes
        assert set(added) <= set(st.overlay_ids)
        for mid in added[:3] + added[-3:]:
            assert mid in st.rows
        res = A.search("归并 独有 主7 标记", tags=None, limit=8, deadline_ms=0, entry_budget_ms=0)
        assert any(e.memory_id in set(added) for e in res.evidence)
        final = _stats_for(db)
        assert final["layers"] == len(st.layers) and final["overlay_ids"] == len(st.overlay_ids)
        assert final["merges"] >= entry.merges
    finally:
        A.close()
        B.close()


def test_merge_never_publishes_after_cancel(tmp_path):
    db, A = _mk_store(tmp_path, "mc.db")
    try:
        A.OVERLAY_MAX_LAYERS = 100
        _warm(A)
        entry = _entry_for(db)
        for k in range(10):
            A.add(kind="fact", tags=["project:p"], text=f"取消 归并 文档 {k}")
        st = entry.current
        assert len(st.layers) == 10
        ep = entry.epoch

        entry.merging = True
        entry.cancel.set()
        A._merge_entry(entry)
        assert entry.epoch == ep and entry.current is st and entry.merges == 0
        assert not entry.merging

        # clearing cancel lets the same worker converge and publish
        entry.cancel.clear()
        entry.merging = True
        A._merge_entry(entry)
        assert entry.epoch > ep and entry.merges > 0
        _check_invariants(entry.current)
        assert entry.current.epoch == entry.epoch
    finally:
        A.close()


def test_compaction_discards_when_write_landed_meanwhile(tmp_path, monkeypatch):
    """§2.5: compaction must not overwrite a newer publish with its stale base."""
    db, A = _mk_store(tmp_path, "compact.db")
    B = LedgerStore(db, force_branch="bigram")
    try:
        _warm(A)
        entry = _entry_for(db)
        assert entry is not None
        # force the compaction threshold on this store only
        A.OVERLAY_COMPACT_MIN = 0
        A.OVERLAY_COMPACT_FRAC = 0.0
        injected: dict[str, object] = {}
        orig = LedgerStore._full_state_from_db

        def slow_full(self, new_order, new_meta, build_ms_seed=0.0):
            if self is not A and not injected.get("done"):
                injected["done"] = True
                m = B.add(kind="fact", tags=["project:p"], text="量子香蕉 竞态 新行 词条")
                injected["id"] = m.id
                time.sleep(0.05)
            return orig(self, new_order, new_meta, build_ms_seed)

        monkeypatch.setattr(LedgerStore, "_full_state_from_db", slow_full)
        A.add(kind="fact", tags=["project:p"], text="触发 压缩 的 写 行")
        deadline = time.time() + 15
        while time.time() < deadline and entry.compacting:
            time.sleep(0.01)
        assert injected.get("done"), "compaction worker did not run"
        st = entry.current
        new_id = str(injected["id"])
        assert new_id in st.rows, "row published during compaction build was lost"
        assert new_id in st.overlay_ids
        assert st.kind != "full" and entry.compactions == 0
        hit = [e.memory_id for e in
               A.search("量子香蕉 竞态", tags=None, limit=5, deadline_ms=0, entry_budget_ms=0).evidence]
        assert new_id in hit
    finally:
        A.close()
        B.close()


def test_overlay_long_add_publish_soft_perf(tmp_path):
    """soft perf (§5): 400-row store, 50 x 8000-char raw_turn adds."""
    db = tmp_path / "perf.db"
    A = LedgerStore(db, force_branch="bigram")
    try:
        with A.batch():
            for i in range(400):
                A.add(kind="fact", tags=["project:p"], text=f"性能 基线 记忆 行 {i} 部署 脚本 日志")
        _warm(A)
        long_text = ("我们这边昨天把服务的部署脚本改了一下结果今天早上发现日志里出现了很多超时报警 " * 200)[:8000]
        samples: list[float] = []
        for k in range(50):
            t0 = time.perf_counter()
            A.add(kind="raw_turn", tags=["session:s1", "project:p"],
                  text=long_text + f" {k}", session_id="s1")
            samples.append((time.perf_counter() - t0) * 1000.0)
        ordered = sorted(samples)
        p50 = ordered[len(ordered) // 2]
        p95 = ordered[int(round(0.95 * (len(ordered) - 1)))]
        print(f"overlay_long_add_publish p50={p50:.1f}ms p95={p95:.1f}ms max={max(samples):.1f}ms")
        assert p50 <= 50.0, f"p50 {p50:.1f} ms"
        assert p95 <= 150.0, f"p95 {p95:.1f} ms"
    finally:
        A.close()
