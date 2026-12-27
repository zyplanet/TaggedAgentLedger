"""batch4 contract 1 tests: overlay layer chain + background merge (IndexRegistry).

Covers the designer contract §3 / §5 matrix + the shadow/merge addendum:
  * layer ids pairwise disjoint, overlay_ids == union, overlay_ids ∩ removed_ids == ∅;
  * ACTIVE stats: layer.ids ⊆ set(layer.index._order), layer.shadowed == set(index._order) - ids,
    layer.df/total_len and the union n/df/avgdl equal a recompute from state.tokens;
  * published OverlayLayer.index objects are never mutated (stats frozen);
  * epoch is publish-only; build_count only on a fresh base build;
  * scoring parity: chain == one overlay rebuilt over the union (scores bit-for-bit,
    ids equal up to score ties) incl. coverage_fields / expanded_query_terms and a
    >=5-ascii-word proximity query; shadowed multi-doc layers included;
  * merge predicate mergeable(layers) is the single trigger/exit/re-arm condition:
    merging==False => ∀i 2*|L[i+1]| < |L[i]|, converged long chains do not spin;
  * background merge keeps concurrent writes' rows searchable, never publishes after cancel;
  * compaction race: a write published while compaction builds is not lost;
  * soft perf: 400-row store, 50 x 8000-char raw_turn adds -> p50 <= 50 ms, p95 <= 150 ms;
    plus one "change inside a multi-doc layer" publish timing (recorded).
"""

from __future__ import annotations

import copy
import math
import threading
import time
from collections import Counter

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


PROX_HEAD = "alpha beta gamma delta epsilon zeta theta eta iota kappa lambda mu"
PROX_FILL = "padding fillerword document body " * 30  # 120 tokens


def _prox_text(tag: str) -> str:
    """English long doc (>=120 tokens) carrying >=5 distinct ascii query terms
    so the vendor proximity path (floor = proximity_window * 3) really fires."""
    return f"{PROX_HEAD} {PROX_FILL} {tag}"


def _settle(entry, timeout: float = 15.0) -> None:
    """Wait until no merge worker is running (two consecutive idle checks)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not entry.merging:
            time.sleep(0.01)
            if not entry.merging:
                return
        time.sleep(0.005)
    raise AssertionError("merge worker did not settle")


def _df_of(st, ids):
    """Expected normalized doc frequency of ``ids`` recomputed from state.tokens."""
    df: Counter = Counter()
    for mid in ids:
        for term in {st.index.normalize(t) for t in st.tokens[mid]}:
            df[term] += 1
    return df


def _check_invariants(st, *, settled: bool = False) -> None:
    seen: set[str] = set()
    for layer in st.layers:
        idx_order = set(layer.index._order)
        assert layer.ids and layer.ids <= idx_order
        assert not (layer.ids & seen), "layer ids must be pairwise disjoint"
        assert layer.shadowed == idx_order - layer.ids
        assert layer.total_len == sum(len(st.tokens[m]) for m in layer.ids)
        assert layer.df == _df_of(st, layer.ids)
        seen |= layer.ids
    assert st.overlay_ids == frozenset(seen)
    assert not (st.overlay_ids & st.removed_ids)
    assert all(mid in st.rows for mid in st.overlay_ids)
    union_df: Counter = Counter()
    total = 0
    for layer in st.layers:
        union_df.update(layer.df)
        total += layer.total_len
    assert union_df == _df_of(st, st.overlay_ids)
    assert total == sum(len(st.tokens[m]) for m in st.overlay_ids)
    if settled:
        for cur, nxt in zip(st.layers, st.layers[1:]):
            assert 2 * len(nxt.ids) < len(cur.ids), "mergeable pair left while settled"
        if st.overlay_ids:
            assert len(st.layers) <= int(math.log2(len(st.overlay_ids))) + 1
        # F4: no layer may be shadowed past what the union padding can absorb
        union_n = len(st.overlay_ids)
        assert all(len(layer.shadowed) <= union_n - len(layer.ids) for layer in st.layers)
        for view in getattr(st.index, "_layer_views", []):
            if view._seqs:
                assert len(view._seqs) == view._n


def _score_groups(res):
    """Group consecutive equal scores so tie reordering (different _order) is allowed."""
    out: list[tuple[float, set[str]]] = []
    for doc_id, score in res:
        if out and out[-1][0] == score:
            out[-1][1].add(doc_id)
        else:
            out.append((score, {doc_id}))
    return [(score, frozenset(ids)) for score, ids in out]


def _assert_parity(st, queries, doc_ids=()) -> None:
    """chain CombinedIndex == one overlay rebuilt over the same overlay_ids."""
    rebuilt = retrieval.build_index(
        [(mid, st.tokens[mid]) for mid in sorted(st.overlay_ids)], force_branch="bigram"
    )
    manual = CombinedIndex(
        base=st.base,
        layers=(OverlayLayer.fresh(st.overlay_ids, rebuilt, 0),),
        overlay_ids=st.overlay_ids,
        removed_ids=st.removed_ids,
    )
    for q in queries:
        got = st.index.search(q, top_k=12)
        want = manual.search(q, top_k=12)
        assert [s for _, s in got] == [s for _, s in want], q
        assert _score_groups(got) == _score_groups(want), q
        assert retrieval.expanded_query_terms(st.index, q) == retrieval.expanded_query_terms(manual, q), q
        for mid in doc_ids:
            assert retrieval.coverage_fields(st.index, mid, q) == retrieval.coverage_fields(manual, mid, q), (q, mid)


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

        _settle(entry)
        _check_invariants(entry.current, settled=True)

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


def test_layer_chain_scores_bit_for_bit_like_single_overlay(tmp_path, monkeypatch):
    db, A = _mk_store(tmp_path, "equiv.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        monkeypatch.setattr(A, "_maybe_start_background", lambda *a, **k: None)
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
        assert all(len(layer.ids) == 1 and not layer.shadowed for layer in st.layers)
        assert st.overlay_ids == frozenset(added)
        _check_invariants(st)
        queries = [
            "alpha beta gamma delta epsilon zeta",           # >= proximity_min_terms ascii terms
            "quantum ledger publish recall token",
            "alpha beta gamma delta epsilon zeta eta theta unique4 marker4",
            "unique7 marker7",
            "层链 不变量 初始 行",                            # base-only query
        ]
        _assert_parity(st, queries, doc_ids=[added[0], added[4]])
        top = st.index.search("unique4 marker4", top_k=3)
        assert top and top[0][0] == added[4]
    finally:
        A.close()


def test_partial_shadow_layer_matches_single_overlay(tmp_path, monkeypatch):
    """Addendum regression 1: supersede/delete inside a multi-doc layer."""
    db, A = _mk_store(tmp_path, "shadow.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        monkeypatch.setattr(A, "_maybe_start_background", lambda *a, **k: None)
        docs = [
            A.add(kind="fact", tags=["project:p"],
                  text=f"蓝鲸 条目 深潜 记录 {k} alpha beta gamma delta epsilon zeta")
            for k in range(6)
        ]
        # force the merge worker to collapse the 6 single-doc layers into one 6-doc layer
        entry.merging = True
        A._merge_entry(entry)
        st = entry.current
        assert len(st.layers) == 1 and len(st.layers[0].ids) == 6 and not st.layers[0].shadowed
        _check_invariants(st, settled=True)
        multi_ids = sorted(st.layers[0].ids)
        victim, keep_a = multi_ids[0], multi_ids[1]

        # --- partial shadow via supersede inside the multi-doc layer -------------
        repl = A.add(kind="fact", tags=["project:p"], text="蓝鲸 条目 深潜 修订 版 新 内容")
        t0 = time.perf_counter()
        assert lifecycle.supersede(A, victim, repl.id)
        shadow_publish_ms = (time.perf_counter() - t0) * 1000.0
        print(f"shadow_publish_ms (supersede in multi-doc layer)={shadow_publish_ms:.1f}ms")
        st = entry.current
        _check_invariants(st)
        multi = next(l for l in st.layers if len(l.index._order) > len(l.ids))
        assert victim not in multi.ids and victim in multi.shadowed
        assert multi.shadowed == set(multi.index._order) - multi.ids
        assert not multi.index._df is multi.df  # active stats are a copy, not the index's own
        assert victim in st.overlay_ids and keep_a in st.overlay_ids
        _assert_parity(
            st,
            ["蓝鲸 条目", "蓝鲸 条目 深潜 记录", "alpha beta gamma delta epsilon zeta",
             "alpha beta gamma delta epsilon zeta eta theta 深潜", "修订 版 新 内容"],
            doc_ids=[keep_a, victim, repl.id],
        )

        # --- a second shadow on the same layer, then delete one shadowed-layer row
        victim2 = multi_ids[2]
        repl2 = A.add(kind="fact", tags=["project:p"], text="蓝鲸 条目 第二 次 修订 内容")
        assert lifecycle.supersede(A, victim2, repl2.id)
        assert lifecycle.delete(A, multi_ids[3])
        st = entry.current
        _check_invariants(st)
        assert {victim, victim2, multi_ids[3]} <= set(
            next(l for l in st.layers if len(l.index._order) > len(l.ids)).shadowed
        )
        assert multi_ids[3] in st.removed_ids and multi_ids[3] not in st.overlay_ids
        _assert_parity(
            st,
            ["蓝鲸 条目 深潜", "alpha beta gamma delta epsilon zeta", "第二 次 修订"],
            doc_ids=[keep_a, victim, victim2, repl.id, repl2.id],
        )

        # --- merge reclaims garbage: merged layer has no shadowed docs ----------
        entry.merging = True
        A._merge_entry(entry)
        st = entry.current
        assert st.layers and all(not l.shadowed for l in st.layers)
        assert all(set(l.index._order) == set(l.ids) for l in st.layers)
        _check_invariants(st, settled=True)
        _assert_parity(st, ["蓝鲸 条目 深潜", "alpha beta gamma delta epsilon zeta"],
                       doc_ids=[keep_a, repl.id])

        # --- re-add after delete: removed id leaves removed_ids, new doc joins ---
        back = A.add(kind="fact", tags=["project:p"], text="蓝鲸 条目 回填 新 文档")
        st = entry.current
        _check_invariants(st)
        assert back.id in st.overlay_ids
        assert multi_ids[3] not in st.overlay_ids
        _assert_parity(st, ["蓝鲸 条目 回填", "alpha beta gamma delta epsilon zeta"],
                       doc_ids=[back.id, keep_a])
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
        _settle(entry)
        st = entry.current
        _check_invariants(st, settled=True)  # includes ∀i 2|L[i+1]| < |L[i]| (unconditional)
        assert entry.merges > 0
        assert int(_stats_for(db)["build_count"]) == bc0  # merges never bump build_count
        assert st.epoch == entry.epoch and entry.epoch > ep0
        assert not A._mergeable(st.layers)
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


def test_single_add_chain_is_converged_when_not_merging(tmp_path):
    """30 single adds: merging==False => ∀i 2|L[i+1]| < |L[i]| (no >8-layer exception)."""
    db, A = _mk_store(tmp_path, "single.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        for k in range(30):
            A.add(kind="fact", tags=["project:p"], text=f"单条 归并 链路 文档 {k}")
            _settle(entry)
            _check_invariants(entry.current, settled=True)
        st = entry.current
        assert not entry.merging and not A._mergeable(st.layers)
        assert len(st.overlay_ids) >= 30
    finally:
        A.close()


def test_merge_never_publishes_after_cancel(tmp_path, monkeypatch):
    db, A = _mk_store(tmp_path, "mc.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        monkeypatch.setattr(A, "_maybe_start_background", lambda *a, **k: None)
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
        _check_invariants(entry.current, settled=True)
        assert entry.current.epoch == entry.epoch
    finally:
        A.close()


def test_merge_predicate_no_spin_on_converged_long_chain(tmp_path, monkeypatch):
    """Addendum regression 2: converged >8-layer chain never re-arms / spins."""
    db, A = _mk_store(tmp_path, "spin.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        A.OVERLAY_COMPACT_MIN = 10**9  # isolate merge from compaction for the crafted chain
        sizes = [511, 255, 127, 63, 31, 15, 7, 3, 1]  # strictly super-increasing
        layers = []
        tokens: dict[str, list[str]] = {}
        for li, size in enumerate(sizes):
            ids = [f"d{li}_{k}" for k in range(size)]
            for mid in ids:
                tokens[mid] = ["词条", f"t{mid}"]
            built = retrieval.build_index([(mid, tokens[mid]) for mid in ids], force_branch="bigram")
            layers.append(OverlayLayer.fresh(ids, built, 1))
        row_order = [mid for layer in layers for mid in sorted(layer.ids)]
        overlay_ids = frozenset(row_order)
        index = CombinedIndex(base=entry.current.base, layers=tuple(layers),
                              overlay_ids=overlay_ids, removed_ids=frozenset())
        with entry.build_lock:
            A._publish_locked(
                rows={mid: None for mid in row_order}, tokens=tokens, snapshot={},
                row_order=row_order, index=index, base=entry.current.base,
                layers=tuple(layers), overlay_ids=overlay_ids, removed_ids=frozenset(),
                scopes={}, scope_order=(), kind="overlay",
            )
        st = entry.current
        assert len(st.layers) == 9 and not A._mergeable(st.layers)

        calls = {"n": 0}
        orig_merge = A._merge_entry

        def counting(e):
            calls["n"] += 1
            return orig_merge(e)

        monkeypatch.setattr(A, "_merge_entry", counting)
        # a converged chain must not be triggered at all
        A._maybe_start_background(entry, st, row_order)
        assert not entry.merging
        time.sleep(0.3)
        assert calls["n"] == 0 and not entry.merging

        # one new single-doc layer makes the newest pair mergeable -> exactly one
        # worker run; once converged it must stop and stay stopped for >1 s
        new_id = "fresh_doc_1"
        tokens[new_id] = ["词条", "fresh"]
        built1 = retrieval.build_index([(new_id, tokens[new_id])], force_branch="bigram")
        layers2 = tuple(layers) + (OverlayLayer.fresh([new_id], built1, 2),)
        row_order2 = row_order + [new_id]
        overlay_ids2 = overlay_ids | {new_id}
        index2 = CombinedIndex(base=entry.current.base, layers=layers2,
                               overlay_ids=overlay_ids2, removed_ids=frozenset())
        with entry.build_lock:
            A._publish_locked(
                rows={mid: None for mid in row_order2}, tokens=tokens, snapshot={},
                row_order=row_order2, index=index2, base=entry.current.base,
                layers=layers2, overlay_ids=overlay_ids2, removed_ids=frozenset(),
                scopes={}, scope_order=(), kind="overlay",
            )
            A._maybe_start_background(entry, entry.current, row_order2)
        _settle(entry, timeout=30)
        snapshot_calls = calls["n"]
        assert 1 <= snapshot_calls <= 2, calls
        time.sleep(1.0)
        assert calls["n"] == snapshot_calls, "merge worker re-armed on a converged chain"
        st2 = entry.current
        assert not entry.merging and not A._mergeable(st2.layers)
        # the cascading merge collapses to one layer; new doc is present
        assert new_id in st2.overlay_ids
        assert len(st2.layers) == 1 and st2.layers[0].shadowed == frozenset()
        for cur, nxt in zip(st2.layers, st2.layers[1:]):
            assert 2 * len(nxt.ids) < len(cur.ids)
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
        _settle(entry)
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


# -- F4 addendum: heavily shadowed layers rebuild in the background -----------


def test_heavy_shadow_rebuild_restores_proximity_parity(tmp_path):
    """12 long English docs in one layer, delete 10: after settling the layer is
    rebuilt (ids=2, shadowed=0) and a >=5-ascii-word proximity query equals a
    single rebuilt overlay bit-for-bit (the F4 bug passed plain BM25 only)."""
    db, A = _mk_store(tmp_path, "rebuild.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        bc0 = int(_stats_for(db)["build_count"])
        ep0 = entry.epoch
        # build ONE 12-doc layer: add 12 single-doc layers with the background
        # trigger muted, then let the worker collapse them (12x1 -> ... -> 12)
        A._maybe_start_background = lambda *a, **k: None
        ids = [A.add(kind="fact", tags=["project:p"], text=_prox_text(f"doc{k}")).id
               for k in range(12)]
        entry.merging = True
        A._merge_entry(entry)
        del A._maybe_start_background  # re-enable the publish trigger
        st = entry.current
        assert len(st.layers) == 1 and len(st.layers[0].ids) == 12 and not st.layers[0].shadowed
        pos = st.layers[0].index._order
        assert all(st.layers[0].index._lens[pos[mid]] >= 120 for mid in ids)

        for mid in ids[:10]:  # keep ids[10], ids[11] -> union_n=2 < 12
            assert lifecycle.delete(A, mid)
        _settle(entry, timeout=20)
        st = entry.current
        assert entry.rebuilds >= 1
        layer = st.layers[0]
        assert len(st.layers) == 1
        assert len(layer.ids) == 2 and layer.shadowed == frozenset()
        assert set(layer.index._order) == set(layer.ids)
        _check_invariants(st, settled=True)
        assert int(_stats_for(db)["build_count"]) == bc0
        assert entry.epoch > ep0 and st.epoch == entry.epoch

        q = "alpha beta gamma delta epsilon"
        view = st.index._layer_views[0]
        assert len(view._seqs) == view._n == 2
        _assert_parity(st, [q, "padding fillerword document body", "zeta theta eta"],
                       doc_ids=[ids[10], ids[11]])
        # proximity really applies after the rebuild: same layer without _seqs
        # (plain BM25) scores strictly lower, the rebuilt single overlay equals
        plain = copy.copy(view)
        plain._seqs = []
        plain_scores = dict(plain.search(q, top_k=2))
        rebuilt = retrieval.build_index(
            [(m, st.tokens[m]) for m in sorted(st.overlay_ids)], force_branch="bigram"
        )
        manual = CombinedIndex(
            base=st.base,
            layers=(OverlayLayer.fresh(st.overlay_ids, rebuilt, 0),),
            overlay_ids=st.overlay_ids, removed_ids=st.removed_ids,
        )
        manual_scores = dict(manual.search(q, top_k=2))
        assert {m: plain_scores.get(m, 0.0) for m in manual_scores} != manual_scores or any(
            manual_scores[m] > plain_scores.get(m, 0.0) + 1e-6 for m in manual_scores
        )
        assert any(manual_scores[m] > plain_scores.get(m, 0.0) + 1e-6 for m in manual_scores)
    finally:
        A.close()


def test_shadow_under_threshold_keeps_fast_path_parity(tmp_path):
    """Garbage below the threshold (union padding still reaches view._n):
    predicate false -> no rebuild, and parity (proximity on) already holds."""
    db, A = _mk_store(tmp_path, "below.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        A._maybe_start_background = lambda *a, **k: None
        big = [A.add(kind="fact", tags=["project:p"], text=_prox_text(f"big{k}")).id
               for k in range(12)]
        entry.merging = True
        A._merge_entry(entry)  # 12x1 -> one 12-doc layer
        del A._maybe_start_background
        assert len(entry.current.layers) == 1 and len(entry.current.layers[0].ids) == 12
        small = [A.add(kind="fact", tags=["project:p"], text=_prox_text(f"sml{k}")).id
                 for k in range(2)]
        _settle(entry)
        st = entry.current
        assert [len(l.ids) for l in st.layers] == [12, 2]
        rb0 = entry.rebuilds

        for mid in big[10:]:
            assert lifecycle.delete(A, mid)
        _settle(entry)
        st = entry.current
        assert entry.rebuilds == rb0           # predicate false -> no rebuild
        assert not A._needs_rebuild(st.layers)
        big_layer = max(st.layers, key=lambda l: len(l.index._order))
        assert len(big_layer.ids) == 10 and len(big_layer.shadowed) == 2
        assert len(big_layer.index._order) == 12
        # boundary: union_n == the layer's own doc count -> padding still fits
        assert len(st.overlay_ids) == len(big_layer.index._order) == 12
        for view in st.index._layer_views:
            assert len(view._seqs) == view._n
        _check_invariants(st, settled=True)

        q = "alpha beta gamma delta epsilon"
        _assert_parity(st, [q, "padding fillerword document body"], doc_ids=[big[0], small[0]])
        # and proximity is really on in that padded fast-path view
        view = next(v for layer, v in zip(st.layers, st.index._layer_views) if layer is big_layer)
        plain = copy.copy(view)
        plain._seqs = []
        chain_scores = dict(st.index.search(q, top_k=12))
        plain_scores = dict(plain.search(q, top_k=12))
        assert any(chain_scores[m] > plain_scores[m] + 1e-6 for m in plain_scores)
    finally:
        A.close()


def test_rebuild_never_publishes_after_cancel(tmp_path, monkeypatch):
    db, A = _mk_store(tmp_path, "rbc.db")
    try:
        _warm(A)
        entry = _entry_for(db)
        monkeypatch.setattr(A, "_maybe_start_background", lambda *a, **k: None)
        ids = [A.add(kind="fact", tags=["project:p"], text=_prox_text(f"c{k}")).id
               for k in range(12)]
        entry.merging = True
        A._merge_entry(entry)  # 12x1 -> one 12-doc layer (trigger stays muted)
        assert len(entry.current.layers) == 1 and len(entry.current.layers[0].ids) == 12
        merges0 = entry.merges
        for mid in ids[:10]:
            assert lifecycle.delete(A, mid)
        st = entry.current
        assert len(st.layers) == 1 and A._needs_rebuild(st.layers)
        assert not A._mergeable(st.layers)
        ep = entry.epoch

        entry.merging = True
        entry.cancel.set()
        A._merge_entry(entry)
        assert entry.epoch == ep and entry.current is st
        assert entry.rebuilds == 0 and entry.merges == merges0 and not entry.merging

        entry.cancel.clear()
        entry.merging = True
        A._merge_entry(entry)
        assert entry.rebuilds == 1 and entry.merges == merges0
        assert entry.epoch > ep and entry.current.epoch == entry.epoch
        st2 = entry.current
        assert len(st2.layers) == 1 and len(st2.layers[0].ids) == 2
        assert st2.layers[0].shadowed == frozenset()
        _check_invariants(st2, settled=True)
        assert _stats_for(db)["rebuilds"] == 1
    finally:
        A.close()
