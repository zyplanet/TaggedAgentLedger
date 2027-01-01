"""Process-wide shared index registry (batch3b + batch4 contract 1).

Contract (designer §2/§3/§4/§6):
  * key = ``(realpath(db_path), tokenizer_branch)`` — never ``data_version``;
  * one ``Entry`` per key owns a **frozen published ``IndexState``**; readers
    capture the state reference once (lock-free) and score only from it;
  * writes never mutate a published base/layer/scope index: ``mark_dirty``
    builds a new overlay layer for the touched docs only (or a fresh base for
    small stores / branch switch) and publishes a new state under
    ``Entry.build_lock``; ``epoch`` counts published states only (publish-only,
    never dirty marks);
  * overlay is an immutable **layer chain** (old -> new, ids pairwise disjoint,
    ``overlay_ids`` = union): every layer is scored through a copy-on-view
    with the *union* corpus statistics, so a chain scores bit-for-bit like one
    overlay rebuilt over the whole union; whenever an adjacent pair is
    mergeable (``2*|newer| >= |older|``) a background worker merges it
    (``kind="merge"``, never bumps ``build_count``) until no pair is left, and
    a layer shadowed past what the union padding can absorb is rebuilt from its
    active ids (``kind="rebuild"``) so proximity stays active for every layer;
  * base is immutable: later additions/changes land in the layer chain (with
    ``overlay_ids`` / ``removed_ids``); scoring merges base + every layer;
    compaction rebuilds a new base in a background worker;
  * prewarm is single-flight per key; refcounted close: A closing never
    affects B; last release cancels warming (cancelled build never publishes)
    and drops the entry; a fresh attach restarts epoch at 1.
"""

from __future__ import annotations

import copy
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core import _backend


@dataclass(frozen=True)
class OverlayLayer:
    """One immutable overlay layer: the docs of a single publish delta.

    ``ids`` is the ACTIVE document set. ``index`` is the BM25 built when the
    layer was created and may be a superset of ``ids`` (docs later covered by
    a newer layer or deleted stay inside it as garbage until a merge/compaction
    rebuild); ``shadowed == set(index._order) - ids`` records them explicitly.
    ``total_len`` / ``df`` are the ACTIVE-doc statistics (initialised from the
    fresh index, decremented in O(layer vocab + hit tokens) when docs are
    shadowed) - scoring must never read the index's own ``_df/_lens`` again.
    """

    ids: frozenset
    index: Any  # BM25 (superset of ids allowed); own _df/_lens/_avgdl untouched
    epoch: int  # publish epoch that created it (diagnostic)
    shadowed: frozenset = frozenset()
    total_len: int = 0
    df: Any = None  # Counter: active-doc term -> doc frequency (normalized terms)

    @classmethod
    def fresh(cls, ids, index, epoch: int) -> "OverlayLayer":
        """New layer over a freshly built index: active set == index docs."""
        return cls(ids=frozenset(ids), index=index, epoch=epoch, shadowed=frozenset(),
                   total_len=int(index.total_len()), df=index.df_counter())

    def shadow(self, hit) -> "OverlayLayer | None":
        """Return a layer with ``hit`` removed from the active set (None when empty).

        ``hit`` empty -> the same object (merge identity checks rely on it).
        Otherwise a new layer sharing the same BM25 object: ``ids`` shrink,
        ``shadowed`` grows, and the active statistics are adjusted by just the
        hit docs (``df`` minus one per term key, ``total_len`` minus the doc
        length) - O(layer vocab + hit tokens), independent of overlay size.
        """
        hit = frozenset(hit) & self.ids
        if not hit:
            return self
        kept = self.ids - hit
        if not kept:
            return None
        df = self.df.copy()
        total_len = self.total_len
        # Per-doc facts through the index's table hooks: the same numbers as
        # `_order` / `_docs` / `_lens`, also for the Rust index adapter.
        for doc_id in hit:
            total_len -= int(self.index.doc_len(doc_id) or 0)
            counts = self.index.doc_term_counts(doc_id) or {}
            for term in counts:  # keys only: one doc counts once per term
                left = df.get(term, 0) - 1
                if left > 0:
                    df[term] = left
                else:
                    df.pop(term, None)
        return OverlayLayer(ids=frozenset(kept), index=self.index, epoch=self.epoch,
                            shadowed=self.shadowed | hit, total_len=total_len, df=df)


@dataclass(frozen=True)
class IndexState:
    """Immutable published state. Readers only ever see one of these."""

    epoch: int
    key: tuple[str, str]
    rows: Any
    tokens: Any
    snapshot: Any
    row_order: Any
    index: Any
    base: Any
    layers: tuple  # tuple[OverlayLayer, ...]: old -> new, ids pairwise disjoint
    overlay_ids: frozenset  # derived: union of layer.ids
    removed_ids: frozenset
    scopes: Any
    scope_order: Any
    built_at: float
    build_ms: float
    kind: str  # full | incremental | overlay | scope | merge | rebuild | pending


def _overlay_union_stats(layers: tuple) -> tuple[int, Counter, float]:
    """Overlay union corpus statistics, derived purely from the ACTIVE layers.

    n = sum(len(layer.ids)), df_union = sum(layer.df), avgdl = sum(total_len)/n.
    ``layer.index._df/_lens`` must never be read here (they include garbage).
    """
    n = sum(len(layer.ids) for layer in layers)
    df: Counter = Counter()
    total_len = 0
    for layer in layers:
        df.update(layer.df)
        total_len += layer.total_len
    avgdl = (total_len / n) if n else 0.0
    return n, df, avgdl


def _scored_view(index, *, n: int, df: Counter, avgdl: float):
    """Copy-on-view: only the corpus statistics are overridden on the copy.

    postings / docs / lens / seqs stay shared read-only with the published
    layer index; the original object is never touched. Every override of
    vendor-private fields lives here and nowhere else.

    The sequence padding keeps the vendor proximity path working
    (``vendor/brain4agent/tokenize.py:1153`` gates it on ``len(_seqs) == _n``):
    the view's ``_n`` is the overlay union size while its postings index the
    layer's own docs, so the layer-local sequences are padded (with empty
    tuples) to the VIEW's own ``_n`` without touching the source list;
    candidates only ever index real layer-local positions. When the union is
    smaller than the layer's own doc count (heavy shadow) the guard cannot be
    satisfied by padding and the vendor falls back to plain BM25.
    """
    view = copy.copy(index)
    view._n = n
    view._df = df
    view._avgdl = avgdl
    view._idf = {}
    view._fuzzy_vocab = None
    view._stats_stale = False
    if len(index._seqs) == index._n:
        view._seqs = list(index._seqs) + [()] * max(0, n - len(index._seqs))
    # A view overrides corpus statistics, so every cache derived from them must
    # not be inherited from the source index: the fuzzy candidate index (built
    # from `_df`) and the Rust scoring kernel (built from the source stats).
    # `_rs_view` tells core/_backend.py to build a kernel from this view's own
    # statistics on first use.
    if hasattr(index, "_materialize"):
        # Rust index adapter: materialize the layer's Python tables once on the
        # source (cached there) and hand them to the view, so the view never
        # needs the source kernel after `_rs_kernel` is cleared.
        view._ids = index._ids
        view._lens = index._lens
        view._postings = index._postings
        view._pair_postings = index._pair_postings
    view._ledger_fuzzy = None
    view._rs_kernel = None
    view._rs_view = True
    return view


class CombinedIndex:
    """Read-only view over an immutable base BM25 + immutable overlay layers.

    Implements the subset of the vendor BM25 interface the retrieval layer
    uses (``search``, ``normalize``, ``query_fn``, ``_expand``, ``_idf_of``,
    ``_order``, ``_docs``, ``_n``) without mutating any published side.
    Candidates from the overlay layers win over base for the same id;
    ``removed_ids`` are hidden. Every layer is scored through a copy-on-view
    carrying the overlay union corpus statistics, which is what makes the
    chain bit-for-bit equivalent to one overlay rebuilt over the union.
    """

    def __init__(self, base, layers=(), removed_ids=frozenset(), overlay_ids=frozenset(),
                 overlay_stats=None):
        self._base = base
        self._layers = tuple(layers)
        self._removed_ids = frozenset(removed_ids)
        derived_ids = frozenset().union(*(layer.ids for layer in self._layers)) if self._layers else frozenset()
        self._overlay_ids = derived_ids if self._layers else frozenset(overlay_ids)
        proto = base if base is not None else (self._layers[0].index if self._layers else None)
        if proto is None:
            raise ValueError("CombinedIndex needs a base or at least one overlay layer")
        self._layer_views: list = []
        if self._layers:
            if overlay_stats is not None:
                n, df, avgdl = overlay_stats
            else:
                n, df, avgdl = _overlay_union_stats(self._layers)
            self._layer_views = [
                _scored_view(layer.index, n=n, df=df, avgdl=avgdl) for layer in self._layers
            ]
        # merge id -> doc position so coverage_fields / expanded_query_terms
        # work on both base and overlay docs. Per-document term counts are not
        # materialized here (a 5000-row base would copy 1.2M counter entries per
        # publish): `doc_term_counts` delegates to the owning index on demand.
        order: dict[str, int] = {}
        owners: list = []
        if base is not None:
            for doc_id in base.doc_ids():
                if doc_id in self._removed_ids or doc_id in self._overlay_ids:
                    continue
                order[doc_id] = len(owners)
                owners.append(base)
        for layer in self._layers:
            ids = layer.ids  # active set only: shadowed garbage stays invisible
            for doc_id in layer.index.doc_ids():
                if doc_id not in ids or doc_id in self._removed_ids or doc_id in order:
                    continue
                order[doc_id] = len(owners)
                owners.append(layer.index)
        self._order = order
        self._owners = owners
        self._n = len(order)
        self._avgdl = getattr(proto, "_avgdl", 1.0) or 1.0
        self._ids = list(order.keys())
        self._postings = {}
        self._lens = []
        self._vocab = getattr(proto, "_idf", {}) if hasattr(proto, "_idf") else {}
        # expose vendor tunables through the prototype
        for attr in ("k1", "b", "phrase_bonus", "proximity_bonus", "proximity_min_terms", "fuzzy"):
            if hasattr(proto, attr):
                setattr(self, attr, getattr(proto, attr))

    def _src(self):
        return self._base if self._base is not None else self._layer_views[0]

    def doc_term_counts(self, doc_id: str):
        """Owner-delegated per-document term counts (table hook)."""
        pos = self._order.get(doc_id)
        if pos is None:
            return None
        return self._owners[pos].doc_term_counts(doc_id)

    def doc_len(self, doc_id: str):
        pos = self._order.get(doc_id)
        if pos is None:
            return None
        return self._owners[pos].doc_len(doc_id)

    def doc_ids(self) -> list[str]:
        return list(self._ids)

    def __len__(self) -> int:
        return len(self._order)

    def normalize(self, term: str) -> str:
        return self._src().normalize(term)

    def query_fn(self, query: str):
        return self._src().query_fn(query)

    def _expand(self, terms):
        base = self._base
        out = list(base._expand(terms)) if base is not None else []
        for view in self._layer_views:
            for term in view._expand(terms):
                if term not in out:
                    out.append(term)
        return out

    def _idf_of(self, term: str) -> float:
        if self._base is not None and self._layer_views:
            # corpus-parity approximation: use base idf when base knows the
            # term, else the overlay union idf (covers overlay-only tokens)
            v = self._base._idf_of(term)
            if v > 0.0:
                return v * (self._base._n / max(1, self._n))
            return self._layer_views[0]._idf_of(term)
        return self._src()._idf_of(term)

    def search(self, query: str, top_k: int = 10):
        return self.search_traced(query, top_k)[0]

    def search_traced(self, query: str, top_k: int = 10):
        """Score base + overlay layers; returns ``(ranked, impl)`` (issue #3).

        Each part goes through ``core/_backend.py`` and reports which
        implementation scored it; the combined value is the common one when
        every part agrees, and never ``rust`` when a part did not run in Rust
        (see ``_backend.merge_impls``).
        """
        if not self._order:
            return [], ""
        results: dict[str, float] = {}
        impls: list[str] = []
        if self._base is not None:
            hits, impl = _backend.backend().search(self._base, query, top_k)
            impls.append(impl)
            for doc_id, score in hits:
                if doc_id not in self._removed_ids and doc_id not in self._overlay_ids:
                    results[doc_id] = score
        for layer, view in zip(self._layers, self._layer_views):
            # a layer with garbage must be searched full-width: the vendor
            # truncates to top_k BEFORE we can filter out its shadowed docs
            k = len(layer.index) if layer.shadowed else top_k
            hits, impl = _backend.backend().search(view, query, k)
            impls.append(impl)
            for doc_id, score in hits:
                if doc_id not in layer.ids or doc_id in self._removed_ids:
                    continue
                results[doc_id] = max(score, results.get(doc_id, 0.0))
        ranked = sorted(results.items(), key=lambda kv: (-kv[1], self._order.get(kv[0], 0)))
        return ranked[:top_k], _backend.merge_impls(impls)


class Entry:
    """One registry entry per ``(realpath(db_path), branch)`` key."""

    def __init__(self, key: tuple[str, str]) -> None:
        self.key = key
        self.current: IndexState | None = None
        self.refs = 0
        self.epoch = 0
        self.build_count = 0
        # warm_workers_spawned: cumulative worker spawns (diagnostic, not an
        # invariant); warm_workers_active: currently alive prewarm workers
        # (invariant <= 1, enforced under build_lock).
        self.warm_workers_spawned = 0
        self.warm_workers_active = 0
        self.build_lock = threading.Lock()
        self.cancel = threading.Event()
        self.warm_thread: threading.Thread | None = None
        # prewarm coordination (single-flight)
        self.warm_scope_keys: set[tuple] = set()
        # Issue #8 (contract §4.3): leaf lock protecting warm_scope_keys.
        # Lock order is ONLY build_lock -> warm_keys_lock: this lock only wraps
        # the set copy/update/discard (never I/O, never _plan_warm, never
        # nests conn_lock/build_lock). Every reader goes through a snapshot so
        # no thread ever iterates the bare set while another thread updates it
        # (a concurrent update used to raise "Set changed size during
        # iteration" inside the prewarm worker, which swallowed it and went
        # silent).
        self.warm_keys_lock = threading.Lock()
        # Issue #8 / B1: keys whose scope was published as the EMPTY ready
        # marker. B1 readiness is a snapshot property, so it must survive the
        # LRU evicting the marker from scope_cache (a prepare that requested
        # more empty scopes than the cap still reports every one as ready).
        # Cleared on invalidation (_clear_scopes/_drop_scope/full publish) and
        # when a real (non-empty) index replaces the marker.
        self.empty_scope_ready: set[tuple] = set()
        self.warming = False
        self.warm_done: threading.Event | None = None
        self.write_gen = 0
        self.synced_gen = 0
        self.last_writer = None
        self.last_publish_kind = "clean"
        # background workers (compaction / layer merge): single-flight flags,
        # cumulative counters reported by stats() (floating diagnostics)
        self.compacting = False
        self.compactions = 0
        # single-flight flag for layer-chain maintenance: merge or rebuild
        self.merging = False
        self.merges = 0
        self.rebuilds = 0
        # batch4 contract 2: prewarm capacity accounting (token-priced model)
        self.warm_tokens_global = 0
        self.warm_est_global_ms = 0.0
        self.warm_est_scopes_ms = 0.0
        self.warm_over_budget = False
        # "rust" | "python": which backend's cost model priced the plan (C4)
        self.warm_cost_backend = ""
        self.warm_scope_order: list[str] = []
        self.warm_over_budget_warned = False


    # -- issue #8: locked accessors for the prewarm request set ------------
    def add_warm_scope_keys(self, keys) -> None:
        """Merge requested scope keys into the prewarm request set."""
        if not keys:
            return
        with self.warm_keys_lock:
            self.warm_scope_keys.update(keys)

    def discard_warm_scope_keys(self, keys) -> None:
        """Drop keys from the request set (LRU eviction only, contract I2)."""
        if not keys:
            return
        with self.warm_keys_lock:
            for key in keys:
                self.warm_scope_keys.discard(key)

    def warm_scope_keys_snapshot(self) -> frozenset:
        """Locked immutable copy of the request set (iterate THIS, never the set)."""
        with self.warm_keys_lock:
            return frozenset(self.warm_scope_keys)

    def mark_empty_scope_ready(self, key: tuple) -> None:
        with self.warm_keys_lock:
            self.empty_scope_ready.add(key)

    def discard_empty_scope_ready(self, keys) -> None:
        if not keys:
            return
        with self.warm_keys_lock:
            for key in keys:
                self.empty_scope_ready.discard(key)

    def clear_empty_scope_ready(self) -> None:
        with self.warm_keys_lock:
            self.empty_scope_ready.clear()

    def empty_scope_ready_snapshot(self) -> frozenset:
        with self.warm_keys_lock:
            return frozenset(self.empty_scope_ready)


class IndexRegistry:
    """In-process registry (never shared across processes)."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], Entry] = {}
        self._history: dict[tuple[str, str], dict[str, object]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def key_for(path: object, branch: str) -> tuple[str, str]:
        return (str(Path(str(path)).resolve()), str(branch))

    def attach(self, path: object, branch: str) -> Entry:
        key = self.key_for(path, branch)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._history.pop(key, None)
                entry = Entry(key)
                self._entries[key] = entry
            entry.refs += 1
            return entry

    def release(self, entry: Entry | None) -> None:
        if entry is None:
            return
        with self._lock:
            if entry.refs <= 0:
                return
            entry.refs -= 1
            if entry.refs > 0:
                return
            entry.cancel.set()
            entry.warming = False
            entry.warm_workers_active = 0
            if self._entries.get(entry.key) is entry:
                self._entries.pop(entry.key, None)
                self._history[entry.key] = self._stat(entry)
            if entry.warm_done is not None:
                entry.warm_done.set()

    @staticmethod
    def display_key(key: tuple[str, str]) -> str:
        path, branch = key
        return f"{Path(path).as_posix()}|{branch}"

    @property
    def entries(self) -> dict[str, Entry]:
        with self._lock:
            return {self.display_key(k): v for k, v in self._entries.items()}

    def _stat(self, entry: Entry) -> dict[str, object]:
        key = entry.key
        st = entry.current
        return {
            "key": self.display_key(key),
            "db_path": key[0],
            "branch": key[1],
            "build_count": int(entry.build_count),
            "warm_workers_spawned": int(entry.warm_workers_spawned),
            "warm_workers_active": int(entry.warm_workers_active),
            "epoch": int(entry.epoch),
            "refs": int(entry.refs),
            "warming": bool(entry.warming),
            "index_ready": st is not None and st.index is not None,
            "layers": len(st.layers) if st is not None else 0,
            "overlay_ids": len(st.overlay_ids) if st is not None else 0,
            "removed_ids": len(st.removed_ids) if st is not None else 0,
            "merges": int(entry.merges),
            "rebuilds": int(entry.rebuilds),
            "compactions": int(entry.compactions),
            "merging": bool(entry.merging),
            "warm_tokens_global": int(entry.warm_tokens_global),
            "warm_est_global_ms": float(entry.warm_est_global_ms),
            "warm_est_scopes_ms": float(entry.warm_est_scopes_ms),
            "warm_over_budget": bool(entry.warm_over_budget),
            "warm_cost_backend": str(entry.warm_cost_backend or ""),
            "warm_scope_order": list(entry.warm_scope_order),
        }

    def stats(self) -> dict[str, dict[str, object]]:
        with self._lock:
            out: dict[str, dict[str, object]] = {
                self.display_key(k): v for k, v in self._history.items()
            }
            for key, entry in self._entries.items():
                out[self.display_key(key)] = self._stat(entry)
            return out


registry = IndexRegistry()
