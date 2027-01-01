"""SQLite store for ledger: memories, graveyard, injection ledger, watermark.

Concurrency (hard constraint, architecture §2)
----------------------------------------------
One connection per ``LedgerStore``, opened with ``check_same_thread=False`` so
the Hermes provider can be called from the manager's background threads, plus
``PRAGMA journal_mode=WAL`` and ``busy_timeout=5000`` for other processes (the
nightly archiver, other bot profiles). Every write is a short explicit
transaction (``tx()``); an in-process reentrant lock guards the in-memory BM25
index and the connection, so threads serialise on the lock while processes
serialise on SQLite's WAL writer lock.

Search
------
Each scope query builds (and caches) its own BM25 index over the rows in that
scope, so a tier's idf comes from that tier's own corpus — the reason
cross-tier scores are not comparable and are never normalised (V2 §1.1).
Superseded rows stay indexed: a hit on an old row is redirected to its
replacement and keeps the old row's score (the old words are what matched).
"""

from __future__ import annotations

import gc
import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any

from core import _backend, retrieval
from core._score_hygiene import COVERAGE_BETA, apply_coverage_boost, hygiene_enabled
from core.paths import resolve_db_path
from core.taxonomy import (
    KINDS,
    SOURCES,
    TaxonomyError,
    content_hash,
    normalize_kind,
    normalize_tag,
    normalize_tags,
)
from core.models import Evidence, Memory, SearchResult, TieredResult, TierTrace
from core.index_registry import (
    CombinedIndex,
    Entry as _RegistryEntry,
    IndexState,
    OverlayLayer,
    registry as _index_registry,
)

MAX_CONTENT_CHARS = 100_000
# Raised from 1000 so one retention trim pass (global cap 5000) leaves every
# trimmed raw_turn restorable from the graveyard.
GRAVEYARD_CAP = 6000
LEDGER_RETENTION_DAYS = 7
# raw_turn retention window (designer ruling): age -> per-session rows ->
# per-session bytes -> global live-row cap, applied in that order.
RAW_TURN_RETENTION_DAYS = 7
RAW_TURN_SESSION_MAX_ROWS = 200
RAW_TURN_SESSION_MAX_BYTES = 2_000_000
RAW_TURN_GLOBAL_CAP = 5000
RAW_TURN_TRIM_REASON = "raw-turn-retention"
# Tombstones (content hashes only, never text) are the durable "already
# handled" record for the archiver. 90-day TTL pruning is safe ONLY because
# 90 days >> the archiver lookback window (72h rolling cron / 168h one-shot
# backfill = 7 days); if the lookback ever approaches a tenth of this TTL,
# raise the TTL together with it.
TOMBSTONE_TTL_DAYS = 90

_BUSY_TIMEOUT_MS = 5000

# Internal wall-clock deadline for ``tiered_search`` (the prefetch path). The
# host joins prefetch for 8s and cannot cancel the thread, so a pathological
# input must still bound the cost inside the search itself: 4000ms leaves half
# the host budget as headroom. ``deadline_ms <= 0`` disables the deadline;
# ``LEDGER_SEARCH_DEADLINE_MS`` overrides the default (bad value -> default +
# config_warning, same precedent as LEDGER_MIN_COVERAGE).
DEFAULT_SEARCH_DEADLINE_MS = 4000.0
ENV_SEARCH_DEADLINE_MS = "LEDGER_SEARCH_DEADLINE_MS"
# P2 (designer ruling): the first-search wait for a background prewarm / full
# rebuild is its OWN budget — waiting for someone else's work is not search
# work and must not be charged to deadline_ms. 7000ms stays inside the host's
# 8s join. <= 0 waits indefinitely ONLY when no entry deadline is supplied;
# every search entry caps it with the entry budget (see ENTRY_BUDGET_MS).
DEFAULT_WARM_WAIT_MS = 7000.0
ENV_WARM_WAIT_MS = "LEDGER_WARM_WAIT_MS"
# batch4 contract 2 - prewarm cost model priced in TOKENS. Calibration constant
# (machine dependent, NOT a promise): ~0.93-1.35 ms per 1k index tokens on the
# reference box (bigram, chunked build). Capacity @7000ms warm budget
# (= min(7000, 7000-400) = 6600ms) is ~4.4M tokens; beyond that the first
# search degrades by design and the background build self-heals.
WARM_COST_MS_PER_1K_TOKENS = 1.2
# Contract C4: the same model priced for the Rust backend (measured ~0.072
# ms/1k index tokens on the reference box; 0.25 is ~3.5x that upper bound, the
# same conservative direction as the python 1.2 constant above). Selected per
# build by `_backend.backend().probe()` -> `warm_cost_backend` in stats.
WARM_COST_MS_PER_1K_TOKENS_RUST = 0.25
_LOG = logging.getLogger(__name__)


def est_build_ms(tokens: int, *, rust: bool = False) -> float:
    """Estimated cold index build cost for ``tokens`` index tokens.

    ``ceil(tokens / 1000) * WARM_COST_MS_PER_1K_TOKENS[_RUST]``; pure (module
    constants read at call time so tests can monkeypatch the calibration).
    ``rust=False`` (default) keeps the python-backend pricing.
    """
    n = int(tokens or 0)
    if n <= 0:
        return 0.0
    per_1k = WARM_COST_MS_PER_1K_TOKENS_RUST if rust else WARM_COST_MS_PER_1K_TOKENS
    return math.ceil(n / 1000) * per_1k
# Wall-clock budget for ONE search entry (tiered_search / search), measured
# from the entry call: prepare wait + search-lock wait + per-tier checkpoints
# all live under it (host joins prefetch for 8s; 7000 leaves ~1s for the rest
# of the turn and host scheduling). ``<= 0`` disables the entry budget;
# ``LEDGER_ENTRY_BUDGET_MS`` overrides the default.
ENTRY_BUDGET_MS = 7000.0
ENV_ENTRY_BUDGET_MS = "LEDGER_ENTRY_BUDGET_MS"
ENTRY_BUDGET_MIN_MS = 500.0
ENTRY_BUDGET_MAX_MS = 30000.0
# Tail quota inside the entry budget reserved for lock + scoring the global
# tier after prepare returns (so a prepare that eats the budget still yields
# global evidence). Nominal call ceiling = ENTRY_BUDGET_MS + reserve = 7400ms;
# prepare's own overshoot is bounded by one 20ms wait slice (batch2c).
ENTRY_GLOBAL_RESERVE_MS = 400.0
# Contract C2: rows per transaction in the retokenize background job (branch
# switch / rollback). A chunk is one tx() with tokens + token_branch written
# together, so a cancelled job never leaves an inconsistent row behind.
RETOKENIZE_CHUNK = 200

# -- M1b (issue #1, contract B2): scope wait cap + frozen layering invariants --
# After the global index is published, waiting for the remaining scope indexes
# gets at most this much EXTRA time (still truncated by the prepare ceiling):
#   scope_deadline = min(global_ready_at + SCOPE_WAIT_CAP_MS, prep_deadline)
# The global phase keeps the full PREPARE_WAIT_CEIL_MS (global readiness is the
# only switch between evidence and the zero-evidence degrade, so it must not be
# compressed); the scope phase no longer drags prepare out to the full 6600ms
# before degrading. Module constants (not env); tests may monkeypatch.
SCOPE_WAIT_CAP_MS = 2500.0
# Frozen layering invariants (tests assert these exact relations):
#   PREPARE_WAIT_CEIL_MS == LedgerStore._warm_budget_ms() == 6600 (default env)
#   HARD_CEIL_MS == ENTRY_BUDGET_MS + ENTRY_GLOBAL_RESERVE_MS == 7400
#   HARD_CEIL_MS + 20 (one wait slice overshoot) < 7500 (exit gate) < 8000 (host join)
PREPARE_WAIT_CEIL_MS = min(DEFAULT_WARM_WAIT_MS, ENTRY_BUDGET_MS - ENTRY_GLOBAL_RESERVE_MS)
HARD_CEIL_MS = ENTRY_BUDGET_MS + ENTRY_GLOBAL_RESERVE_MS
# Degraded exits (prepare timeout / global-only / lock timeout) cap the global
# tier's candidate scoring to a deterministic floor so the degenerate global
# pass fits the 400ms reserve (measured: top_k=1500 ~116ms p50 vs full 6976
# ~216ms/416ms p95 on 6976 rows bigram). Normal path stays top_k=searched.
# If filtered kept < final_limit the cap may escalate once (1500 -> 3000).
DEGRADED_GLOBAL_CANDIDATE_CAP = 1500
DEGRADED_GLOBAL_CANDIDATE_CAP_MAX = 3000
# Degraded exits separate lock waiting from the scoring quota: the lock retry
# may use at most (hard_deadline - now - QUOTA). 200ms default, to be frozen at
# p95+50 (<= 250) from verifier's top_k=1500 calibration; reserve stays 400.
DEGRADED_SCORE_QUOTA_MS = 200.0
# Floor guarantee: unconditionally score the first min(top_k, floor) candidates
# before the deadline may truncate; keep/slice never checks the deadline.
DEGRADED_GLOBAL_FLOOR_CANDIDATES = 100
# Escalate 1500 -> 3000 only when enough wall time remains before the hard
# deadline to fit the second scoring pass.
DEGRADED_ESCALATION_MIN_REMAINING_MS = 450.0
# Degraded floor pass only: score against at most this many present query
# terms (most selective first) so the vendor search's candidate loop stays
# bounded under GIL contention; normal path always uses the full query.


def parse_deadline_ms(
    raw: Any, *, default: float, env_name: str
) -> tuple[float, str | None]:
    """Parse a deadline env var: unset -> ``default``, bad -> ``default`` + warning."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default, None
    try:
        if isinstance(raw, bool):
            raise ValueError("bool")
        value = float(raw)
        if value != value or value in (float("inf"), float("-inf")) or value < 0.0:
            raise ValueError("out of range")
    except (TypeError, ValueError):
        return default, f"invalid {env_name} {raw!r}; using default {default:g}"
    return value, None


def parse_search_deadline(raw: Any) -> tuple[float, str | None]:
    """Parse ``LEDGER_SEARCH_DEADLINE_MS``: unset -> default, bad -> default + warning."""
    return parse_deadline_ms(
        raw, default=DEFAULT_SEARCH_DEADLINE_MS, env_name=ENV_SEARCH_DEADLINE_MS
    )


def parse_warm_wait_ms(raw: Any) -> tuple[float, str | None]:
    """Parse ``LEDGER_WARM_WAIT_MS``: unset -> default, bad -> default + warning."""
    return parse_deadline_ms(raw, default=DEFAULT_WARM_WAIT_MS, env_name=ENV_WARM_WAIT_MS)


def resolve_warm_wait_ms(warm_wait_ms: float | None) -> float:
    """Effective prewarm wait budget (<= 0 = wait indefinitely)."""
    if warm_wait_ms is not None:
        return float(warm_wait_ms)
    raw = os.environ.get(ENV_WARM_WAIT_MS, "")
    if raw.strip():
        value, _warning = parse_warm_wait_ms(raw)
        return value
    return DEFAULT_WARM_WAIT_MS


def resolve_deadline_ms(deadline_ms: float | None) -> float:
    """Effective deadline for one ``tiered_search`` call (0/negative = disabled)."""
    if deadline_ms is not None:
        return float(deadline_ms)
    raw = os.environ.get(ENV_SEARCH_DEADLINE_MS, "")
    if raw.strip():
        value, _warning = parse_search_deadline(raw)
        return value
    return DEFAULT_SEARCH_DEADLINE_MS


def parse_entry_budget_ms(raw: Any) -> tuple[float, str | None]:
    """Parse ``LEDGER_ENTRY_BUDGET_MS``: unset -> default; clamp env values to
    ``[ENTRY_BUDGET_MIN_MS, ENTRY_BUDGET_MAX_MS]`` (500..30000ms); anything
    unparsable or outside that range falls back to the default with a warning.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ENTRY_BUDGET_MS, None
    try:
        if isinstance(raw, bool):
            raise ValueError("bool")
        value = float(raw)
        if (
            value != value
            or value in (float("inf"), float("-inf"))
            or value < ENTRY_BUDGET_MIN_MS
            or value > ENTRY_BUDGET_MAX_MS
        ):
            raise ValueError("out of range")
    except (TypeError, ValueError):
        return ENTRY_BUDGET_MS, (
            f"invalid {ENV_ENTRY_BUDGET_MS} {raw!r}; expected "
            f"[{ENTRY_BUDGET_MIN_MS:g}, {ENTRY_BUDGET_MAX_MS:g}] ms; "
            f"using default {ENTRY_BUDGET_MS:g}"
        )
    return value, None


def resolve_entry_budget_ms(entry_budget_ms: float | None = None) -> float:
    """Effective wall-clock entry budget.

    The env/default path is clamped to [500, 30000] ms (out-of-range/typo
    cannot disable the budget online). ``entry_budget_ms <= 0`` disables the
    budget, but that is accepted ONLY from the explicit argument (tests /
    internal callers); production has no config path to it.
    """
    if entry_budget_ms is not None:
        return float(entry_budget_ms)
    raw = os.environ.get(ENV_ENTRY_BUDGET_MS, "")
    if raw.strip():
        value, _warning = parse_entry_budget_ms(raw)
        return value
    return ENTRY_BUDGET_MS


@dataclass(frozen=True, slots=True)
class PrepareOutcome:
    """Structured result of one ``prepare`` wait (two-phase warm-up).

    ``global_ready`` means the unscoped index is installed and usable;
    ``ready_scopes`` lists the requested scope keys already cached. Truthy iff
    the global index AND every requested scope are ready (the old bool return
    value of ``prepare``).
    """

    global_ready: bool
    ready_scopes: frozenset
    requested: tuple
    timed_out: bool
    wait_ms: float = 0.0

    def ready(self, key: tuple) -> bool:
        if key == (None, None):
            return self.global_ready
        return self.global_ready and key in self.ready_scopes

    @property
    def all_ready(self) -> bool:
        return self.global_ready and all(k in self.ready_scopes for k in self.requested)

    def __bool__(self) -> bool:
        return self.all_ready


_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS memories (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK(kind IN ({", ".join(repr(k) for k in KINDS)})),
    text          TEXT NOT NULL,
    index_text    TEXT,
    tags          TEXT NOT NULL CHECK(length(trim(tags)) > 0),
    project       TEXT,
    cwd           TEXT,
    profile       TEXT,
    session_id    TEXT,
    source        TEXT NOT NULL CHECK(source IN ({", ".join(repr(s) for s in SOURCES)})),
    valid_from    TEXT,
    valid_to      TEXT,
    known_from    TEXT NOT NULL,
    known_to      TEXT,
    superseded_by TEXT,
    weight        REAL NOT NULL DEFAULT 0.5,
    access_count  INTEGER NOT NULL DEFAULT 0,
    content_hash  TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    tokens        TEXT NOT NULL DEFAULT '',
    token_branch  TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_session ON memories(session_id);
CREATE INDEX IF NOT EXISTS idx_memories_profile ON memories(profile);
CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project);
CREATE INDEX IF NOT EXISTS idx_memories_hash ON memories(content_hash);

CREATE TABLE IF NOT EXISTS graveyard (
    grave_seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    id            TEXT NOT NULL UNIQUE,
    kind          TEXT NOT NULL,
    text          TEXT NOT NULL,
    index_text    TEXT,
    tags          TEXT NOT NULL,
    project       TEXT,
    cwd           TEXT,
    profile       TEXT,
    session_id    TEXT,
    source        TEXT NOT NULL,
    valid_from    TEXT,
    valid_to      TEXT,
    known_from    TEXT NOT NULL,
    known_to      TEXT,
    superseded_by TEXT,
    weight        REAL NOT NULL DEFAULT 0.5,
    access_count  INTEGER NOT NULL DEFAULT 0,
    content_hash  TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    tokens        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    deleted_at    TEXT NOT NULL,
    reason        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_graveyard_session ON graveyard(session_id);
CREATE INDEX IF NOT EXISTS idx_graveyard_hash ON graveyard(content_hash);

CREATE TABLE IF NOT EXISTS tombstone (
    session_key   TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    match_kind    INTEGER NOT NULL DEFAULT 0,
    source        TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    PRIMARY KEY(session_key, content_hash, match_kind)
);
CREATE INDEX IF NOT EXISTS idx_tombstone_hash ON tombstone(content_hash);

CREATE TABLE IF NOT EXISTS injection_ledger (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id          TEXT NOT NULL,
    memory_id           TEXT NOT NULL,
    injected_at         TEXT NOT NULL,
    content_version     INTEGER NOT NULL,
    carrier_message_id  TEXT,
    carrier_line        TEXT,
    released_at         TEXT,
    UNIQUE(session_id, memory_id)
);
CREATE INDEX IF NOT EXISTS idx_ledger_session ON injection_ledger(session_id);

CREATE TABLE IF NOT EXISTS archive_watermark (
    profile             TEXT NOT NULL,
    session_id          TEXT NOT NULL,
    last_message_rowid  INTEGER NOT NULL,
    archived_at         TEXT NOT NULL,
    PRIMARY KEY(profile, session_id)
);
"""

_MEMORY_COLS = (
    "id, kind, text, index_text, tags, project, cwd, profile, session_id, source, "
    "valid_from, valid_to, known_from, known_to, superseded_by, weight, "
    "access_count, content_hash, version, tokens, created_at"
)


def _now(at: datetime | None = None) -> str:
    """ISO timestamp in UTC so stored stamps compare correctly as strings (A12)."""
    dt = at or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _locked(method):
    """Serialise sqlite connection touches on the CONNECTION lock (P1-2).

    Write paths (add/supersede/rollback/prune/claim_injections/...) only take
    this lock, never the search lock, so a long CPU search can no longer make a
    one-row write wait for it. sqlite3 connections opened with
    ``check_same_thread=False`` are shareable but concurrent statements on ONE
    connection interleave, so every connection touch is still serialised here.
    """

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._conn_lock:
            return method(self, *args, **kwargs)

    return wrapper


def _yield_gil() -> None:
    """Hand the GIL to waiting threads at a loop boundary (P2).

    A pure-Python scoring / build loop otherwise starves sqlite-using threads
    (I/O convoy: add/obs writes wait 60-200ms). ``sleep(0)`` is a scheduling
    yield only — it never changes scoring, ordering, dedup or truncation.
    """
    time.sleep(0)


def _row_to_memory(row: sqlite3.Row) -> Memory:
    return Memory(
        id=row["id"],
        kind=row["kind"],
        text=row["text"],
        tags=tuple(row["tags"].split()) if row["tags"] else (),
        source=row["source"],
        known_from=row["known_from"],
        content_hash=row["content_hash"],
        version=row["version"],
        index_text=row["index_text"],
        project=row["project"],
        cwd=row["cwd"],
        profile=row["profile"],
        session_id=row["session_id"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        known_to=row["known_to"],
        superseded_by=row["superseded_by"],
        weight=row["weight"],
        access_count=row["access_count"],
    )


def session_key_of(session_id: object, tags: object = "") -> str | None:
    """Canonical per-session key (single normalisation source).

    ``session_id`` column when present (normalized with ``normalize_tag``),
    else the first ``session:*`` tag token, else None. Used by both the
    retention/tombstone writer and ``graveyard_covers`` / archiver matching.
    """
    sid = str(session_id or "").strip()
    if sid:
        try:
            return normalize_tag(sid)
        except Exception:
            return sid
    for token in str(tags or "").split():
        if token.startswith("session:"):
            value = token.split(":", 1)[1]
            if value:
                return value
    return None


def budget_cap(
    budgets: Sequence[int], active_flags: Sequence[bool], carry_over: bool
) -> int:
    """Upper bound on ``sum(tier.kept)`` for one ``tiered_search`` call.

    With ``carry_over=True`` an inactive tier passes ``base + leftover`` on, so
    its budget is never lost and the bound is ``sum(budgets)``; with
    ``carry_over=False`` each tier is capped at its own base, so only the active
    tiers count. ``tiered_search`` raises when this cap exceeds ``final_limit``
    (the ``out[:final_limit]`` truncation would silently break reconciliation).
    """
    if carry_over:
        return int(sum(int(b) for b in budgets))
    return int(sum(int(b) for b, active in zip(budgets, active_flags, strict=True) if active))


class RetokenizeJob:
    """Abortable, resumable branch-switch job (contract C2).

    One worker thread walks ``memories`` rows whose ``token_branch`` differs
    from ``target``, re-tokenises them with the target branch's index_fn and
    writes ``tokens`` + ``token_branch`` in the SAME transaction per chunk
    (``RETOKENIZE_CHUNK`` rows). Resumable: rows already on ``target`` are
    skipped; a cancelled job leaves a consistent partial migration.
    ``done_count`` counts rows migrated by THIS job; ``total`` is the COUNT of
    stale rows taken when the job started.
    """

    def __init__(self, store: "LedgerStore", target: str, total: int) -> None:
        self._store = store
        self.target = target
        self.total = int(total)
        self.done_count = 0
        self.state = "running"  # running | done | cancelled | failed
        self.error = ""
        self.started_at = time.time()
        self.finished_at: float | None = None
        self._cancel = threading.Event()
        self._finished = threading.Event()
        self._thread: threading.Thread | None = None

    def cancel(self) -> None:
        """Ask the worker to stop at the next chunk boundary."""
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the job leaves ``running``; True when it finished."""
        if not self._finished.wait(timeout=timeout):
            return False
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.2)
        return True

    def status(self) -> dict:
        return {
            "target": self.target,
            "state": self.state,
            "done": int(self.done_count),
            "total": int(self.total),
        }


class _EmptyScopeIndex:
    """Ready marker for a requested scope with ZERO snapshot members.

    Contract B1: such a scope is ready immediately and no 0-row index is ever
    built (``build_index`` is not called at all). Everything downstream only
    needs ``len() == 0``: the scope tier reports ``searched=0`` with a
    zero-value trace and the rollover/reconciliation identities keep holding.
    """

    __slots__ = ()
    _rs_kernel = None
    _ledger_fuzzy = None

    def __len__(self) -> int:
        return 0

    def __bool__(self) -> bool:
        return True

    def search(self, query: str, top_k: int = 10):  # pragma: no cover - len()==0 exits earlier
        return []

    def doc_ids(self) -> list[str]:
        return []

    def total_len(self) -> int:
        return 0

    def doc_len(self, doc_id: str):
        return None

    def doc_term_counts(self, doc_id: str):
        return None


_EMPTY_SCOPE_INDEX = _EmptyScopeIndex()


class LedgerStore:
    """Facade over one SQLite database (default: ``%LOCALAPPDATA%\\hermes-memory\\ledger.db``)."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        force_branch: str | None = None,
        coverage_boost: bool = False,
        busy_timeout_ms: int = _BUSY_TIMEOUT_MS,
        in_memory: bool = False,
    ) -> None:
        self._writer_token = id(self)
        self._closed = False
        self._in_memory = bool(in_memory)
        if in_memory:
            self.path = Path(":memory:")  # A14: dry-run must not create file or directory
        else:
            self.path = resolve_db_path(path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._force_branch = force_branch
        self._coverage_boost = coverage_boost
        # batch3c: the only shared lock is the per-key ``entry.build_lock``
        # (publish/refresh); readers score from a frozen IndexState with NO
        # lock. ``_conn_lock`` only guards this store's sqlite connection.
        self._conn_lock = threading.RLock()
        self._lock = self._conn_lock  # backward-compat alias (connection lock)
        self._tx_depth = 0
        self.conn = sqlite3.connect(
            ":memory:" if in_memory else str(self.path),
            timeout=busy_timeout_ms / 1000.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(_SCHEMA)
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(memories)").fetchall()}
        if "token_branch" not in cols:  # pre-A17 databases
            self.conn.execute(
                "ALTER TABLE memories ADD COLUMN token_branch TEXT NOT NULL DEFAULT ''"
            )
        # C2 (company issues): carrier_line + released_at on the injection ledger;
        # same lazy idempotent ALTER pattern, old rows read NULL.
        lcols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(injection_ledger)").fetchall()
        }
        if "carrier_line" not in lcols:
            self.conn.execute("ALTER TABLE injection_ledger ADD COLUMN carrier_line TEXT")
        if "released_at" not in lcols:
            self.conn.execute("ALTER TABLE injection_ledger ADD COLUMN released_at TEXT")
        self._branch = retrieval.tokenizer_branch(self._force_branch)
        self._last_sync_kind = "clean"
        self._last_dirty_kind = "none"
        self._tls = threading.local()
        self._store_dirty = False
        self._pending_sync_kind: str | None = None
        self._pending_dirty_kind: str | None = None
        self._warm_write_gen = 0
        self._build_ms_carry = 0.0
        # batch3b: every store has an Entry; file-backed stores share the
        # process-wide registry Entry for (realpath(db_path), branch),
        # in-memory stores get a private unregistered Entry.
        if self._in_memory:
            self._entry = _RegistryEntry((":memory:", self._branch))
        else:
            self._entry = _index_registry.attach(self.path, self._branch)
        self._synced_epoch = 0
        self._last_state: IndexState | None = None
        self._dv_seen = self.conn.execute("PRAGMA data_version").fetchone()[0]

    # -- connection / transactions ------------------------------------------

    def __enter__(self) -> "LedgerStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the connection and release this store's registry reference.

        Idempotent. Closing store A never affects store B on the same key; the
        last release cancels a warming worker and drops the registry entry.
        """
        if self._closed:
            return
        self._closed = True
        # O3 (C2): stop an active retokenize job at its next chunk boundary
        # BEFORE the connection goes away — otherwise the worker would hit a
        # closed connection and the job would end as 'failed' instead of
        # 'cancelled'. Rows already written stay consistent and the next store
        # on this db resumes the switch. If the worker does not exit within 5s
        # the old safe path applies (its exception handler records 'failed';
        # rows stay consistent and resumable).
        job = getattr(self, "_retokenize_job", None)
        if job is not None and job.state == "running":
            job.cancel()
            job.wait(5.0)
        with self._conn_lock:
            try:
                self.conn.close()
            except Exception:
                pass
        entry = self._entry
        if entry is not None:
            _index_registry.release(entry)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Short explicit write transaction; nested calls join the outer one.

        Takes only the connection lock (P1-2): writes never wait for a search.
        """
        with self._conn_lock:
            if self._tx_depth == 0:
                self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield self.conn
            except BaseException:
                self._tx_depth -= 1
                if self._tx_depth == 0:
                    self.conn.execute("ROLLBACK")
                    # A10: nothing in the rolled-back tx is visible any more;
                    # flag a resync and bump the write generation (the
                    # snapshot diff in _invalidate finds the real delta, no
                    # wholesale scope-cache clear here).
                    self._store_dirty = True
                    entry = self._entry
                    entry.write_gen += 1
                    entry.last_writer = self._writer_token
                raise
            else:
                self._tx_depth -= 1
                if self._tx_depth == 0:
                    # The BM25 index/scope cache covers the ``memories`` table
                    # only. Ledger/watermark writes (claim_injections,
                    # record_injections, release, set_watermark …) commit many
                    # times per turn and must NOT invalidate it — rebuilding on
                    # every prefetch made the next search pay a full cold build.
                    # Memory-mutating callers mark dirty explicitly.
                    self.conn.execute("COMMIT")

    @contextmanager
    def batch(self) -> Iterator["LedgerStore"]:
        """Single transaction for bulk writes (archiver); one index rebuild after."""
        with self.tx():
            yield self
        self.mark_dirty()

    SMALL_STATE_REBUILD_ROWS = 128  # <= this many rows: publish a fresh base
    OVERLAY_COMPACT_MIN = 1000
    OVERLAY_COMPACT_FRAC = 0.10

    @staticmethod
    def _mergeable(layers) -> bool:
        """Single merge predicate (contract 1 addendum): some adjacent pair is
        eligible - older layer at most twice the newer one (old -> new).

        Used by ALL three control points: publish trigger, worker loop exit and
        the worker's lock-guarded re-arm. No ``len(layers) > N`` trigger."""
        return any(
            2 * len(layers[i + 1].ids) >= len(layers[i].ids)
            for i in range(len(layers) - 1)
        )

    @staticmethod
    def _needs_rebuild(layers) -> bool:
        """F4 addendum predicate: some layer lost so many docs that its view's
        ``_seqs`` can no longer be padded up to the view's own ``_n``
        (``len(L.shadowed) > union_n - len(L.ids)``, i.e. ``union_n <
        len(L.index._order)``); that layer must be rebuilt from its active ids
        in the background so proximity stays active for every layer."""
        union_n = sum(len(layer.ids) for layer in layers)
        return any(len(layer.shadowed) > union_n - len(layer.ids) for layer in layers)

    def _chain_maintenance_needed(self, layers) -> bool:
        """Single predicate for all three control points (publish trigger,
        worker loop exit, lock-guarded re-arm): rebuild or merge needed."""
        return self._needs_rebuild(layers) or self._mergeable(layers)

    def _publish_locked(
        self,
        *,
        rows,
        tokens,
        snapshot,
        row_order,
        index,
        base,
        layers=(),
        overlay_ids,
        removed_ids,
        scopes,
        scope_order,
        kind: str,
        bump_epoch: bool = True,
        count_build: bool = False,
        build_ms: float = 0.0,
    ) -> IndexState:
        """Build and install a new frozen IndexState (entry.build_lock held)."""
        entry = self._entry
        # Issue #8 / B1: the empty-ready memory tracks the published snapshot.
        # A publish that drops a scope entry (full rebuild, scope invalidation)
        # forgets the empty-ready mark for that key; keys still published stay.
        ready_now = entry.empty_scope_ready_snapshot()
        if ready_now:
            stale_empty = [k for k in ready_now if k not in scopes]
            if stale_empty:
                entry.discard_empty_scope_ready(stale_empty)
        epoch = entry.epoch + (1 if bump_epoch else 0)
        if bump_epoch:
            entry.epoch = epoch
        if count_build:
            entry.build_count += 1
        state = IndexState(
            epoch=epoch,
            key=entry.key,
            rows=dict(rows),
            tokens=dict(tokens),
            snapshot=None if snapshot is None else dict(snapshot),
            row_order=tuple(row_order),
            index=index,
            base=base,
            layers=tuple(layers),
            overlay_ids=frozenset(overlay_ids),
            removed_ids=frozenset(removed_ids),
            scopes=dict(scopes),
            scope_order=tuple(scope_order),
            built_at=time.perf_counter(),
            build_ms=float(build_ms),
            kind=kind,
        )
        entry.current = state
        entry.last_publish_kind = kind
        entry.last_writer = self._writer_token
        self._synced_epoch = epoch
        self._last_state = state
        return state

    def _build_global_index(self, order, tokens, stored=None, exclude=None):
        """Build the global/base index over ``order`` (contract A7-① / D).

        A row whose stored ``token_branch`` equals the active branch hands its
        persisted ``memories.tokens`` string straight to
        ``retrieval.build_index`` (the kernel splits it on Python whitespace;
        no join/split round trip on this side). Rows recomputed in memory (or
        without a stored string) pass their token list — the index accepts
        both shapes, including mixed items. ``state.tokens`` stays a list.
        """
        if stored is None:
            stored = self._fetch_tokens(order)
        prepared: list[tuple[str, object]] = []
        exclude = exclude or ()
        for mid in order:
            if mid in exclude:
                continue
            tok_str, tok_branch = stored.get(mid, ("", ""))
            if tok_str and tok_branch == self._branch:
                prepared.append((mid, tok_str))
            else:
                toks = tokens.get(mid)
                if toks is None:
                    continue
                prepared.append((mid, toks))
        return retrieval.build_index(prepared, force_branch=self._force_branch)

    # -- contract C2: branch switch / rollback as an abortable job ----------
    def _retokenize_slot(self):
        lock = getattr(self, "_retok_lock", None)
        if lock is None:
            lock = self._retok_lock = threading.Lock()
        return lock

    def retokenize_branch(self, target: str) -> RetokenizeJob:
        """Start or return the background branch-switch job (contract C2).

        ``target`` is ``"bigram"`` or ``"jieba"`` (ValueError otherwise). While
        a job with the SAME target is running a second call returns that same
        job object (one job per store at a time); a job with a different
        target waits for the running one to finish first (the running job is
        cancelled). The caller still does the usual prewarm wait/degrade: the
        switch itself is never an inline non-cancellable loop.
        """
        if target not in ("bigram", "jieba"):
            raise ValueError(f"retokenize target must be 'bigram' or 'jieba', got {target!r}")
        lock = self._retokenize_slot()
        with lock:
            job = getattr(self, "_retokenize_job", None)
            if job is not None and job.state == "running":
                if job.target == target:
                    return job
                job.cancel()
                job.wait(30.0)
            with self._conn_lock:
                total = int(
                    self.conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE token_branch IS NULL OR token_branch != ?",
                        (target,),
                    ).fetchone()[0]
                )
            job = RetokenizeJob(self, target, total)
            if total == 0:
                job.state = "done"
                job.finished_at = time.time()
                job._finished.set()
                self._retokenize_job = job
                return job
            thread = threading.Thread(
                target=self._retokenize_run, args=(job, target),
                name=f"ledger-retokenize-{target}", daemon=True,
            )
            job._thread = thread
            self._retokenize_job = job
            thread.start()
            return job

    def retokenize_status(self) -> dict | None:
        """Snapshot of the current/last retokenize job (None before any)."""
        job = getattr(self, "_retokenize_job", None)
        return job.status() if job is not None else None

    def _retokenize_run(self, job: RetokenizeJob, target: str) -> None:
        """Worker body: chunked re-tokenisation, one tx per chunk (C2)."""
        entry = self._entry
        # contract C2: the job stops at the next chunk boundary when EITHER the
        # job itself is cancelled OR the registry entry's cancel event fires
        # (entry.cancel is what the prewarm worker / release uses; e.g. a
        # branch-switch prewarm being cancelled or the store closing).
        def _stopped() -> bool:
            return job._cancel.is_set() or entry.cancel.is_set()

        try:
            index_fn, _ = retrieval.tokenizers(target)
            batch = max(1, int(RETOKENIZE_CHUNK))
            while True:
                if _stopped():
                    job.state = "cancelled"
                    break
                with self._conn_lock:
                    rows = self.conn.execute(
                        "SELECT id, text, index_text FROM memories"
                        " WHERE token_branch IS NULL OR token_branch != ?"
                        " ORDER BY rowid LIMIT ?",
                        (target, batch),
                    ).fetchall()
                if not rows:
                    job.state = "done"
                    break
                updates: list[tuple[str, str, str]] = []
                for r in rows:
                    if _stopped():
                        break
                    # same source the write path uses: index_text (emoji
                    # skeleton) when present, raw text otherwise
                    toks = index_fn(r["index_text"] or r["text"] or "")
                    updates.append((" ".join(toks), target, r["id"]))
                if updates:
                    # tokens + token_branch in ONE transaction per chunk: no
                    # row is ever left with new tokens and the old branch tag
                    with self.tx() as conn:
                        conn.executemany(
                            "UPDATE memories SET tokens = ?, token_branch = ? WHERE id = ?",
                            updates,
                        )
                    job.done_count += len(updates)
                _yield_gil()
                if _stopped():
                    job.state = "cancelled"
                    break
                if len(rows) < batch:
                    job.state = "done"
                    break
        except Exception as exc:  # noqa: BLE001 - job state carries the failure
            job.state = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.finished_at = time.time()
            try:
                # the migrated rows invalidate every published index: mark this
                # store dirty (bumps write_gen) and drop cached scope indexes
                # so the next prepare/search rebuilds for the target branch
                self._store_dirty = True
                entry.write_gen += 1
                entry.last_writer = getattr(self, "_writer_token", "")
                self._clear_scopes()
            except Exception:  # noqa: BLE001 - never leave the job un-finished
                pass
            job._finished.set()

    def _full_state_from_db(self, new_order, new_meta, build_ms_seed: float = 0.0):
        """Fresh immutable base from the DB rows (small stores / branch switch)."""
        rows_map = self._fetch_rows(new_order)
        stored = self._fetch_tokens(new_order)
        tokens: dict[str, list[str]] = {}
        stale: set[str] = set()
        for mid in new_order:
            tok_str, tok_branch = stored.get(mid, ("", ""))
            if tok_str and tok_branch == self._branch:
                tokens[mid] = tok_str.split()
            else:
                # Contract C2: branch switch rows go through the abortable
                # RetokenizeJob (never an inline loop here). They stay out of
                # this build; the job marks the store dirty when it finishes.
                if mid in rows_map:
                    tokens[mid] = []
                    stale.add(mid)
        base = self._build_global_index(new_order, tokens, stored, exclude=stale)
        if stale:
            self.retokenize_branch(self._branch)
        return rows_map, tokens, base, base

    def _publish_from_meta(self, meta_rows, dv, *, reason: str, force_full: bool = False) -> IndexState:
        """Publish a new state from the SQLite meta rows (entry.build_lock held).

        No published base/overlay/scope index is ever mutated: increments go
        into a newly built overlay (large stores) or a fresh base (small
        stores, branch switch, compaction, or before any state exists).
        """
        entry = self._entry
        old = entry.current
        new_order = [r["id"] for r in meta_rows]
        new_meta = {r["id"]: self._meta_key(r) for r in meta_rows}
        t0 = time.perf_counter()
        if old is None or old.index is None:
            # Not warmed yet: record the write as a pending published epoch but
            # do not build an index here (prewarm owns the first/full build).
            self._publish_locked(
                rows={}, tokens={}, snapshot=None, row_order=[], index=None,
                base=None, layers=(), overlay_ids=set(), removed_ids=set(),
                scopes={}, scope_order=(), kind="pending",
            )
            return entry.current
        info = self._classify(new_order, new_meta, old.snapshot or {}, old.row_order)
        added, removed, changed = info["added"], info["removed"], info["changed"]
        if not added and not removed and not changed and not force_full:
            # Snapshot unchanged (ledger/watermark/tokens-only writes from
            # another connection): nothing to publish, keep the current state.
            # The caller labels this sync "clean" (issue #1 claim 4 §2.2.3).
            return old
        small = len(new_order) <= self.SMALL_STATE_REBUILD_ROWS
        if force_full or info["branch_switch"] or small:
            rows_map, tokens, base, index = self._full_state_from_db(new_order, new_meta)
            # Issue #1 §2.2.2: an EXTERNAL write that takes the full-rebuild
            # path (<=128 rows / branch switch) is labelled a full publish
            # (sync=full dirty=external). Local small-store writes keep the
            # historical label so pending-sync semantics (_plan_sync, local
            # mark_dirty -> "incremental") and their tests stay unchanged.
            if reason == "external":
                kind = "full"
            else:
                kind = "incremental" if (added or changed) and not removed else "full"
            return self._publish_locked(
                rows=rows_map, tokens=tokens, snapshot=new_meta, row_order=new_order,
                index=index, base=base, layers=(), overlay_ids=set(),
                removed_ids=set(), scopes={}, scope_order=(), kind=kind,
            )

        # ---- overlay path: base stays immutable; delta goes to overlay -------
        rows_map = dict(old.rows)
        tokens_map = dict(old.tokens)
        for rid in removed:
            rows_map.pop(rid, None)
            tokens_map.pop(rid, None)
        touched = [i for i in dict.fromkeys([*added, *changed]) if i in rows_map or i in new_meta]
        fetched = self._fetch_rows(touched) if touched else {}
        stored = self._fetch_tokens(touched) if touched else {}
        index_fn, _ = retrieval.tokenizers(self._force_branch)
        recomputed: list[tuple[str, list[str]]] = []
        for mid in touched:
            mem = fetched.get(mid)
            if mem is not None:
                rows_map[mid] = mem
            token_str, token_branch = stored.get(mid, ("", ""))
            if token_str and token_branch == self._branch:
                tokens_map[mid] = token_str.split()
            elif mem is not None:
                toks = index_fn(mem.index_text or mem.text)
                tokens_map[mid] = toks
                recomputed.append((mid, toks))
        if recomputed:
            try:
                self._persist_tokens(recomputed)
            except Exception:
                pass
        layers, overlay_ids, removed_all = self._compose_delta_layers(
            old, added=added, changed=changed, removed=removed,
            touched_order=touched, tokens_map=tokens_map,
        )
        # drop any cached scope touched by the delta; untouched scope indexes
        # are immutable so they can stay in the new state
        old_meta = old.snapshot or {}
        scopes = {}
        scope_order = []
        for key in old.scopes:
            tags_key, kinds_key = key
            drop = False
            for rid in removed:
                if rid in old_meta and self._meta_in_scope(old_meta[rid], tags_key, kinds_key):
                    drop = True
                    break
            if not drop:
                for cid in [*added, *changed]:
                    if self._meta_in_scope(new_meta[cid], tags_key, kinds_key):
                        drop = True
                        break
            if not drop:
                scopes[key] = old.scopes[key]
                scope_order.append(key)
        index = CombinedIndex(base=old.base, layers=layers, overlay_ids=overlay_ids,
                              removed_ids=removed_all)
        kind = "overlay"
        state = self._publish_locked(
            rows=rows_map, tokens=tokens_map, snapshot=new_meta, row_order=new_order,
            index=index, base=old.base,
            layers=layers, overlay_ids=overlay_ids, removed_ids=removed_all,
            scopes=scopes, scope_order=scope_order, kind=kind,
            build_ms=(time.perf_counter() - t0) * 1000.0,
        )
        self._maybe_start_background(entry, state, new_order)
        return state

    def _maybe_start_background(self, entry, state, row_order) -> None:
        """Schedule away-from-write-path maintenance (entry.build_lock held).

        Compaction (fresh base) when overlay/removed grow past the threshold;
        layer-chain maintenance (``_chain_maintenance_needed``: rebuild a
        heavily shadowed layer or merge an eligible adjacent pair); all are
        single-flight daemon workers that publish atomically later.
        """
        overlay_n = len(state.overlay_ids)
        removed_n = len(state.removed_ids)
        threshold = max(self.OVERLAY_COMPACT_MIN, int(self.OVERLAY_COMPACT_FRAC * len(row_order)))
        if (overlay_n > threshold or removed_n > threshold) and not entry.compacting:
            entry.compacting = True
            threading.Thread(
                target=self._compact_entry, args=(entry,), name="ledger-index-compact", daemon=True
            ).start()
        elif self._chain_maintenance_needed(state.layers) and not entry.merging:
            entry.merging = True
            threading.Thread(
                target=self._merge_entry, args=(entry,), name="ledger-index-merge", daemon=True
            ).start()

    def _compact_entry(self, entry) -> None:
        """Background compaction: rebuild a fresh base, publish atomically.

        A write that publishes while this build is running would otherwise be
        overwritten by the compaction publish (the new rows would vanish from
        the state until the next write), so the build only publishes when
        ``entry.write_gen`` is unchanged; otherwise the result is discarded and
        the next publish re-triggers compaction (the threshold still holds).
        """
        tmp = None
        try:
            if entry.cancel.is_set():
                return
            gen = entry.write_gen
            tmp = LedgerStore(self.path, force_branch=self._force_branch)
            with tmp._conn_lock:
                meta_now = tmp._meta_rows()
            order = [r["id"] for r in meta_now]
            meta_map = {r["id"]: self._meta_key(r) for r in meta_now}
            rows_map, tokens_map, base, index = tmp._full_state_from_db(order, meta_map)
            with entry.build_lock:
                old = entry.current
                if old is None or entry.cancel.is_set() or entry.write_gen != gen:
                    return
                self._publish_locked(
                    rows=rows_map, tokens=tokens_map, snapshot=meta_map,
                    row_order=order, index=index, base=base, layers=(),
                    overlay_ids=set(), removed_ids=set(), scopes=old.scopes,
                    scope_order=old.scope_order, kind="full",
                )
                entry.compactions += 1
        except Exception:
            pass
        finally:
            entry.compacting = False
            if tmp is not None:
                try:
                    tmp.close()
                except Exception:
                    pass

    def _publish_scope_state(self, key: tuple, built, *, bump_epoch: bool = False) -> None:
        """Publish a new state with one scope added (never mutates old scope maps)."""
        entry = self._entry
        with entry.build_lock:
            old = entry.current
            if old is None or old.index is None:
                return
            scopes = dict(old.scopes)
            order = [k for k in old.scope_order if k != key]
            scopes[key] = built
            order.append(key)
            evicted: list[tuple] = []
            while len(scopes) > self.MAX_SCOPE_CACHE:
                oldest = order.pop(0)
                scopes.pop(oldest, None)
                evicted.append(oldest)
            entry.current = IndexState(
                epoch=old.epoch + (1 if bump_epoch else 0),
                key=old.key, rows=old.rows, tokens=old.tokens,
                snapshot=old.snapshot, row_order=old.row_order, index=old.index,
                base=old.base, layers=old.layers, overlay_ids=old.overlay_ids,
                removed_ids=old.removed_ids, scopes=scopes, scope_order=tuple(order),
                built_at=old.built_at, build_ms=old.build_ms, kind="scope",
            )
            if bump_epoch:
                entry.epoch += 1
            if evicted:
                # Issue #8 (contract §4.3.1): an LRU eviction ALSO removes the
                # key from the prewarm request set - but only AFTER the new
                # state is published (the worker judges `missing` against the
                # published scopes; dropping it earlier races the publication).
                # Invalidation removals (_drop_scope/_clear_scopes/full
                # rebuild) deliberately keep the request set: prewarm must
                # rebuild those scopes.
                entry.discard_warm_scope_keys(evicted)
            if built is _EMPTY_SCOPE_INDEX:
                # B1 marker: remember the empty ready state (survives the LRU
                # evicting the marker itself - the snapshot still has 0 rows).
                entry.mark_empty_scope_ready(key)
            else:
                entry.discard_empty_scope_ready((key,))

    def _publish_built_global(
        self, rows_map, tokens, index, new_order, new_meta, *, kind: str = "full",
        count_build: bool = True,
    ) -> IndexState:
        """Install a fully built global index snapshot (prewarm worker)."""
        entry = self._entry
        with entry.build_lock:
            if entry.cancel.is_set():
                raise RuntimeError("cancelled")
            state = self._publish_locked(
                rows=rows_map, tokens=tokens, snapshot=new_meta, row_order=new_order,
                index=index, base=index, layers=(), overlay_ids=set(),
                removed_ids=set(), scopes={}, scope_order=(), kind=kind,
                count_build=count_build,
            )
            self._store_dirty = False
            return state

    def _meta_rows_for(self, ids: Sequence[str]) -> list[sqlite3.Row]:
        ids = [i for i in ids if i]
        if not ids:
            return []
        out: list[sqlite3.Row] = []
        with self._conn_lock:
            for k in range(0, len(ids), 400):
                chunk = ids[k : k + 400]
                ph = ",".join("?" for _ in chunk)
                out.extend(
                    self.conn.execute(
                        "SELECT id, kind, tags, token_branch, superseded_by, version"
                        f" FROM memories WHERE id IN ({ph})", chunk
                    ).fetchall()
                )
        return out

    def _compose_delta_layers(self, old, *, added, changed, removed, touched_order, tokens_map):
        """Shared layer-chain assembly for both write paths (hint delta + meta diff).

        Only the touched docs ``(added ∪ changed) − removed`` are indexed into
        ONE new layer; every older layer keeps its BM25 object untouched and is
        only shadowed by id set. Returns ``(layers, overlay_ids, removed_ids)``
        with ``overlay_ids`` = union of layer ids and disjoint from
        ``removed_ids``.
        """
        removed_set = set(removed)
        touched = [i for i in touched_order if i not in removed_set and i in tokens_map]
        shadow = set(touched) | removed_set
        layers: list[OverlayLayer] = []
        for layer in old.layers:
            # shadow() keeps the same object when nothing hit (merge identity
            # checks depend on it); otherwise it adjusts the ACTIVE stats only
            kept = layer.shadow(shadow)
            if kept is not None:
                layers.append(kept)
        if touched:
            built = retrieval.build_index(
                [(i, tokens_map[i]) for i in touched], force_branch=self._force_branch
            )
            layers.append(OverlayLayer.fresh(touched, built, old.epoch + 1))
        overlay_ids = frozenset().union(*(layer.ids for layer in layers)) if layers else frozenset()
        # - touched (added ∪ changed): a re-added/changed id is never both in
        # overlay_ids and removed_ids (invariant overlay_ids ∩ removed_ids == ∅)
        removed_ids = frozenset((set(old.removed_ids) | removed_set) - set(touched))
        return tuple(layers), overlay_ids, removed_ids

    def _merge_entry(self, entry) -> None:
        """Layer-chain maintenance worker (single-flight under ``entry.merging``).

        Passes in order, until ``_chain_maintenance_needed`` is false:
        (1) F4 rebuild - the OLDEST layer whose shadowed garbage is larger than
            ``union_n - len(ids)`` (the union padding can no longer reach its
            own doc count, so proximity would silently drop) is rebuilt from
            its active ids: ``shadowed == 0``, stats re-initialised from the
            same active tokens, ``kind="rebuild"``, ``entry.rebuilds += 1``;
        (2) merge - the NEWEST eligible adjacent pair ``2*|L[i+1]| >= |L[i]|``
            collapsed into one fresh layer: ``kind="merge"``,
            ``entry.merges += 1``.

        Both build outside all locks from the published ``state.tokens`` (no DB
        read, no re-tokenise) and publish under ``entry.build_lock`` only when
        the source layer(s) are still the same objects in the current state
        (identity check); otherwise the result is dropped and the loop retries
        against the new current. Never bumps ``build_count``; epoch advances
        once per publish; cancel/exception semantics are shared.
        """
        stop_rearm = False
        try:
            while not entry.cancel.is_set():
                st = entry.current
                if st is None or st.index is None:
                    return
                # ---- (1) F4: rebuild the oldest heavily shadowed layer -------
                union_n = sum(len(layer.ids) for layer in st.layers)
                target = next(
                    (layer for layer in st.layers
                     if len(layer.shadowed) > union_n - len(layer.ids)),
                    None,
                )
                if target is not None:
                    ids = [mid for mid in st.row_order if mid in target.ids]
                    if len(ids) != len(target.ids) or any(mid not in st.tokens for mid in ids):
                        stop_rearm = True  # inconsistent state: do not re-arm/spin
                        return
                    built = retrieval.build_index(
                        [(mid, st.tokens[mid]) for mid in ids],
                        force_branch=self._force_branch,
                    )
                    if entry.cancel.is_set():
                        return
                    with entry.build_lock:
                        if entry.cancel.is_set():
                            return
                        now = entry.current
                        if now is None or now.index is None:
                            return
                        if not any(layer is target for layer in now.layers):
                            continue  # shadowed again while building -> retry
                        fresh = OverlayLayer.fresh(ids, built, now.epoch + 1)
                        layers = tuple(
                            fresh if layer is target else layer for layer in now.layers
                        )
                        if not self._publish_layer_chain(now, layers, kind="rebuild"):
                            return
                        entry.rebuilds += 1
                    continue
                # ---- (2) merge the newest eligible adjacent pair -------------
                if not self._mergeable(st.layers):
                    return
                pick = None
                for i in range(len(st.layers) - 2, -1, -1):
                    cur_layer, next_layer = st.layers[i], st.layers[i + 1]
                    if 2 * len(next_layer.ids) >= len(cur_layer.ids):
                        pick = (cur_layer, next_layer)
                        break
                if pick is None:
                    return
                cur_layer, next_layer = pick
                ids = cur_layer.ids | next_layer.ids
                merged_ids = [mid for mid in st.row_order if mid in ids]
                if len(merged_ids) != len(ids) or any(mid not in st.tokens for mid in merged_ids):
                    stop_rearm = True  # inconsistent state: do not re-arm/spin
                    return
                built = retrieval.build_index(
                    [(mid, st.tokens[mid]) for mid in merged_ids],
                    force_branch=self._force_branch,
                )
                if entry.cancel.is_set():
                    return
                with entry.build_lock:
                    if entry.cancel.is_set():
                        return
                    now = entry.current
                    if now is None or now.index is None:
                        return
                    if not (any(layer is cur_layer for layer in now.layers)
                            and any(layer is next_layer for layer in now.layers)):
                        continue  # shadowed while building -> retry on the new current
                    merged = OverlayLayer.fresh(merged_ids, built, now.epoch + 1)
                    layers = tuple(
                        merged if layer is cur_layer else layer
                        for layer in now.layers if layer is not next_layer
                    )
                    if not self._publish_layer_chain(now, layers, kind="merge"):
                        return
                    entry.merges += 1
        except Exception:
            pass
        finally:
            # Publish paths check entry.merging under build_lock; a write that
            # slipped in while this worker was exiting saw merging=True (no new
            # spawn), so re-arm under the same lock when the chain is still long.
            with entry.build_lock:
                entry.merging = False
                now = entry.current
                rearm = (
                    not stop_rearm
                    and not entry.cancel.is_set()
                    and now is not None
                    and now.index is not None
                    and self._chain_maintenance_needed(now.layers)
                )
                if rearm:
                    entry.merging = True
            if rearm:
                threading.Thread(
                    target=self._merge_entry, args=(entry,), name="ledger-index-merge", daemon=True
                ).start()

    def _publish_layer_chain(self, now, layers, *, kind: str) -> bool:
        """Publish a background layer-chain maintenance state (merge|rebuild).

        Caller holds ``entry.build_lock`` and has already identity-checked the
        source layer(s). overlay_ids is the union of layer ids; rows / tokens /
        snapshot / row_order / removed_ids / scopes carry over unchanged;
        ``build_count`` is not bumped (epoch +1 only). False when cancelled."""
        entry = self._entry
        if now is None or now.index is None or entry.cancel.is_set():
            return False
        overlay_ids = frozenset().union(*(layer.ids for layer in layers)) if layers else frozenset()
        index = CombinedIndex(base=now.base, layers=layers, overlay_ids=overlay_ids,
                              removed_ids=now.removed_ids)
        self._publish_locked(
            rows=now.rows, tokens=now.tokens, snapshot=now.snapshot,
            row_order=now.row_order, index=index, base=now.base,
            layers=layers, overlay_ids=overlay_ids, removed_ids=now.removed_ids,
            scopes=now.scopes, scope_order=now.scope_order, kind=kind,
        )
        return True

    def _publish_hint_delta(self, added, changed, removed) -> bool:
        """Fast publish-on-write for known row deltas (no full meta scan)."""
        entry = self._entry
        old = entry.current
        if old is None or old.index is None:
            return False
        added = list(dict.fromkeys(i for i in (added or []) if i))
        changed = list(dict.fromkeys(i for i in (changed or []) if i))
        removed = list(dict.fromkeys(i for i in (removed or []) if i))
        order = [i for i in old.row_order if i not in removed]
        order.extend(i for i in added if i not in order)
        if len(order) <= self.SMALL_STATE_REBUILD_ROWS:
            return False  # small stores rebuild fresh for bit-for-bit parity
        snapshot = dict(old.snapshot or {})
        rows_map = dict(old.rows)
        tokens_map = dict(old.tokens)
        for rid in removed:
            snapshot.pop(rid, None)
            rows_map.pop(rid, None)
            tokens_map.pop(rid, None)
        meta_new = {r["id"]: self._meta_key(r) for r in self._meta_rows_for([*added, *changed])}
        for mid, meta in meta_new.items():
            snapshot[mid] = meta
        touched = [*added, *changed]
        fetched = self._fetch_rows(touched) if touched else {}
        stored = self._fetch_tokens(touched) if touched else {}
        index_fn, _ = retrieval.tokenizers(self._force_branch)
        recomputed: list[tuple[str, list[str]]] = []
        for mid in touched:
            mem = fetched.get(mid)
            if mem is not None:
                rows_map[mid] = mem
            tok_str, tok_branch = stored.get(mid, ("", ""))
            if tok_str and tok_branch == self._branch:
                tokens_map[mid] = tok_str.split()
            elif mem is not None:
                toks = index_fn(mem.index_text or mem.text)
                tokens_map[mid] = toks
                recomputed.append((mid, toks))
        if recomputed:
            try:
                self._persist_tokens(recomputed)
            except Exception:
                pass
        layers, overlay_ids, removed_all = self._compose_delta_layers(
            old, added=added, changed=changed, removed=removed,
            touched_order=[*added, *changed], tokens_map=tokens_map,
        )
        # drop scopes affected by the delta; untouched scope indexes stay
        scopes = {}
        scope_order = []
        old_meta = old.snapshot or {}
        for key in old.scopes:
            tags_key, kinds_key = key
            drop = False
            for rid in removed:
                if rid in old_meta and self._meta_in_scope(old_meta[rid], tags_key, kinds_key):
                    drop = True
                    break
            if not drop:
                for cid in [*added, *changed]:
                    meta = snapshot.get(cid)
                    if meta is not None and self._meta_in_scope(meta, tags_key, kinds_key):
                        drop = True
                        break
            if not drop:
                scopes[key] = old.scopes[key]
                scope_order.append(key)
        index = CombinedIndex(base=old.base, layers=layers, overlay_ids=overlay_ids,
                              removed_ids=removed_all)
        state = self._publish_locked(
            rows=rows_map, tokens=tokens_map, snapshot=snapshot, row_order=order,
            index=index, base=old.base, layers=layers, overlay_ids=overlay_ids,
            removed_ids=removed_all, scopes=scopes, scope_order=scope_order,
            kind="overlay" if (added or changed) and not removed else "incremental",
        )
        self._maybe_start_background(entry, state, order)
        return True

    def mark_dirty(self, *, added=None, changed=None, removed=None) -> None:
        """Publish a new immutable IndexState after a committed memory write.

        epoch advances once per publish (never on a mere dirty mark); the base
        BM25 is never mutated in place. Known-delta writers (single add /
        explicit delete) pass ids and take the scan-free overlay path; other
        writers fall back to the full meta diff (small stores rebuild a fresh
        base for bit-for-bit parity).
        """
        entry = self._entry
        entry.write_gen += 1
        # lock order everywhere: connection lock -> entry.build_lock
        with self._conn_lock:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
            with entry.build_lock:
                hint_ok = False
                if (added or changed or removed) and self._publish_hint_delta(added, changed, removed):
                    hint_ok = True
                if not hint_ok:
                    meta_rows = self._meta_rows()
                    self._publish_from_meta(meta_rows, dv, reason="local")
                self._store_dirty = False
                self._synced_epoch = entry.epoch
                self._pending_sync_kind = "full" if entry.last_publish_kind == "full" else "incremental"
                self._pending_dirty_kind = "local"
        self._dv_seen = dv

    def backup_paths(self) -> list[str]:
        from core.paths import backup_paths

        return backup_paths(self.path)

    # -- write --------------------------------------------------------------

    @_locked
    def add(
        self,
        *,
        kind: str,
        tags: Sequence[str],
        text: str,
        index_text: str | None = None,
        project: str | None = None,
        cwd: str | None = None,
        profile: str | None = None,
        session_id: str | None = None,
        source: str = "tool",
        valid_from: str | None = None,
        valid_to: str | None = None,
        known_from: str | None = None,
        weight: float = 0.5,
        memory_id: str | None = None,
        created_at: str | None = None,
        dedupe: bool = False,
    ) -> Memory:
        """Insert one memory. ``kind`` and ``tags`` are mandatory, no defaults."""
        kind_n = normalize_kind(kind)
        tags_n = normalize_tags(tags)
        if source not in SOURCES:
            raise TaxonomyError(f"unknown source {source!r}; expected {SOURCES}")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        if len(text) > MAX_CONTENT_CHARS:
            raise ValueError(
                f"text is {len(text)} chars, over MAX_CONTENT_CHARS={MAX_CONTENT_CHARS}"
            )
        now = _now()
        chash = content_hash(text)
        with self.tx() as conn:
            if dedupe:
                hit = conn.execute(
                    "SELECT id FROM memories WHERE content_hash = ?"
                    " AND superseded_by IS NULL LIMIT 1",
                    (chash,),
                ).fetchone()
                if hit is not None:
                    self.mark_dirty()
                    existing = self.get(hit["id"])
                    assert existing is not None
                    return existing
            mid = memory_id or uuid.uuid4().hex
            index_fn, _ = retrieval.tokenizers(self._force_branch)
            tokens = index_fn(index_text or text)
            conn.execute(
                f"INSERT INTO memories ({_MEMORY_COLS})"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    kind_n,
                    text,
                    index_text,
                    " ".join(tags_n),
                    project,
                    cwd,
                    profile,
                    session_id,
                    source,
                    valid_from,
                    valid_to,
                    known_from or now,
                    None,
                    None,
                    float(weight),
                    0,
                    chash,
                    1,
                    " ".join(tokens),
                    created_at or now,
                ),
            )
            conn.execute("UPDATE memories SET token_branch = ? WHERE id = ?", (self._branch, mid))
        self.mark_dirty(added=[mid])
        mem = self.get(mid)
        assert mem is not None
        return mem

    # -- read ---------------------------------------------------------------

    @_locked
    def get(self, memory_id: str) -> Memory | None:
        row = self.conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        return _row_to_memory(row) if row is not None else None

    @_locked
    def live_rows(self) -> list[Memory]:
        """Current (non-superseded) rows — read-only helper for diagnostics."""
        return [m for m in self._select_rows() if not m.superseded_by]

    @_locked
    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    @property
    def branch(self) -> str:
        """Active tokenizer branch (single source of truth for obs df too)."""
        return self._branch

    def _select_rows(self) -> list[Memory]:
        rows = self.conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories ORDER BY rowid"
        ).fetchall()
        return [_row_to_memory(r) for r in rows]

    # -- index maintenance (P0-1/P0-2/P0-3) --------------------------------

    PREWARM_CHUNK = 8  # docs per GIL yield in the prewarm thread
    YIELD_INTERVAL_S = 0.01  # time-based yield cap (large rows: count alone is not enough)
    MAX_SCOPE_CACHE = 16  # V1: LRU cap on cached scope BM25 indexes
    CANDIDATE_YIELD_EVERY = 64  # candidate-loop yield cadence (search path)
    SNAPSHOT_CHUNK = 400  # rows per connection-lock hold in the prewarm snapshot

    def _meta_rows(self) -> list[sqlite3.Row]:
        """Row metadata WITHOUT the tokens blob, in rowid order (P1-cheap).

        ``tokens`` is the bulk column (12MB+ at 5k rows); it is only fetched
        for the ids that actually changed (``_fetch_tokens``).
        """
        return self.conn.execute(
            "SELECT id, kind, tags, token_branch, superseded_by, version"
            " FROM memories ORDER BY rowid"
        ).fetchall()

    @staticmethod
    def _meta_key(row: sqlite3.Row) -> tuple:
        # (kind, tags, superseded_by, version, token_branch); tokens excluded
        return (
            row["kind"],
            row["tags"],
            row["superseded_by"],
            int(row["version"]),
            row["token_branch"] or "",
        )

    def _fetch_tokens(self, ids: Sequence[str]) -> dict[str, tuple[str, str]]:
        """(tokens, token_branch) for the given ids only — chunked, small."""
        out: dict[str, tuple[str, str]] = {}
        ids = [i for i in ids if i]
        with self._conn_lock:
            for k in range(0, len(ids), 400):
                chunk = ids[k : k + 400]
                ph = ",".join("?" for _ in chunk)
                for row in self.conn.execute(
                    f"SELECT id, tokens, token_branch FROM memories WHERE id IN ({ph})",
                    chunk,
                ).fetchall():
                    out[row["id"]] = (row["tokens"] or "", row["token_branch"] or "")
        return out

    def _ensure_index(self, *, build_sink: list[float] | None = None) -> None:
        """Bring the in-memory index/caches in sync with SQLite.

        ``build_sink`` (list) receives the synchronous build/rebuild ms.
        """
        if getattr(self._tls, "skip_sync", False):
            return
        st = self._entry.current
        if st is None or st.index is None:
            self._prewarm_once([])
        ms = self._sync_index()
        if ms == 0.0 and self._build_ms_carry > 0.0:
            ms = self._build_ms_carry
        self._build_ms_carry = 0.0
        if build_sink is not None:
            build_sink.append(ms)

    @staticmethod
    def _scope_key(tags: Sequence[str] | None, kinds: Sequence[str] | None) -> tuple:
        norm_tags = (
            tuple(sorted({normalize_tag(t) for t in tags})) if tags is not None else None
        )
        kind_key = tuple(sorted(kinds)) if kinds is not None else None
        return (norm_tags, kind_key)

    def _normalize_scope_keys(
        self, scopes: Sequence[tuple[Sequence[str] | None, Sequence[str] | None]]
    ) -> list[tuple]:
        out: list[tuple] = []
        seen: set[tuple] = set()
        for tags, kinds in scopes or ():
            key = self._scope_key(tags, kinds)
            if key != (None, None) and key not in seen:
                seen.add(key)
                out.append(key)
        return out

    def _cache_scope(self, key: tuple, index) -> None:
        self._publish_scope_state(key, index, bump_epoch=False)

    def _touch_scope(self, key: tuple) -> None:
        """LRU touch without mutating the published state in place."""
        entry = self._entry
        old = entry.current
        if old is None or key not in old.scopes:
            return
        order = [k for k in old.scope_order if k != key]
        order.append(key)
        entry.current = IndexState(
            epoch=old.epoch, key=old.key, rows=old.rows, tokens=old.tokens,
            snapshot=old.snapshot, row_order=old.row_order, index=old.index,
            base=old.base, layers=old.layers, overlay_ids=old.overlay_ids,
            removed_ids=old.removed_ids, scopes=old.scopes, scope_order=tuple(order),
            built_at=old.built_at, build_ms=old.build_ms, kind=old.kind,
        )

    def _drop_scope(self, key: tuple) -> None:
        entry = self._entry
        with entry.build_lock:
            old = entry.current
            if old is None:
                return
            entry.discard_empty_scope_ready((key,))
            scopes = {k: v for k, v in old.scopes.items() if k != key}
            order = tuple(k for k in old.scope_order if k != key)
            entry.current = IndexState(
                epoch=old.epoch, key=old.key, rows=old.rows, tokens=old.tokens,
                snapshot=old.snapshot, row_order=old.row_order, index=old.index,
                base=old.base, layers=old.layers, overlay_ids=old.overlay_ids,
                removed_ids=old.removed_ids, scopes=scopes, scope_order=order,
                built_at=old.built_at, build_ms=old.build_ms, kind=old.kind,
            )

    def _clear_scopes(self) -> None:
        entry = self._entry
        with entry.build_lock:
            old = entry.current
            if old is None:
                return
            entry.clear_empty_scope_ready()
            entry.current = IndexState(
                epoch=old.epoch, key=old.key, rows=old.rows, tokens=old.tokens,
                snapshot=old.snapshot, row_order=old.row_order, index=old.index,
                base=old.base, layers=old.layers, overlay_ids=old.overlay_ids,
                removed_ids=old.removed_ids, scopes={}, scope_order=(),
                built_at=old.built_at, build_ms=old.build_ms, kind=old.kind,
            )

    def _classify(self, new_order, new_meta, old_meta, old_order) -> dict:
        """Classify the delta between the snapshot and the current DB rows."""
        added = [i for i in new_order if i not in old_meta]
        removed = [i for i in old_order if i not in new_meta]
        changed = [i for i in new_order if i in old_meta and new_meta[i] != old_meta[i]]
        surviving_new = [i for i in new_order if i in old_meta]
        old_surviving = [i for i in old_order if i in new_meta]
        order_ok = surviving_new == old_surviving and (
            not added or new_order[-len(added) :] == added
        )
        stale_unbranched = [
            i for i in new_order
            if i not in changed and i in old_meta and new_meta[i][4] != self._branch
        ]
        branch_switch = (
            any(old_meta[i][4] != self._branch for i in old_meta)
            or any(i in old_meta and new_meta[i][4] != old_meta[i][4] for i in changed)
            or bool(stale_unbranched)
        )
        return {
            "added": added,
            "removed": removed,
            "changed": changed,
            "order_ok": order_ok,
            "branch_switch": branch_switch,
        }

    def _plan_sync(self) -> str:
        """Peek what the next sync would do: 'clean' | 'incremental' | 'full'."""
        entry = self._entry
        st = entry.current
        with self._conn_lock:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
        if st is None or st.index is None:
            return "full"
        if self._pending_sync_kind is not None:
            return "full" if self._pending_sync_kind == "full" else "incremental"
        if st.epoch != self._synced_epoch or self._store_dirty or dv != self._dv_seen:
            return "full" if st.kind == "full" else "incremental"
        return "clean"

    def _coerce_prepare(
        self,
        value: Any,
        scopes: Sequence[tuple[Sequence[str] | None, Sequence[str] | None]],
    ) -> PrepareOutcome:
        """Accept a real ``PrepareOutcome`` or a legacy bool (monkeypatched
        ``prepare`` returning True/False)."""
        if isinstance(value, PrepareOutcome):
            return value
        requested = tuple(self._normalize_scope_keys(scopes))
        if value:
            return PrepareOutcome(True, frozenset(requested), requested, False, 0.0)
        return PrepareOutcome(False, frozenset(), requested, True, 0.0)

    def _prepare_wait(
        self,
        warm_wait_ms: float | None,
        scopes: Sequence[tuple[Sequence[str] | None, Sequence[str] | None]],
        *,
        entry_deadline: float | None = None,
    ) -> PrepareOutcome:
        """Wait for the background prewarm within the (capped) budget.

        Two-phase: the global index is installed first, so a timeout after the
        global install returns ``global_ready=True`` with the scopes that are
        ready so far (the caller degrades only the un-ready tiers). The wait
        deadline is ``min(warm_wait_ms, entry_deadline)``.

        Budget/lock discipline (batch2c): ONE ``_plan_sync`` SQL probe before
        the loop; the loop body only reads in-memory flags (``_index`` /
        ``_dirty`` / ``_warming`` / ``_scope_cache`` / the warm Event) and
        never runs SQL. The deadline is checked before every blocking call
        (``start_prewarm`` / ``wait_warm`` / the short retry pause), so the
        worst-case overshoot is one 20ms wait slice — not an unbounded SQL
        probe. The method NEVER takes ``_search_lock`` (callers may run inside
        ``tx()``; lock order is search -> conn).
        """
        started = time.perf_counter()
        entry = self._entry
        requested = tuple(self._normalize_scope_keys(scopes))
        if getattr(self._tls, "search_depth", 0) > 0:
            # Nested call inside a held search section: the outer call already
            # waited and owns the lock, so what it requested is ready.
            return PrepareOutcome(True, frozenset(requested), requested, False, 0.0)
        if requested:
            self._entry.add_warm_scope_keys(requested)
        budget_ms = resolve_warm_wait_ms(warm_wait_ms)
        deadline = (started + budget_ms / 1000.0) if budget_ms > 0 else None
        if entry_deadline is not None:
            deadline = entry_deadline if deadline is None else min(deadline, entry_deadline)

        # Single SQL probe (may itself be delayed by GIL contention, but it is
        # counted inside the deadline because the deadline is absolute).
        idx_before = self._index
        plan = self._plan_sync()
        global_ready = plan != "full"

        scope_cap_s = float(SCOPE_WAIT_CAP_MS) / 1000.0
        global_ready_at: float | None = None

        def observe() -> frozenset:
            """Refresh in-memory readiness (no SQL) and return ready scopes."""
            nonlocal global_ready, global_ready_at
            if not global_ready and self._index is not None and not self._dirty:
                # a published (immutable) global state exists, either from the
                # phase-1 worker install or from publish-on-write
                global_ready = True
            if global_ready and global_ready_at is None:
                global_ready_at = time.perf_counter()
            cached = frozenset(k for k in requested if k in self._scope_cache)
            if len(cached) == len(requested):
                return cached
            # B1 empty ready markers stay ready even after the LRU evicted the
            # marker from scope_cache (see Entry.empty_scope_ready).
            empty_now = entry.empty_scope_ready_snapshot()
            return cached | frozenset(k for k in requested if k in empty_now)

        def active_deadline() -> float | None:
            """Wait deadline in force right now (contract B2 layering).

            Before the global index is ready the full prepare ceiling applies
            (global readiness is the only switch between evidence and the
            zero-evidence degrade). Once global IS ready, waiting for the
            remaining scope indexes is capped at ``SCOPE_WAIT_CAP_MS`` extra:
            ``min(global_ready_at + SCOPE_WAIT_CAP_MS, prepare deadline)``.
            """
            if deadline is None:
                return None
            if global_ready and global_ready_at is not None:
                return min(deadline, global_ready_at + scope_cap_s)
            return deadline

        def build(timed_out: bool, ready: frozenset) -> PrepareOutcome:
            return PrepareOutcome(
                global_ready,
                ready,
                requested,
                timed_out,
                round((time.perf_counter() - started) * 1000.0, 3),
            )

        while True:
            ready = observe()
            if global_ready and len(ready) == len(requested):
                return build(False, ready)
            cur_deadline = active_deadline()
            remaining = None if cur_deadline is None else cur_deadline - time.perf_counter()
            if remaining is not None and remaining <= 0.0:
                return build(True, ready)
            if not self._warming:
                self.start_prewarm(scopes)
                cur_deadline = active_deadline()
                remaining = None if cur_deadline is None else cur_deadline - time.perf_counter()
                ready = observe()
                if global_ready and len(ready) == len(requested):
                    return build(False, ready)
                if remaining is not None and remaining <= 0.0:
                    return build(True, ready)
            wait_s = 0.02 if remaining is None else min(0.02, remaining)
            progressed = self.wait_warm(timeout=wait_s)
            ready = observe()
            if global_ready and len(ready) == len(requested):
                return build(False, ready)
            if (
                global_ready
                and not self._warming
                and entry.warm_scope_keys_snapshot() <= frozenset(self._scope_cache)
            ):
                # Issue #8: the worker is idle and every key of the request
                # set is already cached, so the remaining requested keys can
                # never become ready (more scopes requested than
                # MAX_SCOPE_CACHE: the LRU evicted them out of the request
                # set). Degrade NOW as partial-ready instead of re-spawning
                # the worker in an eviction storm.
                return build(len(ready) < len(requested), ready)
            cur_deadline = active_deadline()
            if cur_deadline is not None and time.perf_counter() >= cur_deadline:
                return build(True, ready)
            if progressed and not self._warming and remaining is not None:
                # Worker ended without covering the request: do not spin.
                pause = min(0.005, max(0.0, cur_deadline - time.perf_counter()))
                if pause > 0.0:
                    time.sleep(pause)

    def prepare(
        self,
        warm_wait_ms: float | None = None,
        scopes: Sequence[tuple[Sequence[str] | None, Sequence[str] | None]] = (),
        *,
        entry_deadline: float | None = None,
        detail: bool = False,
    ) -> bool | PrepareOutcome:
        """Make sure the search can run without building any index in-request.

        P2/#3b: a full rebuild (first load, physical delete, token-branch
        switch) AND any missing scope BM25 (new tags/kinds combination) are
        built by the background single-flight prewarm worker (chunked,
        GIL-yielding; global index installed first, scopes cached one by one);
        the request thread waits here — outside both locks — up to the
        warm-wait budget (capped by the caller's entry deadline) and otherwise
        returns a falsy outcome so the caller degrades (``deadline_hit=1``).
        Incremental deltas are ms-level and applied in-request (``build_ms``),
        clean caches return at once.

        Returns bool by default; ``detail=True`` returns ``PrepareOutcome``
        (``global_ready`` + ``ready_scopes`` + ``timed_out``).
        """
        result = self._prepare_wait(warm_wait_ms, scopes, entry_deadline=entry_deadline)
        return result if detail else bool(result)

    def _entry_bounds(
        self, started: float, entry_budget_ms: float | None
    ) -> tuple[float | None, float]:
        """(entry deadline, global reserve seconds) for one search entry."""
        budget = resolve_entry_budget_ms(entry_budget_ms)
        if budget <= 0:
            return None, 0.0
        reserve_ms = min(ENTRY_GLOBAL_RESERVE_MS, budget / 2.0)
        return started + budget / 1000.0, reserve_ms / 1000.0

    def _sync_index(self, *, lock_held: bool = False) -> float:
        """Adopt/refresh the published IndexState; never mutates a state."""
        entry = self._entry
        with self._conn_lock:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
        st = entry.current
        if (
            st is not None
            and st.epoch == self._synced_epoch
            and dv == self._dv_seen
            and not self._store_dirty
        ):
            self._last_state = st
            if self._pending_sync_kind is not None:
                self._last_sync_kind = self._pending_sync_kind
                self._last_dirty_kind = self._pending_dirty_kind or "none"
                self._pending_sync_kind = None
                self._pending_dirty_kind = None
                ms = 0.05
                self._build_ms_carry += ms
                return ms
            return 0.0
        t0 = time.perf_counter()
        if (
            st is not None
            and st.index is not None
            and not self._store_dirty
            and dv == self._dv_seen
        ):
            # Another store in this process already published a newer state AND
            # this connection saw no external commit since the last sync.
            # Without the ``dv == self._dv_seen`` guard a warm store silently
            # adopted a stale published state after an out-of-process write
            # (cron archiver / service / another Hermes process) and the new
            # rows stayed invisible until restart (issue #1 claim 4).
            self._last_sync_kind = (
                "incremental" if st.kind in ("incremental", "overlay") else "full"
            )
            self._last_dirty_kind = (
                "local" if entry.last_writer == self._writer_token else "external"
            )
            self._synced_epoch = st.epoch
            self._dv_seen = dv
            self._last_state = st
            self._pending_sync_kind = None
            self._pending_dirty_kind = None
            ms = max(0.001, (time.perf_counter() - t0) * 1000.0)
            self._build_ms_carry += ms
            return ms
        # rollback dirty or an out-of-process write: republish from SQLite
        # (lock order: conn before build_lock; never hold build_lock while
        # waiting for a store lock)
        with self._conn_lock:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
            meta_rows = self._meta_rows()
        if lock_held:
            was_local = self._store_dirty
            epoch_before = entry.epoch
            prev_synced = self._synced_epoch
            self._publish_from_meta(meta_rows, dv, reason="local" if was_local else "external")
            self._store_dirty = False
            st_now = entry.current
            if entry.epoch == epoch_before and (st_now is None or st_now.epoch == prev_synced):
                # no meta change (ledger/watermark/tokens-only external write):
                # nothing published and no newer shared state -> clean
                self._last_dirty_kind = "none"
                self._last_sync_kind = "clean"
            else:
                writer = getattr(st_now, "last_writer", None)
                self._last_dirty_kind = (
                    "local" if (was_local or writer == self._writer_token) else "external"
                )
                self._last_sync_kind = (
                    "incremental" if entry.last_publish_kind in ("incremental", "overlay") else "full"
                )
            self._pending_sync_kind = None
            self._pending_dirty_kind = None
            self._synced_epoch = entry.epoch
            self._last_state = entry.current
        else:
            with entry.build_lock:
                was_local = self._store_dirty
                epoch_before = entry.epoch
                prev_synced = self._synced_epoch
                self._publish_from_meta(meta_rows, dv, reason="local" if was_local else "external")
                self._store_dirty = False
                st_now = entry.current
                if entry.epoch == epoch_before and (st_now is None or st_now.epoch == prev_synced):
                    self._last_dirty_kind = "none"
                    self._last_sync_kind = "clean"
                else:
                    writer = getattr(st_now, "last_writer", None)
                    self._last_dirty_kind = (
                        "local" if (was_local or writer == self._writer_token) else "external"
                    )
                    self._last_sync_kind = (
                        "incremental" if entry.last_publish_kind in ("incremental", "overlay") else "full"
                    )
                self._pending_sync_kind = None
                self._pending_dirty_kind = None
                self._synced_epoch = entry.epoch
                self._last_state = entry.current
        self._dv_seen = dv
        ms = max(0.001, (time.perf_counter() - t0) * 1000.0)
        self._build_ms_carry += ms
        return ms

    def _refresh_read_state(self, entry_deadline, hard_deadline):
        """Refresh this store's read state, waiting on entry.build_lock.

        Returns (stale_state, lock_wait_ms, zero_evidence):
          * clean published state: no lock, (None, 0, False);
          * refresh needed: acquire entry.build_lock with the remaining entry
            budget (minus the scoring quota), adopt/publish, release;
          * lock timeout with a previously observed state: use that STALE
            frozen state (caller forces deadline_hit=1, warm_ready=0);
          * lock timeout and never observed any state: zero evidence.
        """
        entry = self._entry
        # lock order: conn lock -> entry.build_lock (same as mark_dirty)
        with self._conn_lock:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
            st = entry.current
            if st is None:
                return None, 0.0, True
            needs_refresh = (
                st.epoch != self._synced_epoch or dv != self._dv_seen or self._store_dirty
            )
            if not needs_refresh:
                self._last_state = st
                return None, 0.0, False
            timeout = 0.0
            if entry_deadline is not None:
                hard = hard_deadline if hard_deadline is not None else entry_deadline
                timeout = max(
                    0.0, hard - time.perf_counter() - DEGRADED_SCORE_QUOTA_MS / 1000.0
                )
            t0 = time.perf_counter()
            if timeout > 0.0:
                ok = entry.build_lock.acquire(timeout=timeout)
            else:
                ok = entry.build_lock.acquire(blocking=False)
            wait_ms = (time.perf_counter() - t0) * 1000.0
            if ok:
                try:
                    self._sync_index(lock_held=True)
                    chosen = entry.current or self._last_state
                    if chosen is not None:
                        self._last_state = chosen
                    return None, wait_ms, chosen is None
                finally:
                    entry.build_lock.release()
            stale = self._last_state or entry.current
            if stale is None:
                return None, wait_ms, True
            self._tls.skip_sync = True
            return stale, wait_ms, False

    def _fetch_rows(self, ids: Sequence[str]) -> dict[str, Memory]:
        out: dict[str, Memory] = {}
        ids = [i for i in ids if i]
        with self._conn_lock:
            for k in range(0, len(ids), 400):
                chunk = ids[k : k + 400]
                ph = ",".join("?" for _ in chunk)
                for row in self.conn.execute(
                    f"SELECT {_MEMORY_COLS} FROM memories WHERE id IN ({ph})", chunk
                ).fetchall():
                    out[row["id"]] = _row_to_memory(row)
        return out

    def _persist_tokens(self, items: list[tuple[str, list[str]]]) -> None:
        # chunked so a bulk re-tokenise never holds the connection lock / GIL
        # for one long transaction
        rows = [(" ".join(toks), self._branch, mid) for mid, toks in items]
        for k in range(0, len(rows), 400):
            with self.tx() as conn:
                conn.executemany(
                    "UPDATE memories SET tokens = ?, token_branch = ? WHERE id = ?",
                    rows[k : k + 400],
                )

    def _load_tokens(self, branch: str | None = None) -> dict[str, list[str]]:
        """Stored tokens, only for rows written under the active branch (A17).

        ``memories.tokens`` is frozen at write time; the two interpreters on this
        machine run different branches (system python has jieba, the Hermes venv
        does not), so a row written by one branch must be re-tokenised when read
        by the other instead of silently matching nothing.
        """
        out: dict[str, list[str]] = {}
        want = branch or self._branch
        for row in self.conn.execute(
            "SELECT id, tokens, token_branch FROM memories"
        ).fetchall():
            if row["tokens"] and (row["token_branch"] or "") == want:
                out[row["id"]] = row["tokens"].split()
        return out

    def _current(self, memory_id: str) -> str | None:
        """Follow the supersede chain to the current row; visited set breaks cycles."""
        seen: set[str] = set()
        mid: str | None = memory_id
        while mid is not None and mid not in seen:
            seen.add(mid)
            mem = self._rows.get(mid)
            if mem is None:
                return None
            if not mem.superseded_by:
                return mid
            mid = mem.superseded_by
        return None

    @staticmethod
    def _meta_in_scope(meta: tuple, tags_key: tuple | None, kinds_key: tuple | None) -> bool:
        if kinds_key is not None and meta[0] not in kinds_key:
            return False
        if tags_key is not None:
            row_tags = meta[1].split()
            if not any(t in tags_key for t in row_tags):
                return False
        return True

    def _invalidate(self, meta_rows: list[sqlite3.Row], dv: int) -> None:
        """Single invalidation / incremental-maintenance entry point (P0-2).

        - first snapshot or token-branch switch -> one conservative full
          rebuild (the only place a full rebuild of the global index is allowed
          for growth; scope caches are cleared only here / on branch switch);
        - removed rows (vendor BM25 has no remove) -> rebuild the global index
          and drop only the scope cache keys the removed rows belonged to;
          unaffected scope caches are updated incrementally;
        - otherwise added rows use vendor ``add_document`` and changed rows
          ``set_document`` on the global index and on every cached scope index
          that can absorb the change; a scope cache that would require a
          removal (row left its tag/kind scope) or an out-of-order append is
          dropped and rebuilt lazily on next use.
        """
        new_order = [r["id"] for r in meta_rows]
        new_meta = {r["id"]: self._meta_key(r) for r in meta_rows}
        old_meta = self._snapshot
        old_order = self._row_order
        pending = self._write_gen != self._synced_gen
        writer = getattr(self._state, "last_writer", None)
        local_dirty = pending and (writer is None or writer == self._writer_token)
        external_dirty = (
            (pending and writer is not None and writer != self._writer_token)
            or (self._data_version is not None and dv != self._data_version)
        )
        self._last_dirty_kind = (
            "both" if local_dirty and external_dirty
            else "local" if local_dirty
            else "external" if external_dirty
            else "none"
        )
        if self._index is None or old_meta is None:
            self._full_rebuild(new_order, new_meta, dv, clear_scopes=True)
            return
        info = self._classify(new_order, new_meta, old_meta, old_order)
        added = info["added"]
        removed = info["removed"]
        changed = info["changed"]
        order_ok = info["order_ok"]
        if not added and not removed and not changed:
            # ledger/watermark writes or a rolled-back tx touched the dirty
            # flag only: the memories snapshot is unchanged.
            self._data_version = dv
            self._dirty = False
            self._last_sync_kind = "clean"
            self._synced_gen = self._write_gen
            return
        if info["branch_switch"]:
            self._full_rebuild(new_order, new_meta, dv, clear_scopes=True)
            return
        if removed or not order_ok:
            self._full_rebuild(
                new_order, new_meta, dv, clear_scopes=False,
                scope_ops=(added, changed, removed, old_meta, new_meta),
            )
            return

        # ---- incremental path: no removals, append-only order --------------
        touched_ids = list(dict.fromkeys([*added, *changed]))
        fetched = self._fetch_rows(touched_ids) if touched_ids else {}
        stored_tokens = self._fetch_tokens(touched_ids) if touched_ids else {}
        index_fn, _ = retrieval.tokenizers(self._force_branch)
        tokens_map: dict[str, list[str]] = {}
        recomputed: list[tuple[str, list[str]]] = []
        for i in touched_ids:
            meta = new_meta[i]
            tok_str, tok_branch = stored_tokens.get(i, ("", ""))
            if tok_str and tok_branch == self._branch:
                tokens_map[i] = tok_str.split()
            else:
                mem = fetched.get(i)
                if mem is None:
                    self._full_rebuild(new_order, new_meta, dv, clear_scopes=True)
                    return
                toks = index_fn(mem.index_text or mem.text)
                tokens_map[i] = toks
                recomputed.append((i, toks))
                new_meta[i] = (meta[0], meta[1], meta[2], meta[3], self._branch)
        if recomputed:
            self._persist_tokens(recomputed)

        # token-changed set: compare against the live token cache BEFORE it is
        # mutated (snapshot no longer carries the tokens blob)
        token_changed = {
            i for i in touched_ids
            if i in added or tokens_map[i] != self._tokens.get(i)
        }
        index = self._index
        ok = index is not None
        if ok:
            for i in added:
                self._rows[i] = fetched[i]
                self._tokens[i] = tokens_map[i]
                if not index.add_document(i, tokens_map[i]):
                    ok = False
                    break
        if ok:
            for i in changed:
                self._rows[i] = fetched[i]
                self._tokens[i] = tokens_map[i]
                if i in token_changed:
                    if not index.set_document(i, tokens_map[i]):
                        ok = False
                        break
        if not ok:
            self._full_rebuild(new_order, new_meta, dv, clear_scopes=True)
            return

        self._update_scope_caches(
            added, changed, [], old_meta, new_meta, tokens_map,
            token_changed=token_changed,
        )
        self._row_order = new_order
        self._snapshot = new_meta
        self._data_version = dv
        self._dirty = False
        self._last_sync_kind = "incremental"
        self._synced_gen = self._write_gen

    def _update_scope_caches(
        self,
        added: Sequence[str],
        changed: Sequence[str],
        removed: Sequence[str],
        old_meta: dict[str, tuple],
        new_meta: dict[str, tuple],
        tokens_map: dict[str, list[str]],
        token_changed: set[str] | None = None,
    ) -> None:
        """Incrementally update cached scope indexes; drop the ones that need
        a removal or an out-of-order append (they rebuild lazily on next use).

        ``token_changed``: ids whose BM25 tokens actually changed; ``None``
        means "every changed id may have changed tokens" (safe conservative
        default, used on the full-rebuild/delete path)."""
        for key in list(self._scope_cache):
            idx = self._scope_cache[key]
            tags_key, kinds_key = key
            drop = False
            for rid in removed:
                if self._meta_in_scope(old_meta[rid], tags_key, kinds_key):
                    drop = True
                    break
            if not drop:
                for cid in changed:
                    if (
                        self._meta_in_scope(old_meta[cid], tags_key, kinds_key)
                        and not self._meta_in_scope(new_meta[cid], tags_key, kinds_key)
                    ):
                        drop = True
                        break
            if drop:
                self._drop_scope(key)
                continue
            ok = True
            for aid in added:
                if not self._meta_in_scope(new_meta[aid], tags_key, kinds_key):
                    continue
                toks = tokens_map.get(aid)
                if toks is None or not idx.add_document(aid, toks):
                    ok = False
                    break
            if not ok:
                self._drop_scope(key)
                continue
            for cid in changed:
                old_in = self._meta_in_scope(old_meta[cid], tags_key, kinds_key)
                new_in = self._meta_in_scope(new_meta[cid], tags_key, kinds_key)
                if not new_in:
                    continue
                toks = tokens_map.get(cid)
                if old_in:
                    if token_changed is None or cid in token_changed:
                        if toks is None or not idx.set_document(cid, toks):
                            ok = False
                            break
                else:
                    if toks is None:
                        ok = False
                        break
                    if not idx.add_document(cid, toks) and not idx.set_document(cid, toks):
                        ok = False
                        break
            if not ok:
                self._drop_scope(key)

    def _full_rebuild(
        self,
        new_order: list[str],
        new_meta: dict[str, tuple],
        dv: int,
        *,
        clear_scopes: bool,
        scope_ops: tuple | None = None,
    ) -> None:
        """Conservative rebuild of the global index (first load, branch switch,
        physical delete, or an incremental step that could not be applied)."""
        new_meta = dict(new_meta)
        with self._conn_lock:
            rows = self._select_rows()
        rows_map = {m.id: m for m in rows}
        stored_tokens = self._fetch_tokens(new_order)
        tokens: dict[str, list[str]] = {}
        stale: set[str] = set()
        for mid in new_order:
            mem = rows_map.get(mid)
            if mem is None:
                continue
            tok_str, tok_branch = stored_tokens.get(mid, ("", ""))
            if tok_str and tok_branch == self._branch:
                tokens[mid] = tok_str.split()
            else:
                # Contract C2: rows not on the active branch are re-tokenised
                # by the abortable background RetokenizeJob, never by an
                # inline loop inside the sync path. They are left out of this
                # build; the job marks the store dirty when it finishes.
                tokens[mid] = []
                stale.add(mid)
        self._rows = rows_map
        self._tokens = tokens
        self._index = self._build_global_index(
            new_order, tokens, stored_tokens, exclude=stale
        )
        if stale:
            self.retokenize_branch(self._branch)
        self._row_order = list(new_order)
        self._snapshot = new_meta
        self._data_version = dv
        self._dirty = False
        self._last_sync_kind = "full"
        self._synced_gen = self._write_gen
        if clear_scopes:
            self._clear_scopes()
        elif scope_ops is not None:
            added, changed, removed, old_meta, _old2 = scope_ops
            self._update_scope_caches(
                added, changed, removed, old_meta, new_meta, tokens,
            )

    # -- background prewarm (P0-3) --------------------------------

    @staticmethod
    def _warm_budget_ms() -> float:
        """Budget the global (P1) phase is promised: ``min(warm_wait,
        entry_budget - ENTRY_GLOBAL_RESERVE_MS)`` - the same deadline prepare
        uses, so the token model and the waiter talk about one number."""
        warm_wait = resolve_warm_wait_ms(None)
        entry_budget = resolve_entry_budget_ms(None)
        return max(0.0, min(float(warm_wait), float(entry_budget) - ENTRY_GLOBAL_RESERVE_MS))

    @staticmethod
    def _scope_label(key: tuple) -> str:
        """Deterministic label for a scope key (stats.warm_scope_order)."""
        tags_key, kinds_key = key
        left = ",".join(tags_key or ()) or "*"
        right = ",".join(kinds_key or ()) or "*"
        return f"{left}|{right}"

    @staticmethod
    def _warm_cost_rust() -> bool:
        """True when the scoring backend probes as Rust (contract C4).

        One probe per process (the backend caches it); a probe failure latches
        fallback-import/abi and the model falls back to the python pricing,
        which is exactly the configuration the C4 gate calls out.
        """
        try:
            return bool(_backend.backend().probe())
        except Exception:  # noqa: BLE001 - never let pricing break prewarm
            return False

    def _warm_plan(self, order, meta_snap, tok_snap, keys):
        """Token-priced prewarm plan over an in-memory snapshot (O(rows x keys)).

        Returns ``(tokens_global, est_global_ms, est_scopes_ms, scored)`` with
        ``scored = [(est_scope_ms, label, key, scope_tokens), ...]`` sorted by
        ``(est_scope_ms asc, label)`` - the deterministic P2 scope order (small
        tiers land first, the big ones last; independent of set hash order).
        The cost model is priced for the backend that will actually build
        (``_warm_cost_rust()`` -> ``WARM_COST_MS_PER_1K_TOKENS_RUST``).
        """
        rust = self._warm_cost_rust()
        tokens_global = sum(len(tok_snap.get(mid, ())) for mid in order)
        scored = []
        for key in keys:
            if key == (None, None):
                continue
            tags_key, kinds_key = key
            scope_tokens = sum(
                len(tok_snap.get(mid, ()))
                for mid in order
                if mid in meta_snap and self._meta_in_scope(meta_snap[mid], tags_key, kinds_key)
            )
            scored.append((est_build_ms(scope_tokens, rust=rust), self._scope_label(key), key, scope_tokens))
        scored.sort(key=lambda item: (item[0], item[1]))
        est_global = est_build_ms(tokens_global, rust=rust)
        est_scopes = float(sum(item[0] for item in scored))
        return int(tokens_global), est_global, est_scopes, scored

    def _record_warm_stats(self, entry, tokens_global, est_global, est_scopes, scored) -> None:
        """Store the contract 2 capacity accounting on the registry entry."""
        budget_ms = self._warm_budget_ms()
        over = float(est_global) > budget_ms
        entry.warm_tokens_global = int(tokens_global)
        entry.warm_est_global_ms = round(float(est_global), 3)
        entry.warm_est_scopes_ms = round(float(est_scopes), 3)
        entry.warm_over_budget = bool(over)
        entry.warm_cost_backend = "rust" if self._warm_cost_rust() else "python"
        entry.warm_scope_order = [item[1] for item in scored]
        if over and not entry.warm_over_budget_warned:
            entry.warm_over_budget_warned = True
            # C4 ruling: jieba on the python backend is over capacity (6747.6 >
            # 6600). Surface it loudly and keep running the requested branch --
            # never auto-roll-back to bigram (operator fixes the artifact or
            # switches the branch by hand; README/NOTES say so).
            hint = (
                " (tokenizer_branch=%s on the %s backend: fix the Rust artifact or switch "
                "LEDGER_TOKENIZER_BRANCH=bigram manually; no automatic rollback)"
                % (self._branch, entry.warm_cost_backend)
                if self._branch == "jieba"
                else ""
            )
            _LOG.warning(
                "ledger prewarm over budget: est_global_ms=%.1f > budget_ms=%.0f "
                "(tokens_global=%d, est_scopes_ms=%.1f, scopes=%d); background build continues%s",
                est_global, budget_ms, tokens_global, est_scopes, len(scored), hint,
            )

    def _plan_warm(self, entry, order, meta_snap, tok_snap, keys) -> list:
        """Capacity accounting + deterministic scope order; returns ordered keys."""
        tokens_global, est_global, est_scopes, scored = self._warm_plan(
            order, meta_snap, tok_snap, keys
        )
        self._record_warm_stats(entry, tokens_global, est_global, est_scopes, scored)
        return [item[2] for item in scored]

    def start_prewarm(
        self,
        scopes: Sequence[tuple[Sequence[str] | None, Sequence[str] | None]] = (),
    ) -> None:
        """Start the background single-flight prewarm (global index + scopes)."""
        arg_keys = self._normalize_scope_keys(scopes)
        entry = self._entry
        entry.add_warm_scope_keys(arg_keys)
        with self._conn_lock:
            gen = entry.write_gen

        def _try_start() -> threading.Thread | None:
            # entry.build_lock held; must not wait on any store lock here.
            # Single-flight covers scope-only rebuilds too: if a worker is
            # active (warming) the requested scope keys were already merged
            # into entry.warm_scope_keys above and that worker picks them up;
            # never spawn a second worker concurrently.
            if entry.warming or entry.warm_workers_active > 0:
                return None
            st = entry.current
            if st is not None and st.index is not None:
                pending = [k for k in entry.warm_scope_keys_snapshot() if k not in st.scopes]
                if not pending:
                    ev = threading.Event()
                    ev.set()
                    entry.warm_done = ev
                    return None
            entry.warming = True
            entry.warm_done = threading.Event()
            entry.warm_workers_active += 1
            entry.warm_workers_spawned += 1
            self._warm_write_gen = gen
            thread = threading.Thread(
                target=self._prewarm_worker,
                args=(list(scopes),),
                name="ledger-index-prewarm",
                daemon=True,
            )
            entry.warm_thread = thread
            return thread

        # never block the request/prepare thread on build_lock: if another
        # thread holds it (publish/compaction), skip starting here and let
        # _prepare_wait's slice loop retry within its budget.
        if not entry.build_lock.acquire(blocking=False):
            return
        try:
            thread = _try_start()
        finally:
            entry.build_lock.release()
        if thread is not None:
            thread.start()

    def wait_warm(self, timeout: float | None = None) -> bool:
        """Wait for the background prewarm; True when no prewarm is pending."""
        done = self._warm_done
        if not self._warming or done is None:
            return True
        if threading.current_thread() is self._warm_thread:
            return done.is_set()
        if timeout is None:
            return bool(done.wait())
        return bool(done.wait(timeout=max(0.0, float(timeout))))

    def _prewarm_worker(
        self, scopes: list[tuple[Sequence[str] | None, Sequence[str] | None]]
    ) -> None:
        entry = self._entry
        try:
            for _attempt in range(8):
                if entry is not None and entry.cancel.is_set():
                    return  # cancelled: never publish a state into a dead entry
                if not self._prewarm_once(scopes):
                    continue
                # keep the SAME worker alive while any requested scope key is
                # still missing (new scope requests arriving meanwhile only
                # merge into entry.warm_scope_keys; no second worker spawns)
                missing = [
                    k for k in entry.warm_scope_keys_snapshot() if k not in self._scope_cache
                ]
                if not missing:
                    break
                scopes = []
        except Exception:
            pass
        finally:
            if entry is not None:
                with entry.build_lock:
                    entry.warming = False
                    if entry.warm_workers_active > 0:
                        entry.warm_workers_active -= 1
                    if entry.warm_done is not None:
                        entry.warm_done.set()

    def _delta_incremental(self, meta_rows) -> bool:
        """True when snapshot -> meta_rows is an append/changed-only delta."""
        old_meta = self._snapshot
        if old_meta is None:
            return False
        new_order = [r["id"] for r in meta_rows]
        new_meta = {r["id"]: self._meta_key(r) for r in meta_rows}
        info = self._classify(new_order, new_meta, old_meta, self._row_order)
        return not info["branch_switch"] and not info["removed"] and info["order_ok"]

    def _build_scope_index(self, members: list[str], tokens_map) -> object:
        """BM25 build for one scope over ``members`` (private object).

        Contract A7-①/D: rows whose stored ``token_branch`` is the active
        branch pass the raw ``memories.tokens`` string straight to
        ``retrieval.build_index``; the in-memory ``tokens_map`` list is only
        the fallback for rows without a stored string. One build call (no
        zero-row seed index, no per-row add_document loop). Yields the GIL
        while collecting and checks the registry cancel flag before building.
        Returns None when the entry was cancelled (never publish a cancelled
        build).
        """
        entry = self._entry
        if not members:
            # Ready marker path never reaches here (B1), but stay defensive:
            # never call build_index with zero rows.
            return _EMPTY_SCOPE_INDEX
        stored = self._fetch_tokens(members)
        prepared: list[tuple[str, object]] = []
        last_y = time.perf_counter()
        for n, mid in enumerate(members):
            if entry is not None and entry.cancel.is_set():
                return None
            tok_str, tok_branch = stored.get(mid, ("", ""))
            if tok_str and tok_branch == self._branch:
                prepared.append((mid, tok_str))
            else:
                toks = tokens_map.get(mid)
                if toks is not None:
                    prepared.append((mid, toks))
            if (n + 1) % self.PREWARM_CHUNK == 0 or time.perf_counter() - last_y >= self.YIELD_INTERVAL_S:
                _yield_gil()
                last_y = time.perf_counter()
        if entry is not None and entry.cancel.is_set():
            return None
        return retrieval.build_index(prepared, force_branch=self._force_branch)

    def _prewarm_once(
        self, scopes: list[tuple[Sequence[str] | None, Sequence[str] | None]]
    ) -> bool:
        """Build a fresh immutable snapshot on the worker thread (two phases).

        Phase 1 publishes the global state (epoch +1, build_count +1) as soon
        as the base index is built; phase 2 adds scope indexes one by one to
        the published state without mutating any earlier state object.
        """
        arg_keys = self._normalize_scope_keys(scopes)
        entry = self._entry
        if entry.cancel.is_set():
            return False
        entry.add_warm_scope_keys(arg_keys)
        with self._conn_lock:
            dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
            gen = entry.write_gen
        st = entry.current
        if st is not None and st.index is not None:
            if st.epoch != self._synced_epoch or dv != self._dv_seen or self._store_dirty:
                self._sync_index()
                st = entry.current
                with self._conn_lock:
                    dv = self.conn.execute("PRAGMA data_version").fetchone()[0]
                    gen = entry.write_gen
            pending_scopes = [
                k for k in entry.warm_scope_keys_snapshot()
                if k not in (st.scopes if st else {})
            ]
            if not pending_scopes:
                return True
            state_now = entry.current
            pending_scopes = self._plan_warm(
                entry, state_now.row_order, state_now.snapshot or {}, state_now.tokens,
                pending_scopes,
            )
            return self._build_scopes_from_snapshot(pending_scopes, state_now, dv, gen)

        last_rowid = 0
        snapshot_rows: list[sqlite3.Row] = []
        rows: list[Memory] = []
        while True:
            if entry.cancel.is_set():
                return False
            with self._conn_lock:
                chunk = self.conn.execute(
                    f"SELECT {_MEMORY_COLS}, token_branch, rowid AS _rid FROM memories"
                    " WHERE rowid > ? ORDER BY rowid LIMIT ?",
                    (last_rowid, self.SNAPSHOT_CHUNK),
                ).fetchall()
            if not chunk:
                break
            last_rowid = int(chunk[-1]["_rid"])
            snapshot_rows.extend(chunk)
            rows.extend(_row_to_memory(r) for r in chunk)
            _yield_gil()

        gc_was_enabled = gc.isenabled()
        gc.collect()
        gc.disable()
        try:
            new_order = [r["id"] for r in snapshot_rows]
            new_meta = {r["id"]: self._meta_key(r) for r in snapshot_rows}
            tokens_by_id = {
                r["id"]: (r["tokens"] or "", r["token_branch"] or "")
                for r in snapshot_rows
            }
            tokens: dict[str, list[str]] = {}
            stale: set[str] = set()
            last_yield = time.perf_counter()
            for n, mem in enumerate(rows):
                if (n + 1) % 8 == 0 and entry.cancel.is_set():
                    return False
                tok_str, tok_branch = tokens_by_id.get(mem.id, ("", ""))
                if tok_str and tok_branch == self._branch:
                    tokens[mem.id] = tok_str.split()
                else:
                    # Contract C2: a branch switch is a background
                    # RetokenizeJob, never an inline loop in prewarm. Stale
                    # rows stay out of this build until the job finishes and
                    # marks the store dirty (next prepare rebuilds).
                    tokens[mem.id] = []
                    stale.add(mem.id)
                if (n + 1) % 8 == 0 or time.perf_counter() - last_yield >= self.YIELD_INTERVAL_S:
                    _yield_gil()
                    last_yield = time.perf_counter()
            if stale:
                self.retokenize_branch(self._branch)
            rows_map = {m.id: m for m in rows}
            # contract 2: capacity accounting before ANY index is built
            self._plan_warm(
                entry, new_order, new_meta, tokens, entry.warm_scope_keys_snapshot()
            )
            # A7-①/D: global build straight from the DB token strings
            index = self._build_global_index(new_order, tokens, tokens_by_id, exclude=stale)
            if index is None:
                return False
        finally:
            if gc_was_enabled:
                gc.enable()

        entry.build_lock.acquire()
        try:
            if entry.cancel.is_set():
                return False
            st_now = entry.current
            if st_now is not None and st_now.index is not None and st_now.kind != "pending":
                return True
            self._publish_locked(
                rows=rows_map, tokens=tokens, snapshot=new_meta, row_order=new_order,
                index=index, base=index, layers=(), overlay_ids=set(),
                removed_ids=set(), scopes={}, scope_order=(), kind="full",
                count_build=True,
            )
            self._store_dirty = False
            # the cold build is charged to prepare, not to build_ms
            self._pending_sync_kind = None
            self._pending_dirty_kind = None
        finally:
            entry.build_lock.release()
        # catch up rows written while the snapshot was building (same
        # connection writes do not bump PRAGMA data_version). Read under the
        # connection lock only, then publish under build_lock (lock order).
        with self._conn_lock:
            meta_now = self._meta_rows()
            st_pub = entry.current
            if st_pub is not None and [r["id"] for r in meta_now] != list(st_pub.row_order):
                with entry.build_lock:
                    self._publish_from_meta(meta_now, dv, reason="local")
        pending_scope_keys: list[tuple] = []
        seen_keys: set[tuple] = set()
        for key in entry.warm_scope_keys_snapshot():
            if key != (None, None) and key not in seen_keys:
                seen_keys.add(key)
                pending_scope_keys.append(key)
        self._dv_seen = dv
        return self._build_scopes_from_snapshot(pending_scope_keys, entry.current, dv, gen)

    def _build_scopes_from_snapshot(
        self,
        pending_keys: list[tuple],
        index,
        dv: int,
        gen: int,
    ) -> bool:
        """Build missing scope BM25s from the published snapshot, publishing each."""
        entry = self._entry
        state = entry.current
        if state is None or state.index is None:
            return False
        rows_snap = state.rows
        meta_snap = state.snapshot or {}
        tok_snap = state.tokens
        index_fn, _ = retrieval.tokenizers(self._force_branch)
        order_snap = list(state.row_order)
        # deterministic P2 order: est_scope_ms asc, label (small tiers first)
        pending_keys = self._plan_warm(entry, order_snap, meta_snap, tok_snap, pending_keys)
        # B1: a requested scope with ZERO snapshot members is ready immediately.
        # The worker writes those readiness marks right after the global state
        # is installed and BEFORE building any non-empty scope index; no 0-row
        # index is built (build_index is never called for an empty scope).
        members_by_key: dict = {}
        for key in pending_keys:
            if entry.cancel.is_set():
                return False
            tags_key, kinds_key = key
            if key[0] is None and key[1] is None:
                continue
            members = [
                mid
                for mid in order_snap
                if mid in meta_snap and self._meta_in_scope(meta_snap[mid], tags_key, kinds_key)
            ]
            if not members:
                self._publish_scope_state(key, _EMPTY_SCOPE_INDEX, bump_epoch=False)
                state = entry.current
            else:
                members_by_key[key] = members
        for key in pending_keys:
            members = members_by_key.get(key)
            if members is None:
                continue
            if entry.cancel.is_set():
                return False
            with self._conn_lock:
                dv2 = self.conn.execute("PRAGMA data_version").fetchone()[0]
                gen2 = entry.write_gen
            if dv2 != dv or gen2 != gen or entry.current is not state:
                return False
            if entry.current is not state:
                return False
            built = self._build_scope_index(members, tok_snap)
            if built is None:
                return False
            if entry.current is not state:
                return False
            self._publish_scope_state(key, built, bump_epoch=False)
            state = entry.current
        return True

    def _index_for(
        self,
        tags: Sequence[str] | None,
        kinds: Sequence[str] | None,
        *,
        build_sink: list[float] | None = None,
    ):
        norm_tags = tuple(sorted({normalize_tag(t) for t in tags})) if tags is not None else None
        kind_key = tuple(sorted(kinds)) if kinds is not None else None
        if norm_tags is None and kind_key is None:
            self._ensure_index(build_sink=build_sink)
            return self._index
        self._ensure_index(build_sink=build_sink)
        key = (norm_tags, kind_key)
        state = _read_state_of(self)
        if state is None or state.index is None:
            return None
        cached = state.scopes.get(key)
        if cached is not None:
            self._touch_scope(key)
            return cached
        t0 = time.perf_counter()
        tag_set = set(norm_tags) if norm_tags is not None else None
        kind_set = set(kind_key) if kind_key is not None else None
        index_fn, _ = retrieval.tokenizers(self._force_branch)
        member_ids: list[str] = []
        for mid in state.row_order:
            mem = state.rows.get(mid)
            if mem is None:
                continue
            if kind_set is not None and mem.kind not in kind_set:
                continue
            if tag_set is not None and not (tag_set & set(mem.tags)):
                continue
            member_ids.append(mid)
        if not member_ids:
            # B1: a zero-member scope is ready immediately - publish the ready
            # marker, never build a 0-row index (build_index stays untouched).
            self._publish_scope_state(key, _EMPTY_SCOPE_INDEX, bump_epoch=False)
            return _EMPTY_SCOPE_INDEX
        stored = self._fetch_tokens(member_ids) if member_ids else {}
        prepared: list[tuple[str, object]] = []
        for mid in member_ids:
            mem = state.rows[mid]
            tok_str, tok_branch = stored.get(mid, ("", ""))
            if tok_str and tok_branch == self._branch:
                prepared.append((mid, tok_str))
                continue
            toks = state.tokens.get(mid)
            if toks is None:
                toks = index_fn(mem.index_text or mem.text)
            prepared.append((mid, toks))
        index = retrieval.build_index(prepared, force_branch=self._force_branch)
        self._publish_scope_state(key, index, bump_epoch=False)
        if build_sink is not None:
            build_sink.append((time.perf_counter() - t0) * 1000.0)
        return index

    def _visible_in_scope(
        self,
        mem: Memory,
        tag_set: set[str] | None,
        kind_set: set[str] | None,
    ) -> bool:
        if kind_set is not None and mem.kind not in kind_set:
            return False
        if tag_set is not None and not (tag_set & set(mem.tags)):
            return False
        return True

    def search(
        self,
        query: str,
        *,
        tags: Sequence[str] | None = None,
        kinds: Sequence[str] | None = None,
        limit: int = 10,
        include_superseded: bool = False,
        deadline_ms: float = 0,
        warm_wait_ms: float | None = None,
        entry_budget_ms: float | None = None,
        _candidate_cap: int = 0,
        _floor_candidates: int = 0,
    ) -> SearchResult:
        """Single-scope search over the rows matching ``tags``/``kinds``.

        ``tags`` is OR over tokens (B4A semantics): a row matches when it carries
        at least one of the given labels. Scope is a candidate-set filter, never
        a score. A full index rebuild (first load / delete / branch switch) is
        delegated to the background prewarm; if the requested index is not
        ready when the wait budget (``min(warm_wait_ms, entry - reserve)``)
        elapses this returns an empty result with ``deadline_hit=True``.

        ``entry_budget_ms`` (default ``ENTRY_BUDGET_MS=7000``): wall-clock budget
        measured from this call, covering the prepare wait, the search-lock
        wait and the scoring checkpoints (``<= 0`` disables — explicit argument
        only, for tests; the env/default path is clamped to [500, 30000] ms).
        A ``ENTRY_GLOBAL_RESERVE_MS`` tail quota is kept for lock + scoring, so
        a prepare that eats the budget still returns work from the ready index.
        The nominal ceiling is ``entry + reserve`` (7400ms default); the
        degraded exit can still overshoot it by ``S - quota`` under GIL
        contention (S = degraded scoring time), which is recorded as
        TARGET-OPEN in HANDOVER (root cause: private per-instance indexes,
        batch3 IndexRegistry). Any checkpoint timeout sets
        ``deadline_hit=True``.
        """
        started = time.perf_counter()
        entry_deadline, reserve_s = self._entry_bounds(started, entry_budget_ms)
        prep_deadline = None if entry_deadline is None else entry_deadline - reserve_s
        hard_deadline = None if entry_deadline is None else entry_deadline + reserve_s
        scope_arg = [] if (tags is None and kinds is None) else [(tags, kinds)]
        outcome = self._coerce_prepare(
            self.prepare(warm_wait_ms, scopes=scope_arg, entry_deadline=prep_deadline, detail=True),
            scope_arg,
        )
        scope_key = self._scope_key(tags, kinds) if scope_arg else (None, None)
        if not outcome.ready(scope_key):
            return SearchResult(query=query, evidence=[], searched=0, deadline_hit=True)
        late = False
        nested = getattr(self._tls, "read_state", None) is not None
        prev_state = getattr(self._tls, "read_state", None)
        stale_state = None
        stale = False
        if not nested:
            stale_state, _lock_wait_ms, zero = self._refresh_read_state(
                entry_deadline, hard_deadline
            )
            if zero:
                return SearchResult(query=query, evidence=[], searched=0, deadline_hit=True)
            stale = stale_state is not None
        depth = getattr(self._tls, "search_depth", 0)
        self._tls.search_depth = depth + 1
        prev_skip = getattr(self._tls, "skip_sync", False)
        if prev_state is None:
            self._tls.read_state = (
                stale_state if stale_state is not None else self._entry.current
            )
        if stale:
            self._tls.skip_sync = True
        try:
            sync_sink: list[float] = []
            if not stale:
                self._ensure_index(build_sink=sync_sink)
            expired = entry_deadline is not None and time.perf_counter() >= entry_deadline
            res = self._search_run(
                query,
                tags=tags,
                kinds=kinds,
                limit=limit,
                include_superseded=include_superseded,
                deadline_ms=deadline_ms,
                entry_deadline=hard_deadline if (late or expired or stale) else entry_deadline,
                candidate_cap=_candidate_cap,
                floor_candidates=_floor_candidates,
            )
            if sync_sink and res.build_ms == 0.0:
                res.build_ms = round(sum(sync_sink), 3)
            if late or expired or stale:
                res.deadline_hit = True
            return res
        finally:
            self._tls.skip_sync = prev_skip
            self._tls.read_state = prev_state
            self._tls.search_depth = depth

    def _search_run(
        self,
        query: str,
        *,
        tags: Sequence[str] | None = None,
        kinds: Sequence[str] | None = None,
        limit: int = 10,
        include_superseded: bool = False,
        deadline_ms: float = 0,
        entry_deadline: float | None = None,
        candidate_cap: int = 0,
        floor_candidates: int = 0,
    ) -> SearchResult:
        """Score one scope index (scoring never holds a lock).

        ``searched`` counts candidates actually scored (loop visits before a
        deadline break), ``deadline_cut`` counts candidates left unscored by
        the deadline, ``candidate_cap`` > 0 marks a degraded top_k truncation
        (``0`` = untruncated, normal path).

        ``floor_candidates`` (degraded exits): the first ``min(top_k,
        floor_candidates)`` candidates are scored unconditionally, only then
        may the deadline truncate. The deadline check is never disabled — the
        keep/slice segment simply never checks it, so already-scored results
        survive a truncation.
        """
        if limit < 1:
            raise ValueError(f"limit must be at least 1, got {limit}")
        if kinds is not None and isinstance(kinds, str):
            kinds = [kinds]
        if tags is not None and isinstance(tags, str):
            tags = [tags]
        build_sink: list[float] = []
        index = self._index_for(tags, kinds, build_sink=build_sink)
        # P1-1: the single-scope deadline starts after the index is ready and
        # is checked inside the candidate loop; 0/negative disables it. The
        # entry deadline caps it with the wall clock from the entry call.
        floor = max(0, int(floor_candidates or 0))
        deadline_at = (
            (time.perf_counter() + deadline_ms / 1000.0) if deadline_ms > 0 else None
        )
        if entry_deadline is not None:
            deadline_at = (
                entry_deadline if deadline_at is None else min(deadline_at, entry_deadline)
            )
        total_in_index = len(index)
        if candidate_cap and int(candidate_cap) > 0 and int(candidate_cap) < total_in_index:
            top_k = int(candidate_cap)
            cap_applied = top_k
        else:
            top_k = total_in_index
            cap_applied = 0
        result = SearchResult(query=query, evidence=[], searched=0)
        result.build_ms = round(sum(build_sink), 3)
        result.candidate_cap = cap_applied
        if not total_in_index:
            return result
        if deadline_at is not None and floor <= 0 and time.perf_counter() >= deadline_at:
            result.deadline_hit = True
            result.searched = 0
            result.deadline_cut = total_in_index  # observable: nothing scored
            return result
        # Degraded exit never rewrites the query (designer ruling ②): the same
        # query is scored; the wall can only cut candidates (candidate_cap /
        # deadline after the floor), and any overrun stays visible in
        # duration_ms / S. index.search itself is non-preemptible.
        raw, impl = retrieval.search_traced(index, query, top_k=top_k)
        result.impl = impl
        # P0-A: expanded query terms are computed ONCE per call (per-call
        # local; no cross-call memo, no cross-tier sharing).
        q_terms = retrieval.expanded_query_terms(index, query) if raw else None
        tag_set = {normalize_tag(t) for t in tags} if tags is not None else None
        kind_set = set(kinds) if kinds is not None else None
        seen: set[str] = set()
        collected: list[Evidence] = []
        last_yield = time.perf_counter()
        scored = 0
        for _n, (mid, score) in enumerate(raw):
            if _n and (
                _n % self.CANDIDATE_YIELD_EVERY == 0
                or time.perf_counter() - last_yield >= self.YIELD_INTERVAL_S
            ):
                _yield_gil()  # P2: keep sqlite-using threads alive during scoring
                last_yield = time.perf_counter()
            if (
                deadline_at is not None
                and scored >= floor
                and time.perf_counter() >= deadline_at
            ):
                result.deadline_hit = True
                break
            scored += 1
            target = mid if include_superseded else self._current(mid)
            if target is None:
                continue
            mem = self._rows.get(target)
            if mem is None:
                continue
            if not include_superseded and mem.superseded_by:
                continue  # cycle in the chain; refuse to surface it
            if not self._visible_in_scope(mem, tag_set, kind_set):
                continue
            if target in seen:
                continue
            seen.add(target)
            if target != mid:
                result.redirected += 1
            coverage, missing = retrieval.coverage_fields(index, mid, query, q_terms=q_terms)
            final_score = apply_coverage_boost(
                score, coverage, coverage_boost=self._coverage_boost
            )
            collected.append(
                Evidence(
                    memory_id=mem.id,
                    matched_memory_id=mid,
                    score=final_score,
                    content=mem.text,
                    kind=mem.kind,
                    tags=mem.tags,
                    version=mem.version,
                    coverage=coverage,
                    missing_terms=missing,
                    source=str(mem.source or ""),
                )
            )
        # Stable tie-break contract: (-score, memory id) over the whole scored
        # candidate set, THEN slice (A11). Keeping/slicing happens after all
        # scoring and never checks the deadline.
        collected.sort(key=lambda ev: (-ev.score, ev.memory_id))
        result.evidence = collected[:limit]
        result.searched = scored
        result.deadline_cut = max(0, len(raw) - scored) if result.deadline_hit else 0
        return result

    def corpus_missing(
        self, query: str, *, terms: Sequence[str] | None = None
    ) -> tuple[str, ...]:
        """Query terms that have df == 0 in the WHOLE store (D9).

        This is a corpus-level statement: "the store has never contained these
        terms". A per-hit ``Evidence.missing_terms`` only says "this row does
        not cover these query words" and must not be reported as a corpus gap.
        Uses the global (unscoped) index, same query tokenizer as retrieval.

        ``terms`` (keyword-only): already-normalised query tokens (the output of
        ``[index.normalize(t) for t in index.query_fn(query or "")]`` on the
        global index) from the caller; ``None`` computes them here.
        """
        self._ensure_index()
        index = self._index
        if index is None:
            return ()
        if terms is None:
            terms = [index.normalize(t) for t in index.query_fn(query or "")]
        missing: list[str] = []
        for term in dict.fromkeys(terms):
            if not term or term in missing:
                continue
            if index._idf_of(term) > 0.0:
                continue
            # R2: a term the scorer can fuzzy-expand onto a corpus word is
            # searchable, so it is not "the corpus never contained this".
            expanded = index._expand([term])
            if any(index._idf_of(cand) > 0.0 for cand in expanded if cand != term):
                continue
            missing.append(term)
        return tuple(missing)

    @staticmethod
    def _zero_tier_traces(
        tiers: Sequence[tuple[str, list[str] | None]],
        budgets: Sequence[int],
        carry_over: bool,
    ) -> list[TierTrace]:
        """Zero-value traces for every tier, keeping the carry-over rollover
        (used when the search is cut short before any tier runs)."""
        traces: list[TierTrace] = []
        leftover = 0
        for (name, _scope), base_budget in zip(tiers, budgets, strict=True):
            effective = int(base_budget) + leftover
            if carry_over:
                leftover = effective
            traces.append(
                TierTrace(
                    tier=name,
                    budget=int(base_budget),
                    effective_budget=effective,
                    searched=0,
                    candidates=0,
                    kept=0,
                    dropped_duplicate=0,
                    duration_ms=0.0,
                )
            )
        return traces

    def tiered_search(
        self,
        query: str,
        *,
        session_id: str | None = None,
        project: str | None = None,
        profile: str | None = None,
        budgets: Sequence[int] = (2, 3, 2, 3),
        kind: str | Sequence[str] | None = None,
        per_tier_limit: int = 8,
        final_limit: int = 10,
        carry_over: bool = True,
        min_coverage: float = 0.0,
        deadline_ms: float | None = None,
        warm_wait_ms: float | None = None,
        entry_budget_ms: float | None = None,
        phase_extra: Mapping[str, Any] | None = None,
    ) -> TieredResult:
        """Four-tier search: session → project → profile → global.

        Each tier is its own scope query with its own index (so its own idf);
        scores are never normalised across tiers and the result order IS the
        tier priority order. Dedupe key is the resolved current memory id.

        ``deadline_ms`` (P0-B/P0-1): wall-clock budget for the retrieval work,
        ``None`` -> ``LEDGER_SEARCH_DEADLINE_MS`` or 4000ms, ``<= 0`` disables.
        The clock starts only AFTER the tier indexes are resolved/built: index
        construction is reported in ``build_ms`` and never charged to the
        deadline. Checked before a tier starts: ``deadline_hit`` is True iff at
        least one tier was skipped because the deadline had passed (or a
        background prewarm was still running when the wait budget elapsed).
        Completing all four tiers is NOT a hit even when total wall time
        exceeds the budget. ``corpus_missing`` otherwise has no linkage to
        ``deadline_hit``. The deadline never interrupts a tier already running.

        ``entry_budget_ms`` (default ``ENTRY_BUDGET_MS=7000``): hard wall-clock
        budget measured from this call. ``prepare`` waits at most
        ``min(warm_wait_ms, entry_deadline - reserve)`` where ``reserve`` is
        ``ENTRY_GLOBAL_RESERVE_MS=400`` (capped at half a tiny test budget), so
        at least 400ms of the entry budget remains for lock + scoring. The
        search lock is acquired with the entry remaining, and every tier
        checkpoint uses ``min(index-ready deadline_at, entry deadline)``. Any
        checkpoint timeout sets ``deadline_hit=1`` (and ``warm_ready=0`` while
        not every needed index was ready). If the entry budget is exhausted
        (prepare ate it, lock wait timed out, or the lock was acquired after
        entry expiry) but the global index IS ready, the call falls back to
        global-only scoring inside the reserve: only the global tier runs, the
        other tiers get zero-value ``TierTrace`` rows whose budgets carry over
        (``carry_over``), ``deadline_hit=1`` and ``warm_ready=all_ready``.
        Zero evidence is returned ONLY when the global index itself is not
        installed. Nominal ceiling 7000 + 400 = 7400ms; prepare overshoot is
        bounded by one 20ms wait slice (batch2c). The wait is
        split into ``phase["prepare_ms"]`` and ``phase["lock_wait_ms"]``;
        ``deadline_ms=4000`` semantics are unchanged.

        Two-phase warm-up: the background worker installs the global index
        first. If ``prepare`` times out after that install, the search still
        runs: un-ready tiers get zero-value ``TierTrace`` rows whose budget
        carries over, ready tiers (including global) produce the evidence, and
        ``warm_ready`` is False. ``corpus_missing`` is computed once, only
        after the global index is ready.

        Deliberately NOT ``@_locked`` at the method level: it waits for the
        background prewarm (``wait_warm``) before touching the store, so the
        prewarm worker can take the lock and install its build meanwhile.

        Empty-tier semantics (frozen): a tier uses its budget; whatever it does
        not spend rolls over to the next tier when ``carry_over`` is true (the
        design's "空层预算顺延下层"). With ``carry_over=False`` each tier is
        capped at its own budget and an empty tier simply yields fewer rows.

        ``min_coverage`` (D1): candidates whose ``coverage`` is below the
        threshold are dropped **inside the tier, before they consume budget** —
        the budget stays and rolls over, so admission never "leaks" a tier's
        slots. ``<= 0`` disables admission. Single-scope ``search()`` is not
        filtered (the memory_search tool returns everything, coverage included).
        """
        if len(budgets) != 4:
            raise ValueError("budgets must have four entries: session, project, profile, global")
        started = time.perf_counter()
        entry_deadline, reserve_s = self._entry_bounds(started, entry_budget_ms)
        prep_deadline = None if entry_deadline is None else entry_deadline - reserve_s
        hard_deadline = None if entry_deadline is None else entry_deadline + reserve_s
        deadline = resolve_deadline_ms(deadline_ms)
        kinds = [kind] if isinstance(kind, str) else (list(kind) if kind else None)
        tiers: list[tuple[str, list[str] | None]] = [
            ("session", [normalize_tag(f"session:{session_id}")] if session_id else None),
            ("project", [normalize_tag(f"project:{project}")] if project else None),
            ("profile", [normalize_tag(f"profile:{profile}")] if profile else None),
            ("global", None),
        ]
        # Appendix A guard: ``out[:final_limit]`` below would silently drop kept
        # candidates whenever the reachable budget can exceed final_limit, which
        # breaks every reconciliation identity (C1). Refuse that configuration
        # loudly instead; the message carries both numbers.
        cap = budget_cap(
            budgets, [name == "global" or tags is not None for name, tags in tiers], carry_over
        )
        if cap > final_limit:
            raise ValueError(
                f"tier budgets can keep up to {cap} entries but final_limit is {final_limit};"
                f" lower LEDGER_TIER_BUDGETS or raise LEDGER_FINAL_LIMIT"
            )
        # P0-3/P2: wait for the background prewarm / full rebuild with its OWN
        # budget (WARM_WAIT_MS, capped by the entry budget minus the global
        # scoring reserve), outside both locks.
        prep_started = time.perf_counter()
        scope_args = [
            (tags, kinds) for name, tags in tiers if name != "global" and tags is not None
        ]
        outcome = self._coerce_prepare(
            self.prepare(warm_wait_ms, scopes=scope_args, entry_deadline=prep_deadline, detail=True),
            scope_args,
        )
        prepare_ms = round((time.perf_counter() - prep_started) * 1000.0, 3)
        if not outcome.global_ready:
            # global index not installed: the ONLY case with zero evidence
            return self._degraded_tiered(
                query, tiers, budgets, carry_over,
                started=started, prepare_ms=prepare_ms, lock_wait_ms=0.0,
                warm_ready=False, extra=phase_extra,
            )
        # batch2c: a timed-out prepare (or an observed crossing of entry -
        # reserve) runs under the hard deadline (entry + reserve) and marks the
        # global tier as a degraded exit (floor quota + keep guarantee).
        late_prepare = bool(outcome.timed_out) or (
            entry_deadline is not None
            and time.perf_counter() >= entry_deadline - reserve_s
        )
        fallback_kwargs = dict(
            query=query, tiers=tiers, budgets=budgets, kinds=kinds, deadline=deadline,
            per_tier_limit=per_tier_limit, final_limit=final_limit,
            carry_over=carry_over, min_coverage=min_coverage, started=started,
            prepare_ms=prepare_ms, outcome=outcome, hard_deadline=hard_deadline,
        )
        lock_wait_ms = 0.0
        nested = getattr(self._tls, "read_state", None) is not None
        prev_state = getattr(self._tls, "read_state", None)
        stale_state = None
        stale = False
        if not nested:
            stale_state, lock_wait_ms, zero = self._refresh_read_state(
                entry_deadline, hard_deadline
            )
            if zero:
                return self._degraded_tiered(
                    query, tiers, budgets, carry_over,
                    started=started, prepare_ms=prepare_ms, lock_wait_ms=lock_wait_ms,
                    warm_ready=False, extra=phase_extra,
                )
            stale = stale_state is not None
        depth = getattr(self._tls, "search_depth", 0)
        self._tls.search_depth = depth + 1
        prev_skip = getattr(self._tls, "skip_sync", False)
        if prev_state is None:
            # one call = one frozen IndexState: nested search() inherits it
            self._tls.read_state = (
                stale_state if stale_state is not None else self._entry.current
            )
        if stale:
            self._tls.skip_sync = True
        try:
            expired = entry_deadline is not None and time.perf_counter() >= entry_deadline
            need_hard = bool(
                late_prepare
                or expired
                or stale
                or (
                    entry_deadline is not None
                    and time.perf_counter() >= entry_deadline - reserve_s
                )
            )
            if expired:
                result = self._tiered_search_run(
                    query,
                    tiers=tiers,
                    budgets=budgets,
                    kinds=kinds,
                    deadline=deadline,
                    per_tier_limit=per_tier_limit,
                    final_limit=final_limit,
                    carry_over=carry_over,
                    min_coverage=min_coverage,
                    started=started,
                    outcome=outcome,
                    entry_deadline=hard_deadline,
                    ready_scopes=frozenset(),
                    force_deadline_hit=True,
                    degraded_global=True,
                )
            else:
                result = self._tiered_search_run(
                    query,
                    tiers=tiers,
                    budgets=budgets,
                    kinds=kinds,
                    deadline=deadline,
                    per_tier_limit=per_tier_limit,
                    final_limit=final_limit,
                    carry_over=carry_over,
                    min_coverage=min_coverage,
                    started=started,
                    outcome=outcome,
                    entry_deadline=hard_deadline if need_hard else entry_deadline,
                    degraded_global=need_hard,
                )
            if stale:
                result.deadline_hit = True
                result.warm_ready = False
        finally:
            self._tls.skip_sync = prev_skip
            self._tls.read_state = prev_state
            self._tls.search_depth = depth
        return self._finish_phase(result, prepare_ms=prepare_ms, lock_wait_ms=lock_wait_ms,
                                  extra=phase_extra)

    def _degraded_tiered(
        self,
        query: str,
        tiers: Sequence[tuple[str, list[str] | None]],
        budgets: Sequence[int],
        carry_over: bool,
        *,
        started: float,
        prepare_ms: float,
        lock_wait_ms: float,
        warm_ready: bool,
        extra: Mapping[str, Any] | None = None,
    ) -> TieredResult:
        """Zero-evidence return for an entry/prepare checkpoint timeout."""
        duration = round((time.perf_counter() - started) * 1000.0, 3)
        res = TieredResult(
            query=query,
            evidence=[],
            tiers=self._zero_tier_traces(tiers, budgets, carry_over),
            corpus_missing=(),
            duration_ms=duration,
            deadline_hit=True,
            warm_ready=bool(warm_ready),
            build_ms=0.0,
        )
        return self._finish_phase(res, prepare_ms=prepare_ms, lock_wait_ms=lock_wait_ms,
                                  extra=extra)

    def _finish_phase(self, res: TieredResult, *, prepare_ms: float, lock_wait_ms: float,
                      extra: Mapping[str, Any] | None = None) -> TieredResult:
        """Attach the frozen phase attribution (phase_json keys).

        ``extra`` carries the optional contract 3 budget keys
        (``budget_source`` / ``client_budget_ms``); inproc callers that pass
        nothing keep exactly the six frozen keys."""
        pm = round(float(prepare_ms), 3)
        lm = round(float(lock_wait_ms), 3)
        tiers_ms = round(sum(float(t.duration_ms or 0.0) for t in res.tiers), 3)
        sync = self._last_sync_kind if res.build_ms > 0 else "clean"
        dirty = self._last_dirty_kind if res.build_ms > 0 else "none"
        if sync not in ("clean", "incremental", "full"):
            sync = "clean"
        if dirty not in ("none", "local", "external", "both"):
            dirty = "none"
        other = round(
            max(0.0, float(res.duration_ms) - float(res.build_ms) - pm - lm - tiers_ms), 3
        )
        phase = {
            "prepare_ms": pm,
            "lock_wait_ms": lm,
            "tiers_ms": tiers_ms,
            "other_ms": other,
            "sync": sync,
            "dirty": dirty,
        }
        if extra:
            phase.update(dict(extra))
        res.phase = phase
        return res

    def _tiered_search_run(
        self,
        query: str,
        *,
        tiers: Sequence[tuple[str, list[str] | None]],
        budgets: Sequence[int],
        kinds: Sequence[str] | None,
        deadline: float,
        per_tier_limit: int,
        final_limit: int,
        carry_over: bool,
        min_coverage: float,
        started: float,
        outcome: PrepareOutcome,
        entry_deadline: float | None,
        ready_scopes: frozenset | None = None,
        force_deadline_hit: bool = False,
        degraded_global: bool = False,
    ) -> TieredResult:
        """Search phase of ``tiered_search`` (scoring never holds a lock).

        ``ready_scopes`` defaults to the outcome's ready scopes; the global-only
        fallback passes an empty set so every non-global tier degrades to a
        zero trace. ``warm_ready`` always reflects the original outcome's
        all-ready flag (``deadline_hit=1`` with ``warm_ready=1`` is legal).

        ``degraded_global`` marks the degraded exits (prepare timeout /
        global-only / lock timeout): the global tier is scored with a
        deterministic candidate cap plus an unconditional floor of
        DEGRADED_GLOBAL_FLOOR_CANDIDATES scored candidates (deadline may
        truncate only after the floor; keep/slice never checks the deadline),
        starts even past the tier checkpoint, and escalates once to CAP_MAX
        only when time remains before the hard deadline. The normal path keeps
        ``top_k=searched``.
        """
        active_scopes = outcome.ready_scopes if ready_scopes is None else ready_scopes
        deadline_hit = force_deadline_hit or not bool(outcome)
        # P0-1: resolve/build every ready tier index BEFORE the deadline clock
        # starts. Tiers whose scope BM25 is not ready (two-phase timeout) are
        # skipped here and get a zero-value trace in the loop below.
        build_sink: list[float] = []
        for name, scope_tags in tiers:
            if name != "global" and scope_tags is None:
                continue
            if name != "global":
                key = self._scope_key(scope_tags, kinds)
                if key not in active_scopes:
                    continue
            self._index_for(scope_tags, kinds, build_sink=build_sink)
        build_ms = round(sum(build_sink), 3)
        deadline_at = (
            (time.perf_counter() + deadline / 1000.0) if deadline > 0 else None
        )
        if entry_deadline is not None:
            deadline_at = entry_deadline if deadline_at is None else min(deadline_at, entry_deadline)
        out: list[Evidence] = []
        seen: set[str] = set()
        traces: list[TierTrace] = []
        impls: list[str] = []
        leftover = 0
        for (name, scope_tags), base_budget in zip(tiers, budgets, strict=True):
            _yield_gil()  # P2: yield between tiers
            tier_started = time.perf_counter()
            degraded_global_tier = bool(degraded_global and name == "global")
            if name != "global" and scope_tags is not None:
                key = self._scope_key(scope_tags, kinds)
                if key not in active_scopes:
                    # Two-phase: tier index not ready -> zero-value trace, the
                    # unspent budget rolls over like an empty tier.
                    deadline_hit = True
                    effective = int(base_budget) + leftover
                    if carry_over:
                        leftover = effective
                    traces.append(
                        TierTrace(
                            tier=name,
                            budget=int(base_budget),
                            effective_budget=effective,
                            searched=0,
                            candidates=0,
                            kept=0,
                            dropped_duplicate=0,
                            duration_ms=0.0,
                        )
                    )
                    continue
            if deadline_at is not None and tier_started >= deadline_at:
                if not degraded_global_tier:
                    # Deadline hit before this tier starts: zero-value trace,
                    # unspent budget still passes on under carry_over (same
                    # rollover rule as an empty tier), so every reconciliation
                    # identity keeps holding.
                    deadline_hit = True
                    effective = int(base_budget) + leftover
                    if carry_over:
                        leftover = effective
                    traces.append(
                        TierTrace(
                            tier=name,
                            budget=int(base_budget),
                            effective_budget=effective,
                            searched=0,
                            candidates=0,
                            kept=0,
                            dropped_duplicate=0,
                            duration_ms=0.0,
                        )
                    )
                    continue
                # Degraded global floor: once the global index is ready the
                # score pass always starts; the deterministic cap bounds cost.
                deadline_hit = True
            if name != "global" and scope_tags is None:
                # Tier has no scope value for this caller: budget passes on.
                effective = int(base_budget) + leftover
                if carry_over:
                    leftover = effective
                traces.append(
                    TierTrace(
                        tier=name,
                        budget=int(base_budget),
                        effective_budget=effective,
                        searched=0,
                        candidates=0,
                        kept=0,
                        dropped_duplicate=0,
                        duration_ms=round((time.perf_counter() - tier_started) * 1000.0, 3),
                    )
                )
                continue
            effective = int(base_budget) + leftover
            if carry_over:
                leftover = 0
            trace = TierTrace(
                tier=name,
                budget=int(base_budget),
                effective_budget=effective,
                searched=0,
                candidates=0,
                kept=0,
                dropped_duplicate=0,
            )
            traces.append(trace)
            if effective <= 0:
                trace.duration_ms = round((time.perf_counter() - tier_started) * 1000.0, 3)
                continue
            # Call the public search() (nested inside this held search section:
            # prepare is a no-op and the lock is re-entrant) so tests/callers
            # that hook store.search still observe every tier.
            if deadline_at is not None:
                remaining_ms = max(0.0, (deadline_at - time.perf_counter()) * 1000.0)
                # outer entry budget disabled -> do not re-enable a default one
                nested_entry_budget: float | None = 0.0 if entry_deadline is None else None
            else:
                remaining_ms = 0.0  # both deadline_ms and entry budget disabled
                nested_entry_budget = 0.0
            seen_before = set(seen)
            out_len = len(out)
            cap_try = DEGRADED_GLOBAL_CANDIDATE_CAP if degraded_global_tier else 0
            while True:
                if degraded_global_tier:
                    # Degraded floor: deterministic candidate cap; the first
                    # DEGRADED_GLOBAL_FLOOR_CANDIDATES are scored unconditionally
                    # and only then may the deadline truncate. Keep/slice never
                    # checks the deadline, so scored candidates survive.
                    inner_deadline_ms = (
                        max(0.001, (deadline_at - time.perf_counter()) * 1000.0)
                        if deadline_at is not None
                        else 0.0
                    )
                    res = self.search(
                        query,
                        tags=scope_tags,
                        kinds=kinds,
                        limit=max(per_tier_limit, effective) + len(seen),
                        deadline_ms=inner_deadline_ms,
                        entry_budget_ms=0,
                        _candidate_cap=cap_try,
                        _floor_candidates=DEGRADED_GLOBAL_FLOOR_CANDIDATES,
                    )
                else:
                    res = self.search(
                        query,
                        tags=scope_tags,
                        kinds=kinds,
                        limit=max(per_tier_limit, effective) + len(seen),
                        deadline_ms=remaining_ms,
                        entry_budget_ms=nested_entry_budget,
                    )
                if res.deadline_hit:
                    deadline_hit = True
                impls.append(res.impl)
                trace.searched = res.searched
                trace.candidates = len(res.evidence)
                trace.candidate_cap = res.candidate_cap
                trace.deadline_cut = res.deadline_cut
                kept = 0
                consumed = 0
                trace.dropped_duplicate = 0
                trace.dropped_low_coverage = 0
                trace.matched_ids = []
                for ev in res.evidence:
                    if kept >= effective:
                        break
                    consumed += 1
                    if ev.memory_id in seen:
                        trace.dropped_duplicate += 1
                        continue
                    if min_coverage > 0.0 and ev.coverage < min_coverage:
                        trace.dropped_low_coverage += 1
                        continue
                    seen.add(ev.memory_id)
                    out.append(replace(ev, tier=name))
                    trace.matched_ids.append(ev.memory_id)
                    kept += 1
                target_kept = min(int(final_limit), int(effective))
                remaining_ms = (
                    None if deadline_at is None else (deadline_at - time.perf_counter()) * 1000.0
                )
                can_escalate = (
                    remaining_ms is None or remaining_ms >= DEGRADED_ESCALATION_MIN_REMAINING_MS
                )
                if (
                    degraded_global_tier
                    and kept < target_kept
                    and res.candidate_cap > 0
                    and res.candidate_cap < DEGRADED_GLOBAL_CANDIDATE_CAP_MAX
                    and can_escalate
                ):
                    # Filters/coverage/dupes ate the floor pass: escalate once
                    # (1500 -> 3000), rolling back this attempt's admitted rows.
                    del out[out_len:]
                    seen.clear()
                    seen.update(seen_before)
                    cap_try = DEGRADED_GLOBAL_CANDIDATE_CAP_MAX
                    continue
                break
            trace.kept = kept
            # Counted in the loop (not derived): whatever the budget break left
            # unvisited is exactly this tier's budget_cut.
            trace.budget_cut = max(0, len(res.evidence) - consumed)
            trace.duration_ms = round((time.perf_counter() - tier_started) * 1000.0, 3)
            if carry_over:
                leftover = max(0, effective - kept)
        return TieredResult(
            query=query,
            evidence=out[:final_limit],
            tiers=traces,
            corpus_missing=self.corpus_missing(query),
            duration_ms=round((time.perf_counter() - started) * 1000.0, 3),
            deadline_hit=deadline_hit,
            warm_ready=bool(outcome),
            build_ms=build_ms,
            impl=_backend.merge_impls(impls),
        )

    # -- injection ledger ---------------------------------------------------

    def record_injections(
        self,
        session_id: str,
        items: Iterable[tuple[str, int, str | None]],
        *,
        at: datetime | None = None,
    ) -> int:
        """Upsert (memory_id, content_version, carrier_message_id) for a session.

        Guard (C2): a row already released (``released_at`` non-null) is never
        re-anchored by a stale batch — ``DO UPDATE … WHERE released_at IS NULL``
        makes the conflict a no-op for released rows. Returns the number of rows
        actually inserted/updated (guard-blocked rows are not counted), never
        touching ``carrier_line`` or ``released_at``.
        """
        stamp = _now(at)
        rows = list(items)
        if not rows:
            return 0
        written = 0
        with self.tx() as conn:
            for mid, ver, carrier in rows:
                cur = conn.execute(
                    "INSERT INTO injection_ledger"
                    " (session_id, memory_id, injected_at, content_version, carrier_message_id)"
                    " VALUES (?,?,?,?,?)"
                    " ON CONFLICT(session_id, memory_id) DO UPDATE SET"
                    " injected_at=excluded.injected_at,"
                    " content_version=excluded.content_version,"
                    " carrier_message_id=excluded.carrier_message_id"
                    " WHERE injection_ledger.released_at IS NULL",
                    (session_id, mid, stamp, int(ver), carrier),
                )
                written += int(cur.rowcount or 0)
        return written

    def clear_carrier_if(
        self, session_id: str, memory_id: str, expected: str
    ) -> bool:
        """Compare-and-set: clear ``carrier_message_id`` only if it is still ``expected``.

        Returns True for exactly one caller when two compactions race on the same
        lost row (audit #4), so the row is re-injected at most once.
        """
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE injection_ledger SET carrier_message_id = NULL"
                " WHERE session_id = ? AND memory_id = ? AND carrier_message_id = ?",
                (session_id, memory_id, expected),
            )
        return cur.rowcount == 1

    def release_injection(
        self, session_id: str, memory_id: str, expected_carrier: str | None
    ) -> bool:
        """Compare-and-set release (C2): move a ledger row out of the active set.

        ``released_at`` non-null = released (re-claimable); the row is kept (no
        DELETE) so delivered events still join against it. ``carrier_message_id IS ?``
        uses SQLite ``IS`` so ``None`` matches a NULL carrier (unbound branch).
        Returns True for exactly one caller when two reconciles race.
        """
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE injection_ledger SET released_at = ?, carrier_message_id = NULL"
                " WHERE session_id = ? AND memory_id = ?"
                " AND carrier_message_id IS ? AND released_at IS NULL",
                (_now(), session_id, memory_id, expected_carrier),
            )
        return cur.rowcount == 1

    @_locked
    def ledger_versions(self, session_id: str) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT memory_id, content_version FROM injection_ledger"
            " WHERE session_id = ? AND released_at IS NULL",
            (session_id,),
        ).fetchall()
        return {r["memory_id"]: int(r["content_version"]) for r in rows}

    def unseen(
        self, session_id: str, candidates: Iterable[tuple[str, int]]
    ) -> list[tuple[str, int]]:
        """Candidates whose (id, content_version) is not already in the ledger."""
        ledger = self.ledger_versions(session_id)
        return [
            (mid, int(ver))
            for mid, ver in candidates
            if ledger.get(mid) != int(ver)
        ]

    @_locked
    def claim_injections(
        self,
        session_id: str,
        candidates: Iterable[tuple[str, int]],
        *,
        carrier: str | None = None,
        carrier_lines: Mapping[str, str] | None = None,
        at: datetime | None = None,
    ) -> list[tuple[str, int, str | None]]:
        """Atomically filter + record (P1-2): one transaction, returns what was claimed.

        A candidate is claimed when the ledger has no *active* row for it at this
        content_version (C2: a released row — ``released_at`` non-null — no longer
        blocks a claim and is reset to active on re-claim). Two concurrent
        prefetch calls for the same session can therefore never both deliver the
        same row: the second transaction sees the first one's rows.
        ``carrier_lines`` maps memory_id -> the rendered ``- …`` line (C2), stored
        truncated to 200 chars at claim time.
        """
        stamp = _now(at)
        claimed: list[tuple[str, int, str | None]] = []
        with self.tx() as conn:
            existing = {
                r["memory_id"]: (int(r["content_version"]), r["released_at"])
                for r in conn.execute(
                    "SELECT memory_id, content_version, released_at FROM injection_ledger"
                    " WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
            }
            # One entry per id at its highest offered version (A09b); a stale
            # version never claims or downgrades a ledger row already at a newer
            # version (A09).
            offered: dict[str, int] = {}
            for mid, ver in candidates:
                v = int(ver)
                if mid not in offered or v > offered[mid]:
                    offered[mid] = v
            rows: list[tuple[str, str, str, int, str | None, str | None]] = []
            for mid, ver in offered.items():
                have = existing.get(mid)
                if have is not None and have[0] >= ver and have[1] is None:
                    continue
                existing[mid] = (ver, None)
                line = None
                if carrier_lines:
                    raw_line = carrier_lines.get(mid)
                    if raw_line:
                        line = str(raw_line)[:200]
                rows.append((session_id, mid, stamp, ver, carrier, line))
                claimed.append((mid, ver, carrier))
            if rows:
                conn.executemany(
                    "INSERT INTO injection_ledger"
                    " (session_id, memory_id, injected_at, content_version,"
                    " carrier_message_id, carrier_line)"
                    " VALUES (?,?,?,?,?,?)"
                    " ON CONFLICT(session_id, memory_id) DO UPDATE SET"
                    " injected_at=excluded.injected_at,"
                    " content_version=excluded.content_version,"
                    " carrier_message_id=excluded.carrier_message_id,"
                    " carrier_line=excluded.carrier_line,"
                    " released_at=NULL",
                    rows,
                )
                # A24: being injected IS being recalled -- count the access in the
                # same transaction so decay(protect_accessed) has real data.
                conn.executemany(
                    "UPDATE memories SET access_count = access_count + 1 WHERE id = ?",
                    [(mid,) for mid, _ver, _car in claimed],
                )
        return claimed

    @_locked
    def migrate_ledger(self, old_session_id: str, new_session_id: str) -> int:
        """Move a session's *active* ledger rows to its successor (C2 / D13).

        Only active rows (``released_at IS NULL``) move: ``memory_id /
        injected_at / content_version`` are kept, ``carrier_line`` travels along,
        while ``carrier_message_id`` is set to NULL (the old carrier id lives in
        the old session's message-row space). After the move the new session
        reconciles on its own transcript (unbound branch: re-bind by
        ``carrier_line`` when found, else release → re-injectable), so a rotation
        no longer promises "no re-injection". Released rows stay in the old
        session as history (audit + C3 join); the DELETE removes only rows that
        were moved. Rows the new session already has are left alone. Returns the
        number of rows written into the new session.
        """
        old, new = (old_session_id or "").strip(), (new_session_id or "").strip()
        if not old or not new or old == new:
            return 0
        with self.tx() as conn:
            rows = conn.execute(
                "SELECT memory_id, injected_at, content_version, carrier_line"
                " FROM injection_ledger"
                " WHERE session_id = ? AND released_at IS NULL",
                (old,),
            ).fetchall()
            if not rows:
                return 0
            moved = 0
            for row in rows:
                cur = conn.execute(
                    "INSERT INTO injection_ledger"
                    " (session_id, memory_id, injected_at, content_version,"
                    " carrier_message_id, carrier_line)"
                    " VALUES (?,?,?,?,NULL,?)"
                    " ON CONFLICT(session_id, memory_id) DO NOTHING",
                    (new, row["memory_id"], row["injected_at"],
                     int(row["content_version"]), row["carrier_line"]),
                )
                moved += cur.rowcount
            conn.execute(
                "DELETE FROM injection_ledger WHERE session_id = ? AND released_at IS NULL",
                (old,),
            )
        return moved

    @_locked
    def ledger_rows(
        self, session_id: str | None = None, *, include_released: bool = False
    ) -> list[dict[str, object]]:
        """Ledger rows; by default only active ones (``released_at IS NULL``).

        Audit / join callers pass ``include_released=True`` to see history too.
        """
        sql = "SELECT * FROM injection_ledger"
        clauses: list[str] = []
        args: list[object] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            args.append(session_id)
        if not include_released:
            clauses.append("released_at IS NULL")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY seq"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    @_locked
    def carrier_stats(self, session_id: str | None = None) -> dict[str, int]:
        """Reconcile counters for memory_stats (C2); live rows only."""
        sql = "SELECT COUNT(*) FROM injection_ledger WHERE released_at IS NULL"
        args: list[object] = []
        if session_id is not None:
            sql += " AND session_id = ?"
            args.append(session_id)
        active = int(self.conn.execute(sql, args).fetchone()[0])
        return {"ledger_active_n": active}

    def clear_ledger(self, session_id: str) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "DELETE FROM injection_ledger WHERE session_id = ?", (session_id,)
            )
        return cur.rowcount

    def prune_ledger(
        self, *, days: int = LEDGER_RETENTION_DAYS, now: datetime | None = None
    ) -> int:
        cutoff = _now((now or datetime.now(UTC)) - timedelta(days=days))
        with self.tx() as conn:
            cur = conn.execute(
                "DELETE FROM injection_ledger WHERE injected_at < ?", (cutoff,)
            )
        return cur.rowcount

    def trim_raw_turns(self, **kwargs: Any) -> dict[str, object]:
        """Enforce the raw_turn retention window (delegates to lifecycle)."""
        from core import lifecycle

        return lifecycle.trim_raw_turns(self, **kwargs)

    # -- archive watermark --------------------------------------------------

    @_locked
    def watermark(self, profile: str, session_id: str) -> int:
        row = self.conn.execute(
            "SELECT last_message_rowid FROM archive_watermark"
            " WHERE profile = ? AND session_id = ?",
            (profile, session_id),
        ).fetchone()
        return int(row["last_message_rowid"]) if row is not None else 0

    def set_watermark(self, profile: str, session_id: str, rowid: int) -> bool:
        """Monotonic advance; a lower rowid never moves the watermark back."""
        rowid = int(rowid)
        with self.tx() as conn:
            cur = conn.execute(
                "SELECT last_message_rowid FROM archive_watermark"
                " WHERE profile = ? AND session_id = ?",
                (profile, session_id),
            ).fetchone()
            current = int(cur["last_message_rowid"]) if cur is not None else 0
            if rowid <= current:
                return False
            conn.execute(
                "INSERT INTO archive_watermark"
                " (profile, session_id, last_message_rowid, archived_at)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(profile, session_id) DO UPDATE SET"
                " last_message_rowid=excluded.last_message_rowid,"
                " archived_at=excluded.archived_at",
                (profile, session_id, rowid, _now()),
            )
        return True

    @_locked
    def watermarks(self) -> list[dict[str, object]]:
        rows = self.conn.execute("SELECT * FROM archive_watermark ORDER BY profile, session_id").fetchall()
        return [dict(r) for r in rows]

    # -- lookups used by the adapter ----------------------------------------

    @_locked
    def find_live_by_content(self, text: str, *, profile: str | None = None) -> Memory | None:
        """Newest non-superseded row with the same normalized content hash.

        ``profile`` narrows the lookup to one profile: two profiles mirroring the
        same built-in memory entry must not delete or supersede each other's row
        (B03).
        """
        chash = content_hash(text)
        sql = (
            f"SELECT {_MEMORY_COLS} FROM memories WHERE content_hash = ?"
            " AND superseded_by IS NULL"
        )
        params: list[object] = [chash]
        if profile is not None:
            sql += " AND profile = ?"
            params.append(profile)
        sql += " ORDER BY rowid DESC LIMIT 1"
        row = self.conn.execute(sql, params).fetchone()
        return _row_to_memory(row) if row is not None else None

    @_locked
    def has_session_content(
        self, session_id: str, text: str, *, source: str | None = None
    ) -> bool:
        """Does this session already hold a row with the same normalized content?

        Uses the 4-way boundary tag match, not a bare LIKE: ``session:s1`` must not
        match ``session:s1-extension``. ``source`` narrows the check (the archiver
        asks only about live-written ``turn`` rows).
        """
        from core.taxonomy import normalize_tag, tag_clause, tag_clause_params

        if not session_id or not str(session_id).strip() or not isinstance(text, str):
            return False
        chash = content_hash(text)
        token = f"session:{normalize_tag(session_id)}"
        sql = f"SELECT 1 FROM memories WHERE content_hash = ? AND {tag_clause()}"
        params: list[object] = [chash, *tag_clause_params(token)]
        if source is not None:
            sql += " AND source = ?"
            params.append(source)
        sql += " LIMIT 1"
        row = self.conn.execute(sql, params).fetchone()
        return row is not None

    @_locked
    def live_turn_covers(self, session_id: str, content: str) -> bool:
        """Is this message content already inside a live-written ``turn`` row?

        ``sync_turn`` stores the exchange as ``user + "\\n" + assistant``, so a
        single archived message is covered when its text equals a turn row or
        appears as a full-line segment of one. Newline boundaries matter: a short
        message must not count as covered because a longer turn happens to
        contain it as a substring.
        """
        from core.taxonomy import normalize_tag, tag_clause, tag_clause_params

        if not content or not content.strip():
            return False
        if not session_id or not str(session_id).strip():
            return False
        token = f"session:{normalize_tag(session_id)}"
        rows = self.conn.execute(
            f"SELECT text FROM memories WHERE source = 'turn' AND {tag_clause()}",
            tag_clause_params(token),
        ).fetchall()
        chash = content_hash(content)
        needle = "\n" + content.strip("\n") + "\n"
        for row in rows:
            text = row["text"] or ""
            if content_hash(text) == chash:
                return True
            if needle in ("\n" + text + "\n"):
                return True
        return False

    @_locked
    def graveyard_covers(self, session_id: str, content: str) -> bool:
        """Is this message content tombstoned for the session?

        O(1) probe over the ``tombstone`` hash table (no text scan): the
        normalized session key + content hash match either the whole trimmed /
        deleted row (``match_kind=0``) or one of its ``turn`` line segments
        (``match_kind=1``). Only raw_turn retention trims and explicit user
        deletes write tombstones, so the archiver skips exactly those rows and
        never re-inserts them; dedupe/supersede rows never reach this table.
        """
        if not content or not content.strip():
            return False
        if not session_id or not str(session_id).strip():
            return False
        key = session_key_of(session_id)
        if not key:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM tombstone WHERE session_key = ? AND content_hash = ? LIMIT 1",
            (key, content_hash(content)),
        ).fetchone()
        return row is not None

    def resolve_current(self, memory_id: str) -> Memory | None:
        """The unified resolved exit: matched id -> supersede chain -> current row.

        Returns None when the row is gone (graveyard) or the chain is broken or
        cyclic — a caller must never walk ``superseded_by`` itself.
        """
        self._ensure_index()
        current = self._current(memory_id)
        return self._rows.get(current) if current is not None else None

    @_locked
    def topic_stats(self) -> list[dict[str, object]]:
        """Per-``topic:`` activity for the archiver's promotion-candidate list.

        Deterministic aggregation of what is already in the store: recall
        accesses, supersessions and row counts per topic tag.
        """
        agg: dict[str, dict[str, int]] = {}
        for row in self.conn.execute(
            "SELECT tags, access_count, superseded_by FROM memories"
        ).fetchall():
            for token in (row["tags"] or "").split():
                if not token.startswith("topic:"):
                    continue
                entry = agg.setdefault(token, {"rows": 0, "accesses": 0, "superseded": 0})
                entry["rows"] += 1
                entry["accesses"] += int(row["access_count"] or 0)
                entry["superseded"] += 1 if row["superseded_by"] else 0
        out: list[dict[str, object]] = [{"topic": k, **v} for k, v in agg.items()]
        out.sort(key=lambda d: (-int(d["accesses"]), -int(d["superseded"]), -int(d["rows"]), str(d["topic"])))
        return out

    def _health_stats(self) -> dict[str, int]:
        """D4: duplicate groups keyed by (session tag, content_hash) over live rows.

        The old wording ("same session, same content") was blind under our
        per-message grouping key: rows from one Hermes session carry the same
        ``session:`` tag while their ``session_id`` differs. Diagnostic only.
        """
        groups: dict[tuple[str, str], int] = {}
        for row in self.conn.execute(
            "SELECT tags, content_hash FROM memories WHERE superseded_by IS NULL"
        ).fetchall():
            tags = (row["tags"] or "").split()
            session_tag = next((t for t in tags if t.startswith("session:")), "")
            key = (session_tag, row["content_hash"])
            groups[key] = groups.get(key, 0) + 1
        dup_groups = sum(1 for n in groups.values() if n > 1)
        dup_rows = sum(n - 1 for n in groups.values() if n > 1)
        return {
            "dup_groups_session_tag_content": dup_groups,
            "dup_extra_rows_session_tag_content": dup_rows,
        }

    # -- maintenance / stats ------------------------------------------------

    @_locked
    def disk_bytes(self) -> dict[str, int]:
        out = {"main": 0, "wal": 0, "shm": 0}
        for key, suffix in (("main", ""), ("wal", "-wal"), ("shm", "-shm")):
            p = Path(str(self.path) + suffix)
            out[key] = p.stat().st_size if p.exists() else 0
        return out

    @_locked
    def compact(self) -> dict[str, object]:
        """VACUUM + wal_checkpoint(TRUNCATE); reports before/after disk bytes."""
        before = self.disk_bytes()
        with self._conn_lock:
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        after = self.disk_bytes()
        self.mark_dirty()
        return {"before": before, "after": after}

    @_locked
    def stats(self) -> dict[str, object]:
        by_kind = {
            r["kind"]: int(r["n"])
            for r in self.conn.execute(
                "SELECT kind, COUNT(*) AS n FROM memories GROUP BY kind"
            ).fetchall()
        }
        return {
            "db_path": str(self.path),
            "memories": self.count(),
            "by_kind": by_kind,
            "superseded": int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE superseded_by IS NOT NULL"
                ).fetchone()[0]
            ),
            "graveyard": int(
                self.conn.execute("SELECT COUNT(*) FROM graveyard").fetchone()[0]
            ),
            "ledger_rows": int(
                self.conn.execute("SELECT COUNT(*) FROM injection_ledger").fetchone()[0]
            ),
            "watermarks": int(
                self.conn.execute("SELECT COUNT(*) FROM archive_watermark").fetchone()[0]
            ),
            "db_bytes": self.disk_bytes(),
            "tokenizer": retrieval.tokenizer_branch(self._force_branch),
            # contract C3: the branch serving recalls on this store
            "tokenizer_branch": self._branch,
            "health": self._health_stats(),
            "hygiene": {
                # "enabled" = a hygiene item is actually in effect (ruling 9):
                # the layer switch on AND the single item switched on. Ships False.
                "enabled": bool(hygiene_enabled() and self._coverage_boost),
                "coverage_boost": bool(self._coverage_boost),
                "layer_enabled": bool(hygiene_enabled()),
                "coverage_beta": COVERAGE_BETA,
            },
        }



# -- batch3b published-state property proxies ---------------------------------
# Readers capture one frozen IndexState (thread-local read_state) for the
# duration of a scoring pass; writers publish a new state under build_lock and
# never mutate a published base/overlay/scope object.
def _read_state_of(self):
    st = getattr(self._tls, "read_state", None)
    return st if st is not None else self._entry.current


def _state_attr_property(name):
    def _get(self):
        st = _read_state_of(self)
        return getattr(st, name) if st is not None else None

    def _set(self, value):
        raise AttributeError(f"{name} is immutable after publish")

    return property(_get, _set)


for _name, _field in (
    ("_rows", "rows"),
    ("_tokens", "tokens"),
    ("_snapshot", "snapshot"),
    ("_row_order", "row_order"),
    ("_index", "index"),
):
    setattr(LedgerStore, _name, _state_attr_property(_field))


def _scopes_get(self):
    st = _read_state_of(self)
    return st.scopes if st is not None else {}


def _scopes_order_get(self):
    st = _read_state_of(self)
    return list(st.scope_order) if st is not None else []


LedgerStore._scope_cache = property(_scopes_get)
LedgerStore._scope_cache_order = property(_scopes_order_get)
LedgerStore._data_version = property(lambda self: self._dv_seen)
LedgerStore._write_gen = property(lambda self: self._entry.write_gen)
LedgerStore._synced_gen = property(lambda self: self._entry.synced_gen)
# Issue #8: read-only frozenset snapshot of the prewarm request set (locked).
LedgerStore._warm_scope_keys = property(
    lambda self: self._entry.warm_scope_keys_snapshot()
)
LedgerStore._warming = property(
    lambda self: self._entry.warming,
    lambda self, v: setattr(self._entry, "warming", v),
)
LedgerStore._warm_done = property(
    lambda self: self._entry.warm_done,
    lambda self, v: setattr(self._entry, "warm_done", v),
)
LedgerStore._warm_thread = property(
    lambda self: self._entry.warm_thread,
    lambda self, v: setattr(self._entry, "warm_thread", v),
)
LedgerStore._dirty = property(
    lambda self: self._store_dirty,
    lambda self, v: setattr(self, "_store_dirty", bool(v)),
)

def open_readonly(path: str | Path) -> sqlite3.Connection:
    """Read-only connection (``mode=ro``) for state.db-style external reads."""
    p = Path(path).resolve()
    # escape URI metacharacters without importing urllib (the no-network import
    # guard treats urllib as a network module); '#' or '?' in a path would
    # otherwise truncate the filename or turn the rest into a URI query.
    quoted = p.as_posix()
    for ch, esc in (("%", "%25"), ("#", "%23"), ("?", "%3F")):
        quoted = quoted.replace(ch, esc)
    conn = sqlite3.connect(f"file:{quoted}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def dumps(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
