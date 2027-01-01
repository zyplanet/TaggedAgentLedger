"""ObsStore — the ONLY class that touches the obs sidecar sqlite file.

Mutators raise (sqlite3.Error) so ``ObsRecorder`` can count one suppressed
write per failure; the fail-open boundary is the facade, not this class.
Capacity/retention decisions live here (single place), and the connection opens
lazily with short timeouts so a locked or unwritable file degrades to "no obs"
instead of blocking recall (design C1/C3).
"""

from __future__ import annotations

import functools
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import model

ENV_OBS_DB = "HERMES_MEMORY_OBS_DB"
ENV_OBS = "HERMES_MEMORY_OBS"
OBS_FILENAME = "ledger_obs.db"

DDL = (
    """
    CREATE TABLE IF NOT EXISTS recall_event (
      id             INTEGER PRIMARY KEY AUTOINCREMENT,
      ts             TEXT    NOT NULL,  -- search time (when prefetch searched)
      day            TEXT    NOT NULL,
      session_id     TEXT    NOT NULL,
      profile        TEXT,
      project        TEXT,
      query_hash     TEXT    NOT NULL,
      query_trim     TEXT    NOT NULL,
      query_len      INTEGER NOT NULL,
      query_terms    INTEGER NOT NULL,
      query_lines    INTEGER NOT NULL DEFAULT 1,
      count          INTEGER NOT NULL,
      candidates     INTEGER NOT NULL,
      skipped_ledger INTEGER NOT NULL,
      coverage_min   REAL,
      coverage_max   REAL,
      outcome        TEXT    NOT NULL CHECK(outcome IN ('ok','empty','error')),
      error          TEXT    NOT NULL DEFAULT '',
      duration_ms    REAL    NOT NULL,
      search_ms      REAL    NOT NULL,
      search_source  TEXT    NOT NULL DEFAULT 'search' CHECK(search_source IN ('search','cache')),
      tiers_json     TEXT    NOT NULL,
      items_json     TEXT    NOT NULL,
      corpus_missing_json TEXT NOT NULL DEFAULT '[]',
      missed_json    TEXT    NOT NULL DEFAULT '[]',
      cold_start     INTEGER NOT NULL DEFAULT 0,
      origin         TEXT    NOT NULL DEFAULT 'live',
      delivered_at   TEXT,              -- delivery time (NULL = not delivered/not observed)
      channel        TEXT    NOT NULL DEFAULT 'recall'
                     CHECK(channel IN ('recall','tool')),
      query_used_trim  TEXT    NOT NULL DEFAULT '',
      query_used_len   INTEGER NOT NULL DEFAULT 0,
      query_used_flags TEXT    NOT NULL DEFAULT '',
      deadline_hit     INTEGER NOT NULL DEFAULT 0,
      warm_ready       INTEGER NOT NULL DEFAULT 0,
      build_ms         REAL    NOT NULL DEFAULT 0,
      phase_json       TEXT    NOT NULL DEFAULT '',
      injected         INTEGER,  -- delivery segment: count of injected memories (NULL = not recorded/legacy, never 0)
      injected_ids     TEXT,     -- delivery segment: JSON array of injected memory ids
      matched_prefix   TEXT    NOT NULL DEFAULT '', -- template short-circuit literal ('' = normal search / old row)
      impl             TEXT    NOT NULL DEFAULT '', -- scoring impl (issue #3): ''|python|rust|fallback-import|fallback-abi|fallback-error
      tokenizer_branch TEXT    NOT NULL DEFAULT ''  -- tokenizer branch (issue #1): ''|bigram|jieba
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rq_day  ON recall_event(day)",
    "CREATE INDEX IF NOT EXISTS idx_rq_sess ON recall_event(session_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_rq_hash ON recall_event(query_hash)",
    """
    CREATE TABLE IF NOT EXISTS observe_ref (
      id         INTEGER PRIMARY KEY AUTOINCREMENT,
      ts         TEXT NOT NULL,
      day        TEXT NOT NULL,
      session_id TEXT NOT NULL,
      memory_id  TEXT NOT NULL,
      event_id   INTEGER,
      signal     TEXT NOT NULL CHECK(signal IN ('lexical_reuse','searched_again')),
      overlap_n  INTEGER NOT NULL DEFAULT 0,
      origin     TEXT NOT NULL DEFAULT 'live'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ref_day ON observe_ref(day)",
    "CREATE INDEX IF NOT EXISTS idx_ref_mem ON observe_ref(memory_id, day)",
    """
    CREATE TABLE IF NOT EXISTS obs_daily (
      day            TEXT PRIMARY KEY,
      schema_v       INTEGER NOT NULL DEFAULT 1,
      events         INTEGER NOT NULL,
      ok_n           INTEGER NOT NULL,
      empty_n        INTEGER NOT NULL,
      dedup_empty_n  INTEGER NOT NULL DEFAULT 0,
      error_n        INTEGER NOT NULL,
      injected_n     INTEGER NOT NULL,
      hit_rate       REAL NOT NULL,
      zero_hit_rate  REAL NOT NULL,
      count_hist     TEXT NOT NULL,
      coverage_hist  TEXT NOT NULL,
      dur_hist       TEXT NOT NULL,
      search_dur_hist TEXT NOT NULL,
      tier_funnel    TEXT NOT NULL,
      drop_reason    TEXT NOT NULL,
      missing_terms  TEXT NOT NULL,
      top_queries    TEXT NOT NULL,
      long_query_low_cov INTEGER NOT NULL,
      repeat_query_n INTEGER NOT NULL,
      ref_rows       INTEGER NOT NULL,
      ref_memories   INTEGER NOT NULL,
      cache_n        INTEGER NOT NULL DEFAULT 0,
      search_n       INTEGER NOT NULL DEFAULT 0,
      max_dur_ms     REAL    NOT NULL DEFAULT 0,
      multiline_n    INTEGER NOT NULL DEFAULT 0,
      multiline_zero_hit_n INTEGER NOT NULL DEFAULT 0,
      missing_occ_n  INTEGER NOT NULL DEFAULT 0,
      template_missing_n INTEGER NOT NULL DEFAULT 0,
      ref_lexical_n  INTEGER NOT NULL DEFAULT 0,
      ref_searched_n INTEGER NOT NULL DEFAULT 0,
      corpus_missing_terms TEXT NOT NULL DEFAULT '{}',
      cold_n         INTEGER NOT NULL DEFAULT 0,
      cold_max_ms    REAL    NOT NULL DEFAULT 0,
      delivery_json  TEXT    NOT NULL DEFAULT '{}',
      shortcircuit_n INTEGER NOT NULL DEFAULT 0,
      shortcircuit_prefix TEXT NOT NULL DEFAULT '{}',
      rollup_at      TEXT NOT NULL,
      rollup_seq     INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS obs_memory_day (
      day TEXT NOT NULL,
      memory_id TEXT NOT NULL,
      injected_n INTEGER NOT NULL,
      ref_n INTEGER NOT NULL,
      last_tier TEXT NOT NULL DEFAULT '',
      PRIMARY KEY(day, memory_id)
    )
    """,
    "CREATE TABLE IF NOT EXISTS obs_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)

# Columns this build writes / reads. ``CREATE TABLE IF NOT EXISTS`` cannot add
# columns to an older sidecar, and schema_version stays 1 while obs was never
# deployed, so a stale file must be detected explicitly instead of surfacing as
# an IndexError in a swallowed write (verifier observation 1).
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "recall_event": (
        "id", "ts", "day", "session_id", "profile", "project", "query_hash", "query_trim",
        "query_len", "query_terms", "query_lines", "count", "candidates", "skipped_ledger",
        "coverage_min", "coverage_max", "outcome", "error", "duration_ms", "search_ms",
        "search_source", "tiers_json", "items_json", "corpus_missing_json", "missed_json",
        "cold_start", "origin", "delivered_at", "channel",
        "query_used_trim", "query_used_len", "query_used_flags", "deadline_hit",
        "build_ms", "warm_ready", "phase_json", "injected", "injected_ids",
        "matched_prefix", "impl", "tokenizer_branch",
    ),
    "observe_ref": (
        "id", "ts", "day", "session_id", "memory_id", "event_id", "signal", "overlap_n",
        "origin",
    ),
    "obs_daily": (
        "day", "schema_v", "events", "ok_n", "empty_n", "dedup_empty_n", "error_n",
        "injected_n", "hit_rate", "zero_hit_rate", "count_hist", "coverage_hist", "dur_hist",
        "search_dur_hist", "tier_funnel", "drop_reason", "missing_terms", "top_queries",
        "long_query_low_cov", "repeat_query_n", "ref_rows", "ref_memories", "cache_n",
        "search_n", "max_dur_ms", "multiline_n", "multiline_zero_hit_n", "missing_occ_n",
        "template_missing_n", "ref_lexical_n", "ref_searched_n", "corpus_missing_terms",
        "cold_n", "cold_max_ms", "delivery_json", "shortcircuit_n", "shortcircuit_prefix",
        "rollup_at", "rollup_seq",
    ),
    "obs_memory_day": ("day", "memory_id", "injected_n", "ref_n", "last_tier"),
}

# Columns added AFTER the first deployment may be migrated in place with
# ``ALTER TABLE ADD COLUMN`` (E30-4): the real sidecar already holds recall_event
# rows (10 at the time cold_start landed), so a missing additive column must be
# added rather than rejected as a stale schema. Anything NOT listed here still
# fails loudly via REQUIRED_COLUMNS / StaleSchemaError.
ADDITIVE_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "recall_event": (
        ("cold_start", "cold_start INTEGER NOT NULL DEFAULT 0"),
        ("delivered_at", "delivered_at TEXT"),
        ("channel", "channel TEXT NOT NULL DEFAULT 'recall' CHECK(channel IN ('recall','tool'))"),
        ("query_used_trim", "query_used_trim TEXT NOT NULL DEFAULT ''"),
        ("query_used_len", "query_used_len INTEGER NOT NULL DEFAULT 0"),
        ("query_used_flags", "query_used_flags TEXT NOT NULL DEFAULT ''"),
        ("deadline_hit", "deadline_hit INTEGER NOT NULL DEFAULT 0"),
        ("build_ms", "build_ms REAL NOT NULL DEFAULT 0"),
        ("warm_ready", "warm_ready INTEGER NOT NULL DEFAULT 0"),
        ("phase_json", "phase_json TEXT NOT NULL DEFAULT ''"),
        ("injected", "injected INTEGER"),
        ("injected_ids", "injected_ids TEXT"),
        # issue #1: template short-circuit literal; old rows read ''
        ("matched_prefix", "matched_prefix TEXT NOT NULL DEFAULT ''"),
        # issue #3: scoring implementation path; old rows read ''
        ("impl", "impl TEXT NOT NULL DEFAULT ''"),
        # issue #1 claim 2 (contract C3): tokenizer branch; ''|bigram|jieba
        ("tokenizer_branch", "tokenizer_branch TEXT NOT NULL DEFAULT ''"),
    ),
    "obs_daily": (
        ("cold_n", "cold_n INTEGER NOT NULL DEFAULT 0"),
        ("cold_max_ms", "cold_max_ms REAL NOT NULL DEFAULT 0"),
        # issue #2: three-state delivery bucket per day; old rows read '{}'
        # (unknown, counted as uncovered_events, never 0).
        ("delivery_json", "delivery_json TEXT NOT NULL DEFAULT '{}'"),
        # issue #1: short-circuit count + per-prefix map; old rows read 0/'{}'
        ("shortcircuit_n", "shortcircuit_n INTEGER NOT NULL DEFAULT 0"),
        ("shortcircuit_prefix", "shortcircuit_prefix TEXT NOT NULL DEFAULT '{}'"),
    ),
}

META_DEFAULTS = (
    ("schema_version", str(model.SCHEMA_VERSION)),
    ("retention_days", str(model.RETENTION_DAYS)),
    ("cap_bytes", str(model.CAP_BYTES)),
    ("daily_keep_days", str(model.DAILY_KEEP_DAYS)),
)

_INSERT_SQL = (
    "INSERT INTO recall_event (" + ", ".join(model.ROW_COLUMNS) + ") VALUES ("
    + ", ".join("?" for _ in model.ROW_COLUMNS)
    + ")"
)

DAILY_COLS = (
    "day", "schema_v", "events", "ok_n", "empty_n", "dedup_empty_n", "error_n", "injected_n",
    "hit_rate", "zero_hit_rate", "count_hist", "coverage_hist", "dur_hist", "search_dur_hist",
    "tier_funnel", "drop_reason", "missing_terms", "top_queries", "long_query_low_cov",
    "repeat_query_n", "ref_rows", "ref_memories", "cache_n", "search_n", "max_dur_ms",
    "multiline_n", "multiline_zero_hit_n", "missing_occ_n", "template_missing_n",
    "ref_lexical_n", "ref_searched_n", "corpus_missing_terms", "cold_n", "cold_max_ms",
    "delivery_json", "shortcircuit_n", "shortcircuit_prefix", "rollup_at",
)
DAILY_JSON_COLS = (
    "count_hist", "coverage_hist", "dur_hist", "search_dur_hist", "tier_funnel",
    "drop_reason", "missing_terms", "top_queries", "corpus_missing_terms", "delivery_json",
    "shortcircuit_prefix",
)

_REF_SQL = (
    "INSERT INTO observe_ref (ts, day, session_id, memory_id, event_id, signal, overlap_n, origin)"
    " VALUES (?,?,?,?,?,?,?,?)"
)


def resolve_obs_path(main_db: str | Path | None = None) -> Path:
    """Sidecar path: HERMES_MEMORY_OBS_DB > next to the main ledger.db."""
    explicit = os.environ.get(ENV_OBS_DB, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    from core.paths import resolve_db_path

    return resolve_db_path(main_db).with_name(OBS_FILENAME)


class StaleSchemaError(RuntimeError):
    """The sidecar exists with an older column set (schema_version still 1)."""


def _utc_ms(now: datetime) -> str:
    utc = now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _locked(method):
    """Serialise every access to the single obs connection.

    sqlite3 forbids concurrent use of one connection even with
    ``check_same_thread=False`` (InterfaceError: bad parameter or other API
    misuse), and Hermes calls prefetch/sync_turn from several threads. The
    reentrant lock keeps the fail-open path (one write, sub-ms) serialised.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class ObsStore:
    """Single owner of the obs sqlite connection (all access under ``_lock``)."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        now: Callable[[], datetime] | None = None,
        timeout_s: float = 0.25,
    ) -> None:
        self.path = Path(path) if path is not None else resolve_obs_path()
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._timeout_s = float(timeout_s)
        self._conn: sqlite3.Connection | None = None
        self._open_error: str = ""
        self._read_only = False
        self._stale = False  # E24-1: process-lifetime latch after a failed open
        self._lock = threading.RLock()

    # -- lifecycle ----------------------------------------------------------

    @_locked
    def _connect(self) -> sqlite3.Connection | None:
        if self._conn is not None:
            return self._conn
        if self._open_error:
            return None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.path),
                timeout=self._timeout_s,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={int(self._timeout_s * 1000)}")
            # Validate an existing sidecar BEFORE touching journal mode / DDL:
            # a stale file must be refused without being modified (E24-1 + CLI).
            self._validate_existing(conn)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA journal_size_limit=4194304")
            conn.execute("PRAGMA wal_autocheckpoint=256")
            # E24-1: publish the handle only after the schema is known good, so a
            # failed open never leaves a closed connection behind _conn.
            self._ensure_schema(conn)
            self._conn = conn
            return conn
        except Exception as exc:  # pragma: no cover - exercised via fault injection
            if isinstance(exc, StaleSchemaError):
                self._open_error = str(exc)
                self._stale = True
            else:
                self._open_error = f"{type(exc).__name__}: {exc}"
            self._conn = None
            try:
                if "conn" in locals():
                    conn.close()
            except Exception:
                pass
            return None

    def check(self) -> str:
        """Force the lazy open; returns ``open_error`` ('' when healthy)."""
        self._connect()
        return self._open_error

    @property
    def stale(self) -> bool:
        return self._stale

    @staticmethod
    def _has_table(conn: sqlite3.Connection, name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
        ).fetchone() is not None

    def _validate_existing(self, conn: sqlite3.Connection) -> None:
        """Refuse a sidecar whose existing tables predate this build (read-only check)."""
        if not self._has_table(conn, "obs_meta"):
            return
        existing = self._get(conn, "schema_version")
        if existing is not None:
            try:
                if int(existing) > model.SCHEMA_VERSION:
                    return  # newer schema handled by _ensure_schema (read-only)
            except ValueError:
                pass
        problems: list[str] = []
        for table, cols in REQUIRED_COLUMNS.items():
            if not self._has_table(conn, table):
                continue  # missing tables are simply created
            have = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            additive = {c for c, _ddl in ADDITIVE_COLUMNS.get(table, ())}
            missing = [c for c in cols if c not in have and c not in additive]
            if missing:
                problems.append(f"{table}({', '.join(missing)})")
        if problems:
            raise StaleSchemaError(
                f"stale obs schema: missing {'; '.join(problems)}; delete {self.path}"
                " (obs data is diagnostic)"
            )

    @_locked
    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        has_meta = self._has_table(conn, "obs_meta")
        existing = self._get(conn, "schema_version") if has_meta else None
        if existing is not None:
            try:
                version = int(existing)
            except ValueError:
                version = model.SCHEMA_VERSION
            if version > model.SCHEMA_VERSION:
                # Unknown newer schema: read-only (design §6).
                self._read_only = True
                return
        for stmt in DDL:
            conn.execute(stmt)
        self._migrate_additive(conn)
        stale = self._missing_columns(conn)
        if stale:
            raise StaleSchemaError(
                f"stale obs schema: missing {stale}; delete {self.path} (obs data is diagnostic)"
            )
        row = conn.execute("SELECT COUNT(*) FROM obs_meta").fetchone()
        if existing is None or (row is not None and int(row[0]) == 0):
            conn.execute("BEGIN IMMEDIATE")
            try:
                for key, value in META_DEFAULTS:
                    conn.execute(
                        "INSERT OR IGNORE INTO obs_meta(key, value) VALUES (?,?)", (key, value)
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        # C3 delivery epoch: MAX(id) at the moment the columns exist. Fresh
        # sidecar -> 0 (empty table); upgraded sidecar -> the last pre-upgrade
        # row, so rows with id <= epoch and delivered_at NULL read as
        # "unobserved" while later warm-only rows read as "pending". Written
        # once (INSERT OR IGNORE), never refreshed on later opens.
        conn.execute(
            "INSERT OR IGNORE INTO obs_meta(key, value) VALUES ('delivery_epoch_id',"
            " CAST(COALESCE((SELECT MAX(id) FROM recall_event), 0) AS TEXT))"
        )

    def _migrate_additive(self, conn: sqlite3.Connection) -> None:
        """Idempotently add post-deployment columns (E30-4 migration path)."""
        for table, cols in ADDITIVE_COLUMNS.items():
            if not self._has_table(conn, table):
                continue
            have = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for name, ddl in cols:
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

    @staticmethod
    def _missing_columns(conn: sqlite3.Connection) -> str:
        """'' when every required column exists, else a table(col,col) summary."""
        problems: list[str] = []
        for table, cols in REQUIRED_COLUMNS.items():
            have = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            missing = [c for c in cols if c not in have]
            if missing:
                problems.append(f"{table}({', '.join(missing)})")
        return "; ".join(problems)

    @staticmethod
    def _get(conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM obs_meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row[0])

    @_locked
    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    @property
    def open_error(self) -> str:
        return self._open_error

    @property
    def read_only(self) -> bool:
        """True when the sidecar schema is newer than this build (connect lazily)."""
        with self._lock:
            if self._conn is None and not self._open_error:
                self._connect()
            return self._read_only

    @_locked
    def all_events(self, *, origin: str | None = None, limit: int = 0) -> list[model.RecallEvent]:
        """Raw events in id order (diagnostics/tests; report uses window queries)."""
        conn = self._connect()
        if conn is None:
            return []
        sql = "SELECT * FROM recall_event"
        args: list[Any] = []
        if origin:
            sql += " WHERE origin = ?"
            args.append(origin)
        sql += " ORDER BY id"
        if limit > 0:
            sql += " LIMIT ?"
            args.append(int(limit))
        return [model.row_to_event(r) for r in conn.execute(sql, args).fetchall()]

    # -- writes -------------------------------------------------------------

    @_locked
    def insert_event(self, event: model.RecallEvent) -> int:
        """Insert one recall event; raises so the caller counts it as suppressed."""
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        if self._read_only:
            raise sqlite3.OperationalError("obs schema is newer than this build")
        # Contract A5: the impl domain is enforced at the write boundary too,
        # so a hand-built RecallEvent(impl='garbage') lands as '' (no DB CHECK:
        # adding one would need a table rebuild).
        impl = model.normalize_impl(event.impl)
        if impl != event.impl:
            event.impl = impl
        branch = model.normalize_tokenizer_branch(event.tokenizer_branch)
        if branch != event.tokenizer_branch:
            event.tokenizer_branch = branch
        row = event.to_row()
        cur = conn.execute(_INSERT_SQL, row)
        return int(cur.lastrowid)

    @_locked
    def insert_ref(
        self,
        *,
        session_id: str,
        memory_id: str,
        signal: str,
        event_id: int | None = None,
        overlap_n: int = 0,
        origin: str = "live",
    ) -> int:
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        if signal not in model.SIGNALS:
            raise ValueError(f"unknown ref signal {signal!r}")
        now = self._now()
        local = now.astimezone() if now.tzinfo else now
        cur = conn.execute(
            _REF_SQL,
            (
                _utc_ms(now),
                local.strftime("%Y-%m-%d"),
                session_id or "",
                memory_id,
                event_id,
                signal,
                int(overlap_n),
                origin if origin in model.ORIGINS else "live",
            ),
        )
        return int(cur.lastrowid)

    @staticmethod
    def _delivery_payload(
        injected_ids: Sequence[str] | None,
    ) -> tuple[int | None, str | None]:
        """(injected, injected_ids JSON) for ``record_delivery``.

        ``None`` -> (None, None): legacy call shape, only delivered_at is known.
        ``[]`` -> (0, "[]"): delivered with zero injected memories.
        Otherwise the ids keep input order (no dedup/sort), str()-normalised.
        """
        if injected_ids is None:
            return None, None
        if isinstance(injected_ids, (str, bytes)):
            raise ValueError("injected_ids must be a sequence of ids")
        try:
            ids = [str(mid) for mid in injected_ids]
        except TypeError as exc:
            raise ValueError("injected_ids must be a sequence of ids") from exc
        return len(ids), json.dumps(ids, ensure_ascii=False, separators=(",", ":"))

    @_locked
    def record_delivery(
        self,
        event_id: int,
        *,
        injected_ids: Sequence[str] | None = None,
        at: datetime | None = None,
    ) -> bool:
        """C3 deliver segment: stamp ``delivered_at`` + injected detail on one row.

        One UPDATE writes ``delivered_at``, ``injected`` and ``injected_ids``
        (see ``_delivery_payload``). Idempotent (a second call is a no-op:
        ``AND delivered_at IS NULL``) and a silent no-op when the row was
        already trimmed by retention (0 rows matched, nothing resurrected).
        Returns True only when this call stamped the row.
        """
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        if self._read_only:
            raise sqlite3.OperationalError("obs schema is newer than this build")
        now = at or self._now()
        injected, injected_json = self._delivery_payload(injected_ids)
        cur = conn.execute(
            "UPDATE recall_event SET delivered_at = ?, injected = ?, injected_ids = ?"
            " WHERE id = ? AND delivered_at IS NULL",
            (_utc_ms(now), injected, injected_json, int(event_id)),
        )
        return int(cur.rowcount or 0) == 1

    # -- meta / introspection ----------------------------------------------

    @_locked
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        conn = self._connect()
        if conn is None:
            return default
        value = self._get(conn, key)
        return default if value is None else value

    @_locked
    def set_meta(self, key: str, value: str) -> None:
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        conn.execute(
            "INSERT INTO obs_meta(key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    @_locked
    def size_bytes(self) -> int:
        """Logical size of the sidecar (db + wal), 0 when not created yet."""
        total = 0
        for suffix in ("", "-wal"):
            p = Path(str(self.path) + suffix)
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    @_locked
    def logical_bytes(self) -> int:
        """In-use bytes: (page_count - freelist_count) * page_size (E19 cap loop)."""
        conn = self._connect()
        if conn is None:
            return 0
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        return max(0, page_count - freelist) * page_size

    @_locked
    def page_bytes(self) -> int:
        conn = self._connect()
        if conn is None:
            return 0
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        return page_count * page_size

    @_locked
    def count_events(self, day: str | None = None, *, origin: str | None = None) -> int:
        conn = self._connect()
        if conn is None:
            return 0
        sql = "SELECT COUNT(*) FROM recall_event WHERE 1=1"
        args: list[Any] = []
        if day:
            sql += " AND day = ?"
            args.append(day)
        if origin:
            sql += " AND origin = ?"
            args.append(origin)
        row = conn.execute(sql, args).fetchone()
        return int(row[0]) if row else 0

    @_locked
    def events_for_day(self, day: str, *, origin: str | None = None) -> list[model.RecallEvent]:
        conn = self._connect()
        if conn is None:
            return []
        sql = "SELECT * FROM recall_event WHERE day = ?"
        args: list[Any] = [day]
        if origin:
            sql += " AND origin = ?"
            args.append(origin)
        sql += " ORDER BY id"
        return [model.row_to_event(r) for r in conn.execute(sql, args).fetchall()]


    # -- rollup / retention primitives -------------------------------------

    @contextmanager
    def tx(self) -> Any:
        """Short BEGIN IMMEDIATE transaction (one rolled day or one day delete)."""
        with self._lock:
            conn = self._connect()
            if conn is None:
                raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    @staticmethod
    def _daily_to_row(row: dict[str, Any]) -> tuple[Any, ...]:
        out: list[Any] = []
        for col in DAILY_COLS:
            value = row.get(col)
            if col in DAILY_JSON_COLS and not isinstance(value, str):
                value = json.dumps(value if value is not None else {}, ensure_ascii=False,
                                   separators=(",", ":"))
            out.append(value)
        return tuple(out)

    @staticmethod
    def _row_to_daily(row: sqlite3.Row) -> dict[str, Any]:
        out: dict[str, Any] = {}
        keys = row.keys()
        for col in DAILY_COLS + ("rollup_seq",):
            if col not in keys:
                continue
            value = row[col]
            if col in DAILY_JSON_COLS and isinstance(value, str):
                value = json.loads(value)
            out[col] = value
        return out

    @_locked
    def upsert_daily(self, row: dict[str, Any]) -> int:
        """Insert or replace one obs_daily row; rollup_seq increments (idempotent values)."""
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        vals = self._daily_to_row(row)
        placeholders = ",".join("?" for _ in DAILY_COLS)
        updates = ",".join(f"{c}=excluded.{c}" for c in DAILY_COLS if c != "day")
        cur_seq = conn.execute(
            "SELECT rollup_seq FROM obs_daily WHERE day = ?", (row["day"],)
        ).fetchone()
        seq = int(cur_seq[0]) + 1 if cur_seq is not None else 1
        conn.execute(
            f"INSERT INTO obs_daily ({','.join(DAILY_COLS)}, rollup_seq) VALUES ({placeholders}, ?)"
            f" ON CONFLICT(day) DO UPDATE SET {updates}, rollup_seq = ?",
            (*vals, seq, seq),
        )
        return seq

    @_locked
    def upsert_memory_day(self, day: str, items: dict[str, dict[str, Any]]) -> int:
        """Replace one day's obs_memory_day rows (day-scoped, so it is idempotent)."""
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        conn.execute("DELETE FROM obs_memory_day WHERE day = ?", (day,))
        if items:
            conn.executemany(
                "INSERT INTO obs_memory_day (day, memory_id, injected_n, ref_n, last_tier)"
                " VALUES (?,?,?,?,?)",
                [
                    (day, mid, int(v.get("injected_n", 0)), int(v.get("ref_n", 0)),
                     str(v.get("last_tier", "")))
                    for mid, v in items.items()
                ],
            )
        return len(items)

    @_locked
    def daily_row(self, day: str) -> dict[str, Any] | None:
        conn = self._connect()
        if conn is None:
            return None
        row = conn.execute("SELECT * FROM obs_daily WHERE day = ?", (day,)).fetchone()
        return self._row_to_daily(row) if row is not None else None

    @_locked
    def daily_rows(self, day_from: str, day_to: str) -> list[dict[str, Any]]:
        conn = self._connect()
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT * FROM obs_daily WHERE day >= ? AND day <= ? ORDER BY day",
            (day_from, day_to),
        ).fetchall()
        return [self._row_to_daily(r) for r in rows]

    @_locked
    def rolled_days(self, day_from: str, day_to: str) -> set[str]:
        conn = self._connect()
        if conn is None:
            return set()
        rows = conn.execute(
            "SELECT day FROM obs_daily WHERE day >= ? AND day <= ?", (day_from, day_to)
        ).fetchall()
        return {str(r[0]) for r in rows}

    @_locked
    def memory_day_rows(self, day_from: str, day_to: str) -> list[dict[str, Any]]:
        conn = self._connect()
        if conn is None:
            return []
        rows = conn.execute(
            "SELECT day, memory_id, injected_n, ref_n, last_tier FROM obs_memory_day"
            " WHERE day >= ? AND day <= ? ORDER BY day, memory_id",
            (day_from, day_to),
        ).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def raw_days(self, origins: tuple[str, ...] | None = None) -> list[tuple[str, int, int]]:
        """[(day, n_events, max_event_id)] for raw recall_event rows, oldest first."""
        conn = self._connect()
        if conn is None:
            return []
        sql = "SELECT day, COUNT(*), COALESCE(MAX(id), 0) FROM recall_event"
        args: list[Any] = []
        if origins:
            sql += " WHERE origin IN (" + ",".join("?" for _ in origins) + ")"
            args.extend(origins)
        sql += " GROUP BY day ORDER BY day"
        return [(str(r[0]), int(r[1]), int(r[2])) for r in conn.execute(sql, args).fetchall()]

    @_locked
    def raw_events_between(
        self,
        day_from: str,
        day_to: str,
        origins: tuple[str, ...] | None = None,
        channel: str | None = None,
    ) -> list[model.RecallEvent]:
        conn = self._connect()
        if conn is None:
            return []
        sql = "SELECT * FROM recall_event WHERE day >= ? AND day <= ?"
        args: list[Any] = [day_from, day_to]
        if origins:
            sql += " AND origin IN (" + ",".join("?" for _ in origins) + ")"
            args.extend(origins)
        if channel is not None:
            sql += " AND channel = ?"
            args.append(channel)
        sql += " ORDER BY id"
        return [model.row_to_event(r) for r in conn.execute(sql, args).fetchall()]

    @_locked
    def raw_refs_between(
        self, day_from: str, day_to: str, origins: tuple[str, ...] | None = None
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        if conn is None:
            return []
        sql = (
            "SELECT id, ts, day, session_id, memory_id, event_id, signal, overlap_n, origin"
            " FROM observe_ref WHERE day >= ? AND day <= ?"
        )
        args: list[Any] = [day_from, day_to]
        if origins:
            sql += " AND origin IN (" + ",".join("?" for _ in origins) + ")"
            args.extend(origins)
        sql += " ORDER BY id"
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    @_locked
    def delete_raw_day(self, day: str) -> int:
        conn = self._connect()
        if conn is None:
            return 0
        cur = conn.execute("DELETE FROM recall_event WHERE day = ?", (day,))
        cur2 = conn.execute("DELETE FROM observe_ref WHERE day = ?", (day,))
        return int(cur.rowcount or 0) + int(cur2.rowcount or 0)

    @_locked
    def delete_daily_before(self, cutoff_day: str) -> int:
        conn = self._connect()
        if conn is None:
            return 0
        cur = conn.execute("DELETE FROM obs_daily WHERE day < ?", (cutoff_day,))
        cur2 = conn.execute("DELETE FROM obs_memory_day WHERE day < ?", (cutoff_day,))
        return int(cur.rowcount or 0) + int(cur2.rowcount or 0)

    @_locked
    def max_event_id(self) -> int:
        conn = self._connect()
        if conn is None:
            return 0
        row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM recall_event").fetchone()
        return int(row[0]) if row else 0

    @_locked
    def vacuum(self) -> None:
        conn = self._connect()
        if conn is None:
            return
        conn.execute("VACUUM")

    @_locked
    def ping(self) -> float:
        """Round-trip ms of a trivial write-path probe (used by health tests)."""
        conn = self._connect()
        if conn is None:
            raise sqlite3.OperationalError(self._open_error or "obs store unavailable")
        t0 = time.perf_counter()
        conn.execute("SELECT 1").fetchone()
        return (time.perf_counter() - t0) * 1000.0


__all__ = [
    "ADDITIVE_COLUMNS",
    "DAILY_COLS",
    "REQUIRED_COLUMNS",
    "StaleSchemaError",
    "DAILY_JSON_COLS",
    "DDL",
    "ENV_OBS",
    "ENV_OBS_DB",
    "OBS_FILENAME",
    "ObsStore",
    "resolve_obs_path",
]
