"""Process-wide shared index registry (batch3b).

Contract (designer §2/§3/§4/§6):
  * key = ``(realpath(db_path), tokenizer_branch)`` — never ``data_version``;
  * one ``Entry`` per key owns a **frozen published ``IndexState``**; readers
    capture the state reference once (lock-free) and score only from it;
  * writes never mutate a published base/overlay/scope index: ``mark_dirty``
    builds a new overlay (or a fresh base for small stores / branch switch)
    and publishes a new state under ``Entry.build_lock``; ``epoch`` counts
    published states only (publish-only, never dirty marks);
  * base is immutable: later additions/changes land in ``overlay`` (with
    ``overlay_ids`` / ``removed_ids``); scoring merges base+overlay; compaction
    rebuilds a new base in a background worker;
  * prewarm is single-flight per key; refcounted close: A closing never
    affects B; last release cancels warming (cancelled build never publishes)
    and drops the entry; a fresh attach restarts epoch at 1.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
    overlay: Any
    overlay_ids: frozenset
    removed_ids: frozenset
    scopes: Any
    scope_order: Any
    built_at: float
    build_ms: float
    kind: str  # full | incremental | overlay | scope


class CombinedIndex:
    """Read-only view over an immutable base BM25 + immutable overlay BM25.

    Implements the subset of the vendor BM25 interface the retrieval layer
    uses (``search``, ``normalize``, ``query_fn``, ``_expand``, ``_idf_of``,
    ``_order``, ``_docs``, ``_n``, ``_len__``) without mutating either side.
    Candidates from overlay win over base for the same id; ``removed_ids`` are
    hidden.
    """

    def __init__(self, base, overlay=None, overlay_ids=frozenset(), removed_ids=frozenset()):
        self._base = base
        self._overlay = overlay
        self._overlay_ids = frozenset(overlay_ids)
        self._removed_ids = frozenset(removed_ids)
        proto = base if base is not None else overlay
        if proto is None:
            raise ValueError("CombinedIndex needs a base or overlay index")
        # merge id -> doc position so coverage_fields / expanded_query_terms
        # work on both base and overlay docs
        order: dict[str, int] = {}
        docs: list = []
        if base is not None:
            for doc_id, pos in base._order.items():
                if doc_id in self._removed_ids or doc_id in self._overlay_ids:
                    continue
                order[doc_id] = len(docs)
                docs.append(base._docs[pos])
        if overlay is not None:
            for doc_id, pos in overlay._order.items():
                if doc_id in self._removed_ids:
                    continue
                order[doc_id] = len(docs)
                docs.append(overlay._docs[pos])
        self._order = order
        self._docs = docs
        self._n = len(docs)
        self._avgdl = getattr(proto, "_avgdl", 1.0) or 1.0
        self._ids = list(order.keys())
        self._postings = getattr(proto, "_postings", {})
        self._lens = []
        self._vocab = getattr(proto, "_idf", {}) if hasattr(proto, "_idf") else {}
        # expose vendor tunables through the prototype
        for attr in ("k1", "b", "phrase_bonus", "proximity_bonus", "proximity_min_terms", "fuzzy"):
            if hasattr(proto, attr):
                setattr(self, attr, getattr(proto, attr))

    def __len__(self) -> int:
        n = self._base.__len__() if self._base is not None else 0
        if self._overlay is not None:
            n = max(n, 0)
        return len(self._order)

    def normalize(self, term: str) -> str:
        return (self._base or self._overlay).normalize(term)

    def query_fn(self, query: str):
        return (self._base or self._overlay).query_fn(query)

    def _expand(self, terms):
        base = self._base or self._overlay
        out = list(base._expand(terms)) if base is not None else []
        if self._overlay is not None:
            extra = list(self._overlay._expand(terms))
            out.extend(t for t in extra if t not in out)
        return out

    def _idf_of(self, term: str) -> float:
        if self._base is not None and self._overlay is not None:
            # corpus-parity approximation: use base idf when base knows the
            # term, else overlay idf (covers overlay-only tokens)
            v = self._base._idf_of(term)
            if v > 0.0:
                return v * (self._base._n / max(1, self._n))
            return self._overlay._idf_of(term)
        src = self._base or self._overlay
        return src._idf_of(term)

    def search(self, query: str, top_k: int = 10):
        if not self._order:
            return []
        results: dict[str, float] = {}
        if self._base is not None:
            for doc_id, score in self._base.search(query, top_k=top_k):
                if doc_id not in self._removed_ids and doc_id not in self._overlay_ids:
                    results[doc_id] = score
        if self._overlay is not None:
            for doc_id, score in self._overlay.search(query, top_k=top_k):
                if doc_id not in self._removed_ids:
                    results[doc_id] = max(score, results.get(doc_id, 0.0))
        ranked = sorted(results.items(), key=lambda kv: (-kv[1], self._order.get(kv[0], 0)))
        return ranked[:top_k]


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
        self.warming = False
        self.warm_done: threading.Event | None = None
        self.write_gen = 0
        self.synced_gen = 0
        self.last_writer = None
        self.last_publish_kind = "clean"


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
