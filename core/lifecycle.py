"""Lifecycle operations over a LedgerStore: supersede, delete/restore, decay, prune, dedup.

Semantics are the verified Brain4Agent rules (architecture §6), re-stated here
because each one has a failure mode behind it:

* **supersede** is a redirect, not a hide: the old row stays indexed, keeps its
  words, and the replacement *inherits* the old tags and index tokens so a query
  phrased in the old vocabulary still lands on the new fact. The old validity
  window closes at the replacement's ``valid_from`` (a real instant), never at
  ``now()``.
* **delete** archives the row into ``graveyard`` in the same transaction, with
  ``reason`` and ``deleted_at``; **restore** puts the original id, weight,
  access count, tags and windows back.
* **decay / prune** are guarded: previously accessed rows never decay, a single
  prune may remove at most half of a store (guard disabled below 10 rows), and a
  dry run never writes and never raises.
* **duplicates** only reports; it never merges.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from core.store import (
    GRAVEYARD_CAP,
    RAW_TURN_GLOBAL_CAP,
    RAW_TURN_RETENTION_DAYS,
    RAW_TURN_SESSION_MAX_BYTES,
    RAW_TURN_SESSION_MAX_ROWS,
    RAW_TURN_TRIM_REASON,
    TOMBSTONE_TTL_DAYS,
    LedgerStore,
    session_key_of,
)
from core.taxonomy import content_hash

_MEMORY_COLS = (
    "id, kind, text, index_text, tags, project, cwd, profile, session_id, source, "
    "valid_from, valid_to, known_from, known_to, superseded_by, weight, "
    "access_count, content_hash, version, tokens, created_at"
)

MIN_ROWS_FOR_PRUNE_GUARD = 10
MAX_PRUNE_FRACTION = 0.5
SINGLE_PRUNE_LIMIT = 1
REINFORCE_DELTA = 0.03


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _enforce_graveyard_cap(conn: sqlite3.Connection, cap: int = GRAVEYARD_CAP) -> int:
    cur = conn.execute(
        "DELETE FROM graveyard WHERE grave_seq NOT IN"
        " (SELECT grave_seq FROM graveyard ORDER BY grave_seq DESC LIMIT ?)",
        (int(cap),),
    )
    return cur.rowcount


def _insert_tombstones(
    conn: sqlite3.Connection, row: sqlite3.Row, reason: str, stamp: str
) -> int:
    """Write hash-only tombstones for one archived row.

    ``match_kind=0`` is the whole row content hash, ``match_kind=1`` is each
    ``turn`` line-segment hash (``text.split("\n")``); the tombstone table
    never stores text. Rows without a session key are not tombstoned (the
    archiver is session-scoped). Only raw_turn retention and explicit user
    deletes call this — prune/dedupe/supersede never do.
    """
    sid = session_key_of(row["session_id"], row["tags"])
    if not sid:
        return 0
    source = str(row["source"] or "")
    text = str(row["text"] or "")
    chash = row["content_hash"] or content_hash(text)
    entries: list[tuple[str, str, int, str, str, str]] = [
        (sid, chash, 0, source, reason, stamp)
    ]
    if source == "turn":
        seen: set[str] = {chash}
        for line in text.split("\n"):
            seg = line.strip("\n")
            if not seg.strip():
                continue
            sh = content_hash(seg)
            if sh in seen:
                continue
            seen.add(sh)
            entries.append((sid, sh, 1, source, reason, stamp))
    conn.executemany(
        "INSERT OR IGNORE INTO tombstone"
        " (session_key, content_hash, match_kind, source, reason, created_at)"
        " VALUES (?,?,?,?,?,?)",
        entries,
    )
    return len(entries)


def _prune_tombstones(conn: sqlite3.Connection, cutoff: str) -> int:
    cur = conn.execute("DELETE FROM tombstone WHERE created_at < ?", (cutoff,))
    return cur.rowcount


def _archive_row(conn: sqlite3.Connection, memory_id: str, reason: str) -> bool:
    row = conn.execute(
        f"SELECT {_MEMORY_COLS} FROM memories WHERE id = ?", (memory_id,)
    ).fetchone()
    if row is None:
        return False
    # OR REPLACE: a re-added id whose earlier tombstone is still there (A23)
    conn.execute(
        f"INSERT OR REPLACE INTO graveyard ({_MEMORY_COLS}, deleted_at, reason)"
        f" SELECT {_MEMORY_COLS}, ?, ? FROM memories WHERE id = ?",
        (_now(), reason, memory_id),
    )
    conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
    _enforce_graveyard_cap(conn)
    return True


# -- supersede ---------------------------------------------------------------


def supersede(store: LedgerStore, old_id: str, new_id: str) -> bool:
    """Point ``old_id`` at ``new_id``. Returns False when already linked so."""
    if old_id == new_id:
        raise ValueError("a memory cannot supersede itself")
    with store.tx() as conn:
        old = conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories WHERE id = ?", (old_id,)
        ).fetchone()
        new = conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories WHERE id = ?", (new_id,)
        ).fetchone()
        if old is None or new is None:
            raise LookupError(f"supersede needs both rows: old={old_id!r} new={new_id!r}")
        if old["superseded_by"] == new_id:
            store.mark_dirty()
            return False
        if old["superseded_by"]:
            raise ValueError(f"{old_id!r} is already superseded by {old['superseded_by']!r}")
        # Cycle check: walking from the replacement must never reach the old row.
        seen: set[str] = {new_id}
        cursor = new["superseded_by"]
        while cursor:
            if cursor == old_id:
                raise ValueError("supersede would create a cycle")
            if cursor in seen:
                raise ValueError("supersede chain already has a cycle")
            seen.add(cursor)
            nxt = conn.execute(
                "SELECT superseded_by FROM memories WHERE id = ?", (cursor,)
            ).fetchone()
            if nxt is None:
                break
            cursor = nxt["superseded_by"]
        # Ruling 32 / B4A alignment: an inverted validity window is refused, the
        # old row closes at the replacement's known_from (a real instant, never
        # now()), and the replacement's version is old.version + 1 so a chain
        # A(1) -> B(2) -> C(3) numbers monotonically.
        if (
            new["valid_from"]
            and old["valid_from"]
            and str(new["valid_from"]) < str(old["valid_from"])
        ):
            raise ValueError(
                f"inverted validity window: new.valid_from={new['valid_from']!r}"
                f" < old.valid_from={old['valid_from']!r}"
            )
        close_at = new["valid_from"] or new["known_from"] or _now()
        close_known = new["known_from"] or _now()
        next_version = int(old["version"] or 1) + 1
        old_tags = old["tags"].split() if old["tags"] else []
        new_tags = new["tags"].split() if new["tags"] else []
        merged_tags = list(dict.fromkeys(new_tags + old_tags))
        merged_tokens = list(
            dict.fromkeys(
                (new["tokens"].split() if new["tokens"] else [])
                + (old["tokens"].split() if old["tokens"] else [])
            )
        )
        conn.execute(
            "UPDATE memories SET superseded_by = ?, valid_to = ?, known_to = ? WHERE id = ?",
            (new_id, close_at, close_known, old_id),
        )
        conn.execute(
            "UPDATE memories SET tags = ?, tokens = ?, version = ? WHERE id = ?",
            (" ".join(merged_tags), " ".join(merged_tokens), next_version, new_id),
        )
    store.mark_dirty()
    return True


def unsupersede(store: LedgerStore, old_id: str) -> bool:
    """Undo the redirect only. Inherited tags/tokens are deliberately not revoked."""
    with store.tx() as conn:
        cur = conn.execute(
            "UPDATE memories SET superseded_by = NULL, valid_to = NULL, known_to = NULL"
            " WHERE id = ? AND superseded_by IS NOT NULL",
            (old_id,),
        )
    store.mark_dirty()
    return cur.rowcount > 0


# -- delete / restore --------------------------------------------------------


def delete(store: LedgerStore, memory_id: str, *, reason: str = "manual") -> bool:
    """Explicit user delete: archive to graveyard AND tombstone its hashes.

    Tombstones are written only for raw_turn retention trims and explicit
    deletes (never for prune/dedupe/supersede), so the archiver skips exactly
    the content the user/retention removed.
    """
    with store.tx() as conn:
        row = conn.execute(
            f"SELECT {_MEMORY_COLS} FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        ok = _archive_row(conn, memory_id, reason)
        if ok and row is not None:
            _insert_tombstones(conn, row, reason, _now())
    store.mark_dirty(removed=[memory_id] if ok else [])
    return ok


def restore(
    store: LedgerStore,
    *,
    memory_id: str | None = None,
    session_id: str | None = None,
) -> int:
    """Restore one graveyard row by id, or the newest one of a session."""
    with store.tx() as conn:
        if memory_id is not None:
            row = conn.execute(
                "SELECT grave_seq, id FROM graveyard WHERE id = ?", (memory_id,)
            ).fetchone()
        elif session_id is not None:
            row = conn.execute(
                "SELECT grave_seq, id FROM graveyard WHERE session_id = ?"
                " ORDER BY grave_seq DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        else:
            raise ValueError("restore needs memory_id or session_id")
        if row is None:
            return 0
        exists = conn.execute(
            "SELECT 1 FROM memories WHERE id = ?", (row["id"],)
        ).fetchone()
        if exists is not None:
            return 0
        info = conn.execute(
            "SELECT session_id, tags, content_hash, source, text"
            " FROM graveyard WHERE grave_seq = ?",
            (row["grave_seq"],),
        ).fetchone()
        conn.execute(
            f"INSERT INTO memories ({_MEMORY_COLS})"
            f" SELECT {_MEMORY_COLS} FROM graveyard WHERE grave_seq = ?",
            (row["grave_seq"],),
        )
        conn.execute("DELETE FROM graveyard WHERE grave_seq = ?", (row["grave_seq"],))
        if info is not None:
            # The restored row is live again: drop its tombstones so the
            # archiver's live_turn_covers / has_session_content take over.
            sid = session_key_of(info["session_id"], info["tags"])
            if sid:
                hashes = {info["content_hash"] or content_hash(str(info["text"] or ""))}
                if str(info["source"] or "") == "turn":
                    for line in str(info["text"] or "").split("\n"):
                        seg = line.strip("\n")
                        if seg.strip():
                            hashes.add(content_hash(seg))
                placeholders = ",".join("?" for _ in hashes)
                conn.execute(
                    f"DELETE FROM tombstone WHERE session_key = ?"
                    f" AND content_hash IN ({placeholders})",
                    (sid, *hashes),
                )
    store.mark_dirty()
    return 1


def graveyard_size(store: LedgerStore) -> int:
    with store._lock:  # same lock as every other connection touch (P2 audit)
        return int(store.conn.execute("SELECT COUNT(*) FROM graveyard").fetchone()[0])


# -- reinforcement / decay / prune -------------------------------------------


def record_access(
    store: LedgerStore, memory_id: str, *, delta: float = REINFORCE_DELTA
) -> float | None:
    """Count a recall and nudge weight up, capped at 1.0."""
    with store.tx() as conn:
        cur = conn.execute(
            "UPDATE memories SET access_count = access_count + 1,"
            " weight = MIN(1.0, weight + ?) WHERE id = ?",
            (float(delta), memory_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute(
            "SELECT weight FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
    store.mark_dirty()
    return float(row["weight"]) if row is not None else None


def decay(
    store: LedgerStore,
    *,
    factor: float = 0.95,
    dry_run: bool = False,
    protect_accessed: bool = True,
) -> dict[str, object]:
    """Multiply weights by ``factor`` (guard: accessed rows are untouched)."""
    try:
        factor = float(factor)  # A22: dry_run must never raise on a bad factor
    except (TypeError, ValueError):
        if dry_run:
            return {"error": f"factor must be a number, got {factor!r}", "dry_run": True}
        raise ValueError(f"factor must be a number, got {factor!r}") from None
    if not 0.0 < factor <= 1.0:
        if dry_run:
            return {"error": f"factor must be in (0, 1], got {factor}", "dry_run": True}
        raise ValueError(f"factor must be in (0, 1], got {factor}")
    where = "WHERE access_count = 0" if protect_accessed else ""
    try:
        with store.tx() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            protected = (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE access_count >= 1"
                    ).fetchone()[0]
                )
                if protect_accessed
                else 0
            )
            if dry_run:
                touched = int(
                    conn.execute(f"SELECT COUNT(*) FROM memories {where}").fetchone()[0]
                )
            else:
                cur = conn.execute(
                    f"UPDATE memories SET weight = MAX(0.0, weight * ?) {where}",
                    (float(factor),),
                )
                touched = cur.rowcount
        if not dry_run:
            store.mark_dirty()
        return {
            "scanned": total,
            "touched": touched,
            "protected": protected,
            "factor": factor,
            "dry_run": dry_run,
        }
    except Exception as exc:  # dry_run must never raise
        if dry_run:
            return {"error": f"{type(exc).__name__}: {exc}", "dry_run": True}
        raise


def prune(
    store: LedgerStore,
    *,
    floor: float = 0.2,
    dry_run: bool = False,
    max_fraction: float = MAX_PRUNE_FRACTION,
    min_rows_for_guard: int = MIN_ROWS_FOR_PRUNE_GUARD,
    protect_accessed: bool = True,
    reason: str = "decay-prune",
) -> dict[str, object]:
    """Archive rows whose weight fell under ``floor``.

    Guard: with at least ``min_rows_for_guard`` live rows a single pass removes
    at most ``max_fraction`` of the store (lowest weights first). Below that
    floor the guard stands down — on nine rows it would only block deleting one.
    """
    try:
        access_clause = " AND access_count = 0" if protect_accessed else ""
        with store.tx() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            candidates = conn.execute(
                "SELECT id, weight FROM memories WHERE weight < ?" + access_clause
                + " ORDER BY weight ASC, id ASC",
                (float(floor),),
            ).fetchall()
            allowed = len(candidates)
            if total >= min_rows_for_guard:
                allowed = min(allowed, int(total * max_fraction))
            chosen = [r["id"] for r in candidates[:allowed]]
            removed = 0
            if not dry_run:
                for mid in chosen:
                    if _archive_row(conn, mid, reason):
                        removed += 1
        if not dry_run:
            store.mark_dirty()
        return {
            "scanned": total,
            "candidates": len(candidates),
            "would_remove": len(chosen),
            "removed": removed,
            "guard_active": total >= min_rows_for_guard,
            "dry_run": dry_run,
        }
    except Exception as exc:  # dry_run must never raise
        if dry_run:
            return {"error": f"{type(exc).__name__}: {exc}", "dry_run": True}
        raise


# -- raw_turn retention window ----------------------------------------------


def trim_raw_turns(
    store: LedgerStore,
    *,
    days: int = RAW_TURN_RETENTION_DAYS,
    per_session: int = RAW_TURN_SESSION_MAX_ROWS,
    session_bytes: int = RAW_TURN_SESSION_MAX_BYTES,
    global_cap: int = RAW_TURN_GLOBAL_CAP,
    now: datetime | None = None,
    dry_run: bool = False,
    reason: str = RAW_TURN_TRIM_REASON,
) -> dict[str, object]:
    """Layered raw_turn retention: 7 days -> per-session rows -> per-session
    bytes -> global live-row cap, applied in that order.

    Every trimmed row is archived to ``graveyard`` (restorable) BEFORE it is
    deleted from ``memories``, inside one transaction; rows are never
    de-duplicated. Newest rows survive: each stage walks rows newest-first
    (``created_at DESC, rowid DESC``) and keeps a prefix within its limit.

    Every trimmed row also writes hash-only ``tombstone`` rows (same
    transaction) so the archiver never re-inserts it; tombstones older than
    ``TOMBSTONE_TTL_DAYS`` are pruned here, and are never count-evicted.

    NOTE on the global cap: it counts ALL live memories but only ever trims
    raw_turn rows, so with many non-raw_turn rows ``live_after`` can remain
    > 5000 — ``<= 5000`` is a soft cap for raw_turn (not a memories-table
    invariant).
    """
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    stamp = now_dt.astimezone(UTC).isoformat(timespec="seconds")
    cutoff = (now_dt.astimezone(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
    stages = {
        "expired": 0,
        "per_session_rows": 0,
        "per_session_bytes": 0,
        "global_cap": 0,
    }
    with store.tx() as conn:
        total_live = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        rows = conn.execute(
            "SELECT rowid AS _rid, id, session_id, tags, text, created_at,"
            " content_hash, source"
            " FROM memories WHERE kind = 'raw_turn'"
            " ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
        scanned = len(rows)
        removed: dict[str, str] = {}
        survivors: list[sqlite3.Row] = []
        # Stage 1: age
        for row in rows:
            if str(row["created_at"] or "") < cutoff:
                removed[row["id"]] = "expired"
            else:
                survivors.append(row)
        # Stages 2 + 3: per-session row count and byte budget (newest prefix)
        kept_rows: list[sqlite3.Row] = []
        state: dict[str, tuple[int, int]] = {}
        for row in survivors:
            sid = session_key_of(row["session_id"], row["tags"])
            if sid is None:
                kept_rows.append(row)
                continue
            count, used = state.get(sid, (0, 0))
            size = len(str(row["text"] or "").encode("utf-8"))
            if count >= int(per_session):
                removed[row["id"]] = "per_session_rows"
                continue
            if used + size > int(session_bytes):
                removed[row["id"]] = "per_session_bytes"
                continue
            state[sid] = (count + 1, used + size)
            kept_rows.append(row)
        # Stage 4: global live-row cap (all kinds count; trim oldest raw_turns)
        excess = max(0, (total_live - len(removed)) - int(global_cap))
        if excess > 0:
            for row in reversed(kept_rows):
                if excess <= 0:
                    break
                removed[row["id"]] = "global_cap"
                excess -= 1
        for row in rows:
            stage_name = removed.get(row["id"])
            if stage_name:
                stages[stage_name] += 1
        deleted = 0
        if not dry_run and removed:
            for row in rows:
                mid = row["id"]
                if mid not in removed:
                    continue
                conn.execute(
                    f"INSERT OR REPLACE INTO graveyard ({_MEMORY_COLS}, deleted_at, reason)"
                    f" SELECT {_MEMORY_COLS}, ?, ? FROM memories WHERE id = ?",
                    (stamp, reason, mid),
                )
                _insert_tombstones(conn, row, reason, stamp)
                cur = conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
                deleted += cur.rowcount
            if deleted:
                _enforce_graveyard_cap(conn)
        if not dry_run:
            # 90-day TTL pruning (safe: archiver lookback <= 7 days; see
            # TOMBSTONE_TTL_DAYS comment — raise both together if ever needed).
            ttl_cutoff = (
                now_dt.astimezone(UTC) - timedelta(days=TOMBSTONE_TTL_DAYS)
            ).isoformat(timespec="seconds")
            _prune_tombstones(conn, ttl_cutoff)
    removed_n = deleted if not dry_run else len(removed)
    if not dry_run and deleted:
        store.mark_dirty()
    return {
        "scanned": scanned,
        "removed": removed_n,
        "would_remove": len(removed),
        "stages": stages,
        "live_before": total_live,
        "live_after": total_live - removed_n,
        "raw_turns_after": scanned - removed_n,
        "dry_run": bool(dry_run),
        "reason": reason,
    }


# -- reports -----------------------------------------------------------------


def duplicates(store: LedgerStore, *, min_size: int = 2) -> list[dict[str, object]]:
    """Exact-duplicate report (normalized content hash). Report only, never merges."""
    with store._lock:
        return _duplicates_unlocked(store, min_size)


def _duplicates_unlocked(store: LedgerStore, min_size: int) -> list[dict[str, object]]:
    rows = store.conn.execute(
        "SELECT content_hash, GROUP_CONCAT(id) AS ids, COUNT(*) AS n FROM memories"
        " WHERE superseded_by IS NULL GROUP BY content_hash"
        " HAVING COUNT(*) >= ? ORDER BY n DESC, content_hash",
        (int(min_size),),
    ).fetchall()
    out: list[dict[str, object]] = []
    for r in rows:
        out.append({"content_hash": r["content_hash"], "ids": r["ids"].split(","), "size": int(r["n"])})
    return out
