"""Process-wide shared index registry (batch3).

Contract (designer §1-§6):
  * key = ``(realpath(db_path), tokenizer_branch)`` — never ``data_version``
    (PRAGMA data_version is per-connection, not a content version);
  * one ``Entry`` per key owns the shared, already-built index state; every
    ``LedgerStore`` on that db+branch attaches to it (``attach`` / ``release``)
    so four provider instances build and keep ONE index instead of four;
  * prewarm is single-flight per key (``build_lock`` guards start/publish);
    ``stats()`` exposes ``build_count / warm_threads / epoch / refs``;
  * ``close()`` is refcounted: A closing never affects B; the last release
    cancels a warming worker (its result must not be published) and drops the
    entry; a later attach starts a fresh entry (epoch restarts at 1 on its
    first publish);
  * in-memory stores (``:memory:``) are not registered.
"""

from __future__ import annotations

import threading
from pathlib import Path


class SharedState:
    """Mutable state shared by all stores on one registry key.

    The store's existing index-maintenance code operates on these attributes
    through property proxies; sharing them gives the 4 instances one rows /
    tokens / BM25 / scope-cache set, one prewarm, and one memory footprint.
    ``epoch`` is bumped on every publish (global build) and every write
    (``mark_dirty``) so readers can observe progress; ``last_writer`` records
    which store initiated the last write (local vs external dirty kind).
    """

    def __init__(self) -> None:
        self._rows: dict = {}
        self._tokens: dict = {}
        self._index = None
        self._scope_cache: dict = {}
        self._scope_cache_order: list = []
        self._snapshot = None
        self._row_order: list = []
        self._data_version = None
        self._dirty = True
        self._write_gen = 0
        self._synced_gen = 0
        self._last_sync_kind = "clean"
        self._last_dirty_kind = "none"
        self._warm_scope_keys: set = set()
        self._warming = False
        self._warm_done = None
        self._warm_thread = None
        self._warm_write_gen = 0
        self.last_writer = None


class Entry:
    """One registry entry per ``(realpath(db_path), branch)`` key."""

    def __init__(self, key: tuple[str, str]) -> None:
        self.key = key
        self.state = SharedState()
        self.refs = 0
        self.epoch = 0
        self.build_count = 0
        self.warm_threads = 0
        self.build_lock = threading.Lock()
        self.cancel = threading.Event()
        self.warm_thread: threading.Thread | None = None

    @property
    def current(self):
        """Alias for the published state (contract §2/§4)."""
        return self.state


class IndexRegistry:
    """In-process registry (never shared across processes)."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], Entry] = {}
        # last stats of a fully released key: exposed by stats() (e.g. a
        # cold-start gate that closes its stores before reading stats) while
        # ``entries`` only lists live entries (verifier G3 key_gone check).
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
            # last attached store gone: cancel warming, drop the entry; the
            # worker checks entry.cancel before publishing and must not write
            # a state back into a dead entry.
            entry.cancel.set()
            if self._entries.get(entry.key) is entry:
                self._entries.pop(entry.key, None)
                self._history[entry.key] = self._stat(entry)
            entry.state._warming = False
            done = entry.state._warm_done
            if done is not None:
                done.set()

    @staticmethod
    def display_key(key: tuple[str, str]) -> str:
        """Stable printable key: forward-slash path + branch (verifier-readable)."""
        path, branch = key
        return f"{Path(path).as_posix()}|{branch}"

    @property
    def entries(self) -> dict[str, Entry]:
        with self._lock:
            return {self.display_key(k): v for k, v in self._entries.items()}

    def _stat(self, entry: Entry) -> dict[str, object]:
        key = entry.key
        st = entry.state
        return {
            "key": self.display_key(key),
            "db_path": key[0],
            "branch": key[1],
            "build_count": int(entry.build_count),
            "warm_threads": int(entry.warm_threads),
            "epoch": int(entry.epoch),
            "refs": int(entry.refs),
            "warming": bool(st._warming),
            "index_ready": st._index is not None,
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
