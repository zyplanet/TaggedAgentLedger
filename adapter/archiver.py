"""Nightly archiver: Hermes ``state.db`` (read-only) -> ledger store.

Deterministic script, no model, no network, safe to re-run.

Reading the source
------------------
The live ``state.db`` is opened with ``mode=ro`` (SQLite's own locking, and it
sees rows still living in the ``-wal`` file). **Copying only the main file is
not a snapshot** — the live database keeps megabytes in ``state.db-wal``
(measured on this machine), so a main-file copy silently loses the newest
messages. When a snapshot file is wanted, use ``snapshot_with_backup_api``
(sqlite3's online backup API) or copy all three files together.

Idempotency
-----------
``archive_watermark(profile, session_id)`` stores the highest message rowid
already handled for that session. A re-run of the same window sees no new rows
(inserted=0) and leaves the watermark where it was.

Overlap with live writes
------------------------
The window is "yesterday", whose messages were often already written in real
time by ``sync_turn`` (source='turn'). Those are skipped and counted as
``skipped_live_written`` when the store already holds the message content in a
live turn row of the same session (exact hash or full-line segment of the
"user\\nassistant" turn text). Session matching is the 4-way boundary tag
match, so ``session:sess-short`` never matches ``session:sess-short-extension``.
The lookup is fail-open: a store error archives the message rather than
silently dropping it, and bumps ``fail_open_errors``. The same coverage check
runs against graveyard tombstones (``graveyard_covers``), so a raw_turn row
trimmed by retention is never re-inserted by a later run.

Reconciliation
--------------
Per session: ``candidates == inserted + skipped_compressed + skipped_inactive +
skipped_empty + skipped_live_written + skipped_error``. The report carries the
equation per session and in total so a mismatch is visible, not averaged away.

Oversize messages
-----------------
A single message longer than ``core.store.MAX_CONTENT_CHARS`` would be rejected
by ``store.add`` and used to block the session watermark forever. The archiver
now truncates it to a bounded prefix plus one fixed marker
(``\n…[archiver truncated N chars]``) and stores that; the row still counts as
``inserted`` in the reconciliation, and the truncation is reported separately
as the auxiliary counter ``truncated_oversize`` (NOT part of COUNT_KEYS).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Sequence

from adapter.topics import heuristic_topics, resolve_project

try:  # plugin layout: adapter/ and core/ sit next to each other
    from core.paths import resolve_db_path
    from core.store import MAX_CONTENT_CHARS, LedgerStore, open_readonly
    from core.taxonomy import build_tags
except ImportError:  # pragma: no cover - python -m adapter.archiver run from elsewhere
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from core.paths import resolve_db_path
    from core.store import MAX_CONTENT_CHARS, LedgerStore, open_readonly
    from core.taxonomy import build_tags

DEFAULT_REPORT_DIR_NAME = "hermes-memory-reports"
DEFAULT_LOOKBACK_HOURS = 72.0
MAX_LOOKBACK_HOURS = 24.0 * 366.0  # 1 year; beyond that epoch math overflows (A13)
ENV_LOOKBACK_HOURS = "LEDGER_ARCHIVE_LOOKBACK_HOURS"

SKIP_COMPRESSED = "skipped_compressed"
SKIP_INACTIVE = "skipped_inactive"
SKIP_EMPTY = "skipped_empty"
SKIP_LIVE = "skipped_live_written"
SKIP_ERROR = "skipped_error"
COUNT_KEYS = ("inserted", SKIP_COMPRESSED, SKIP_INACTIVE, SKIP_EMPTY, SKIP_LIVE, SKIP_ERROR)
# Auxiliary counter: NOT part of COUNT_KEYS (the reconciled message is already
# counted as ``inserted``; summing this too would double-count it).
TRUNCATED_OVERSIZE = "truncated_oversize"
AUX_KEYS = (TRUNCATED_OVERSIZE,)

# Head-truncation constants (plan A: store a bounded prefix, never skip).
OVERSIZE_HEAD_RESERVE = 64
TRUNC_MARKER = "\n…[archiver truncated {dropped} chars]"


def truncate_oversize(text: str, limit: int = MAX_CONTENT_CHARS) -> tuple[str, bool]:
    """Cap ``text`` at ``limit`` chars with one fixed marker; (text, truncated)."""
    if len(text) <= limit:
        return text, False
    keep = limit - OVERSIZE_HEAD_RESERVE
    dropped = len(text) - keep
    return text[:keep] + TRUNC_MARKER.format(dropped=dropped), True


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _iso_from_epoch(epoch: float | None) -> str:
    if epoch is None:
        return _now_iso()
    return datetime.fromtimestamp(float(epoch), UTC).isoformat(timespec="seconds")


def day_window(day: str | date | None, *, now: datetime | None = None) -> tuple[float, float]:
    """UTC day ``[00:00, 24:00)`` as epoch floats. ``None`` = yesterday (UTC)."""
    if day is None:
        today = (now or datetime.now(UTC)).astimezone(UTC).date()
        target = today - timedelta(days=1)
    elif isinstance(day, date):
        target = day
    else:
        target = date.fromisoformat(str(day)[:10])
    start = datetime.combine(target, time.min, tzinfo=UTC)
    end = start + timedelta(days=1)
    return start.timestamp(), end.timestamp()


def parse_lookback_hours(
    raw: Any, default: float = DEFAULT_LOOKBACK_HOURS
) -> tuple[float, str | None]:
    """Parse a lookback value; bad input falls back to ``default`` with a warning.

    Never raises: a cron job must not die because someone exported a typo into
    ``LEDGER_ARCHIVE_LOOKBACK_HOURS``. Zero, negative, NaN, inf and non-numeric
    values all take the fallback and report the reason.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return float(default), None
    try:
        if isinstance(raw, bool):
            raise ValueError("bool")
        hours = float(raw)
        if (
            not (hours > 0.0)
            or hours != hours
            or hours > MAX_LOOKBACK_HOURS
        ):
            raise ValueError("out of range")
    except (TypeError, ValueError):
        return float(default), f"invalid lookback hours {raw!r}; using default {default:g}h"
    return hours, None


def env_lookback_hours() -> tuple[float, str | None]:
    return parse_lookback_hours(os.environ.get(ENV_LOOKBACK_HOURS, ""))


def lookback_window(hours: float, *, now: datetime | None = None) -> tuple[float, float]:
    """Rolling half-open window ``[now - hours, now)`` as epoch floats.

    The end is "now" (not a day boundary) so a machine that was off overnight
    picks the gap up on the next run; the watermark keeps overlapping runs
    idempotent.
    """
    if not (hours > 0.0):
        raise ValueError(f"lookback hours must be positive, got {hours}")
    end = (now or datetime.now(UTC)).timestamp()
    return end - float(hours) * 3600.0, end


def list_state_dbs(hermes_root: str | Path) -> list[tuple[str, Path]]:
    """``(profile, state.db)`` for the default home and every ``profiles/<name>``."""
    root = Path(hermes_root)
    out: list[tuple[str, Path]] = []
    default_db = root / "state.db"
    if default_db.is_file():
        out.append(("default", default_db))
    profiles_dir = root / "profiles"
    if profiles_dir.is_dir():
        for child in sorted(profiles_dir.iterdir()):
            db = child / "state.db"
            if child.is_dir() and db.is_file():
                out.append((child.name, db))
    return out


def snapshot_with_backup_api(src: str | Path, dest: str | Path) -> Path:
    """Consistent snapshot of a live SQLite db via the online backup API."""
    src_path = Path(src)
    dest_path = Path(dest)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    source = open_readonly(src_path)
    target = sqlite3.connect(str(dest_path))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return dest_path


@dataclass
class SourceSession:
    profile: str
    session_id: str
    project: str
    cwd: str | None
    activity: float


def _project_of(
    project_id: Any, cwd: Any, hermes_home: str | Path | None = None
) -> str:
    """Project slug for an archived session — the shared D6 resolver.

    ``project_id`` -> ``projects.slug``; else ``cwd`` longest folder prefix in
    ``projects.db``; else ``cwd`` basename slug; else ``general``. The live path
    calls the same function with ``cwd=kwargs["cwd"]`` so archive and live rows
    share one project namespace; a missing/unreadable projects.db fails open to
    the basename rule.
    """
    return resolve_project(
        project_id=str(project_id) if project_id else None,
        cwd=str(cwd) if cwd else None,
        hermes_home=hermes_home,
    )


def _open_source(db_path: Path, snapshot_dir: Path | None) -> sqlite3.Connection:
    if snapshot_dir is None:
        return open_readonly(db_path)
    snap = snapshot_with_backup_api(db_path, Path(snapshot_dir) / f"{db_path.parent.name or 'default'}-state.db")
    return open_readonly(snap)


def _sessions_in_window(conn: sqlite3.Connection, since: float, until: float) -> list[tuple]:
    return conn.execute(
        "SELECT id, cwd, project_id, profile_name,"
        " COALESCE(last_activity_at, started_at) AS activity"
        " FROM sessions"
        " WHERE COALESCE(last_activity_at, started_at) >= ?"
        "   AND COALESCE(last_activity_at, started_at) < ?"
        " ORDER BY activity, id",
        (since, until),
    ).fetchall()


def _messages_after(conn: sqlite3.Connection, session_id: str, after_rowid: int) -> list[tuple]:
    """Active messages after the watermark (D3: inactive rows filtered in SQL)."""
    return conn.execute(
        "SELECT id, role, content, _compressed_summary, active, timestamp"
        " FROM messages WHERE session_id = ? AND id > ?"
        " AND (active IS NULL OR active = 1) ORDER BY id",
        (session_id, after_rowid),
    ).fetchall()


def _inactive_count(conn: sqlite3.Connection, session_id: str, after_rowid: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE session_id = ? AND id > ? AND active = 0",
        (session_id, after_rowid),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def _archive_session(
    store: LedgerStore,
    conn: sqlite3.Connection,
    profile: str,
    row: tuple,
    *,
    dry_run: bool,
    hermes_home: str | Path | None = None,
) -> dict[str, Any]:
    """Archive one session. Non-dry runs hold ONE write transaction (A03)."""
    if dry_run:
        return _archive_session_inner(
            store, conn, profile, row, dry_run=True, hermes_home=hermes_home
        )
    # A03: BEGIN IMMEDIATE + watermark re-read inside the tx. Two overlapping
    # archivers (cron + manual backfill) serialise here: the second sees the
    # first's watermark and finds no candidates instead of writing rows twice.
    with store.tx():
        return _archive_session_inner(
            store, conn, profile, row, dry_run=False, hermes_home=hermes_home
        )


def _archive_session_inner(
    store: LedgerStore,
    conn: sqlite3.Connection,
    profile: str,
    row: tuple,
    *,
    dry_run: bool,
    hermes_home: str | Path | None = None,
) -> dict[str, Any]:
    session_id = str(row["id"])
    project = _project_of(row["project_id"], row["cwd"], hermes_home)
    wm_before = store.watermark(profile, session_id)
    messages = _messages_after(conn, session_id, wm_before)
    skipped_inactive = _inactive_count(conn, session_id, wm_before)
    inactive_max = wm_before
    if skipped_inactive:
        last = conn.execute(
            "SELECT MAX(id) AS mx FROM messages WHERE session_id = ? AND id > ? AND active = 0",
            (session_id, wm_before),
        ).fetchone()
        if last is not None and last["mx"] is not None:
            inactive_max = max(inactive_max, int(last["mx"]))
    counts = {key: 0 for key in COUNT_KEYS + AUX_KEYS}
    counts[SKIP_INACTIVE] = skipped_inactive
    fail_open_errors = 0
    handled_rowid = wm_before  # rows up to here are fully handled (skipped or inserted)
    blocked = False

    for msg in messages:
        rowid = int(msg["id"])
        content = msg["content"] if msg["content"] is not None else ""
        if msg["_compressed_summary"]:
            counts[SKIP_COMPRESSED] += 1
            handled_rowid = max(handled_rowid, rowid)
            continue
        if not str(content).strip():
            counts[SKIP_EMPTY] += 1
            handled_rowid = max(handled_rowid, rowid)
            continue
        content, was_truncated = truncate_oversize(str(content))
        if was_truncated:
            counts[TRUNCATED_OVERSIZE] += 1
        try:
            covered = store.live_turn_covers(session_id, str(content))
            if not covered:
                # Rows trimmed by raw_turn retention (or deleted) live on as
                # graveyard tombstones: never re-insert them on the next run.
                covered = store.graveyard_covers(session_id, str(content))
        except Exception:  # fail-open: archive rather than drop
            covered = False
            fail_open_errors += 1
        if covered:
            counts[SKIP_LIVE] += 1
            handled_rowid = max(handled_rowid, rowid)
            continue
        role = str(msg["role"] or "unknown")
        try:
            tags = build_tags(
                project=project,
                profile=profile,
                session=session_id,
                topics=heuristic_topics(str(content)),
                extra=[f"role:{role}"],
            )
            if not dry_run:
                store.add(
                    kind="raw_turn",
                    tags=tags,
                    text=str(content),
                    project=project,
                    profile=profile,
                    session_id=session_id,
                    source="archive",
                    created_at=_iso_from_epoch(msg["timestamp"]),
                    known_from=_iso_from_epoch(msg["timestamp"]),
                )
            counts["inserted"] += 1
            handled_rowid = max(handled_rowid, rowid)
        except Exception:
            # A02: the watermark must never move past a failed message. Stop at
            # that message (nothing after it is inserted now; the retry resumes
            # from handled_rowid and never writes a duplicate).
            counts[SKIP_ERROR] += 1
            fail_open_errors += 1
            blocked = True
            break

    if not dry_run:
        wm_target = handled_rowid if blocked else max(handled_rowid, inactive_max)
        if wm_target > wm_before:
            store.set_watermark(profile, session_id, wm_target)

    candidates = len(messages) + skipped_inactive
    reconciled = candidates == sum(counts[key] for key in COUNT_KEYS)
    watermark_after = wm_before if dry_run else (handled_rowid if blocked else max(handled_rowid, inactive_max))
    return {
        "session_id": session_id,
        "project": project,
        "candidates": candidates,
        "watermark_before": wm_before,
        "watermark_after": watermark_after,
        "reconciled": reconciled,
        "fail_open_errors": fail_open_errors,
        **counts,
    }


def archive(
    store: LedgerStore,
    hermes_root: str | Path,
    *,
    since: float,
    until: float,
    dry_run: bool = False,
    profiles: Sequence[str] | None = None,
    snapshot_dir: str | Path | None = None,
    window_mode: str = "date",
    lookback_hours: float | None = None,
    warning: str | None = None,
) -> dict[str, Any]:
    """Archive every message of sessions whose activity falls in ``[since, until)``.

    ``window_mode`` is "date" (a UTC day, used for drills/reconciliation) or
    "lookback" (rolling ``[now - lookback_hours, now)`` used by the cron job).
    """
    root = Path(hermes_root)
    total = {key: 0 for key in COUNT_KEYS + AUX_KEYS}
    window: dict[str, Any] = {
        "since_epoch": float(since),
        "until_epoch": float(until),
        "since": _iso_from_epoch(since),
        "until": _iso_from_epoch(until),
        "mode": window_mode,
    }
    if lookback_hours is not None:
        window["lookback_hours"] = float(lookback_hours)
    if warning:
        window["warning"] = warning
    report: dict[str, Any] = {
        "window": window,
        "hermes_root": str(root),
        "dry_run": bool(dry_run),
        "read_mode": "backup_api" if snapshot_dir else "ro",
        "profiles": {},
        "totals": total,
        "sessions_in_window": 0,
        "reconciled": True,
        "fail_open_errors": 0,
        "promotion_candidates": [],
        "generated_at": _now_iso(),
    }
    wanted = {p.strip().lower() for p in profiles} if profiles else None
    for profile, db_path in list_state_dbs(root):
        if wanted is not None and profile.lower() not in wanted:
            continue
        # D6: the profile's own projects.db overlays the root one, so pass the
        # home that owns this state.db (root for default, profiles/<name> else).
        profile_home = db_path.parent
        conn = None
        try:  # A17b: one bad profile must not abort the run
            conn = _open_source(db_path, Path(snapshot_dir) if snapshot_dir else None)
            sessions = _sessions_in_window(conn, since, until)
            session_reports: list[dict[str, Any]] = []
            profile_totals = {key: 0 for key in COUNT_KEYS + AUX_KEYS}
            for row in sessions:
                try:
                    entry = _archive_session(
                        store, conn, profile, row, dry_run=dry_run, hermes_home=profile_home
                    )
                except Exception as exc:  # P2-6: one bad session must not abort the run
                    # A01: the error entry carries every key the report reads.
                    entry = {
                        "session_id": str(row["id"]),
                        "project": None,
                        "candidates": 0,
                        "watermark_before": 0,
                        "watermark_after": 0,
                        "fail_open_errors": 0,
                        "reconciled": False,
                        "error": f"{type(exc).__name__}: {exc}",
                        **{key: 0 for key in COUNT_KEYS + AUX_KEYS},
                    }
                session_reports.append(entry)
                for key in COUNT_KEYS + AUX_KEYS:
                    profile_totals[key] += entry[key]
                report["fail_open_errors"] += entry["fail_open_errors"]
                if not entry["reconciled"]:
                    report["reconciled"] = False
            report["profiles"][profile] = {
                "db": str(db_path),
                "sessions_in_window": len(sessions),
                "sessions": session_reports,
                "totals": profile_totals,
            }
            report["sessions_in_window"] += len(sessions)
            for key in COUNT_KEYS + AUX_KEYS:
                total[key] += profile_totals[key]
        except Exception as exc:  # source unreadable / corrupt: isolate, keep going
            report["profiles"][profile] = {
                "db": str(db_path),
                "sessions_in_window": 0,
                "sessions": [],
                "totals": {key: 0 for key in COUNT_KEYS + AUX_KEYS},
                "error": f"{type(exc).__name__}: {exc}",
            }
            report["reconciled"] = False
        finally:
            if conn is not None:
                conn.close()
    if not dry_run:
        try:
            # Nightly home of the raw_turn retention window: archive first,
            # then trim (graveyard tombstones keep the next run idempotent).
            report["retention"] = store.trim_raw_turns()
        except Exception as exc:  # retention failure must not fail the archive run
            report["retention"] = {"error": f"{type(exc).__name__}: {exc}"}
    report["promotion_candidates"] = store.topic_stats()[:10]
    return report


# -- report rendering --------------------------------------------------------


def render_markdown(report: dict[str, Any]) -> str:
    window = report["window"]
    lines = [
        "# ledger archive report",
        "",
        f"- generated_at: {report['generated_at']}",
        f"- hermes_root: `{report['hermes_root']}`",
        f"- window ({window.get('mode', 'date')}): `{window['since']}` → `{window['until']}` "
        f"(epoch `{window['since_epoch']:.3f}` → `{window['until_epoch']:.3f}`)"
        + (f" · lookback {window['lookback_hours']:g}h" if "lookback_hours" in window else "")
        + (f" · WARNING: {window['warning']}" if "warning" in window else ""),
        f"- dry_run: {report['dry_run']} · read_mode: {report['read_mode']}",
        f"- sessions in window: {report['sessions_in_window']} · reconciled: {report['reconciled']}"
        f" · fail_open_errors: {report['fail_open_errors']}",
        "",
        "## Per-session reconciliation",
        "",
        "| profile | session | candidates | inserted | live_written | compressed | inactive | empty | error | trunc | watermark | reconciled |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for profile, data in report["profiles"].items():
        for s in data["sessions"]:
            lines.append(
                f"| {profile} | `{s['session_id'][:16]}…` | {s['candidates']} | {s['inserted']} |"
                f" {s[SKIP_LIVE]} | {s[SKIP_COMPRESSED]} | {s[SKIP_INACTIVE]} | {s[SKIP_EMPTY]} |"
                f" {s[SKIP_ERROR]} | {s[TRUNCATED_OVERSIZE]} | {s.get('watermark_before', 0)}→{s.get('watermark_after', 0)} |"
        f" {s['reconciled']}" + (f" ({s['error']})" if s.get("error") else "") + " |"
            )
    lines += ["", "## Totals", ""]
    for key in COUNT_KEYS:
        lines.append(f"- {key}: {report['totals'][key]}")
    lines.append(f"- {TRUNCATED_OVERSIZE}: {report['totals'][TRUNCATED_OVERSIZE]}")
    lines += ["", "## Promotion candidates (topic activity)", ""]
    cands = report["promotion_candidates"]
    if not cands:
        lines.append("_none_")
    else:
        lines.append("| topic | rows | accesses | superseded |")
        lines.append("|---|---:|---:|---:|")
        for c in cands:
            lines.append(f"| {c['topic']} | {c['rows']} | {c['accesses']} | {c['superseded']} |")
    lines += ["", "_Promotion candidates are advisory only: this report never edits MEMORY.md or any prompt layer._", ""]
    return "\n".join(lines)


# -- CLI ---------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive Hermes state.db messages into the ledger store.")
    parser.add_argument("--hermes-root", required=True, help="Hermes root containing state.db and profiles/")
    parser.add_argument("--date", default=None, help="UTC day YYYY-MM-DD (fixed-window mode, for drills)")
    parser.add_argument("--yesterday", action="store_true", help="archive yesterday (UTC), fixed-window mode")
    parser.add_argument(
        "--lookback-hours",
        default=None,
        help="rolling window [now-Nh, now) in hours (default: env "
        f"{ENV_LOOKBACK_HOURS} or {DEFAULT_LOOKBACK_HOURS:g}); ignored with --date/--yesterday",
    )
    parser.add_argument("--dry-run", action="store_true", help="report only; no writes, no watermark move")
    parser.add_argument("--profiles", default=None, help="comma separated profile names")
    parser.add_argument("--db", default=None, help="ledger db path (default: env/default resolution)")
    parser.add_argument("--snapshot-dir", default=None, help="copy the source via backup API into this dir first")
    parser.add_argument("--report", default=None, help="write the markdown report here")
    parser.add_argument("--json", action="store_true", help="print the JSON report to stdout")
    args = parser.parse_args(argv)

    profiles = args.profiles.split(",") if args.profiles else None
    warning: str | None = None
    if args.date or args.yesterday:
        day = None if args.yesterday else args.date
        since, until = day_window(day)
        window_mode, lookback_hours = "date", None
    else:
        raw = args.lookback_hours if args.lookback_hours is not None else os.environ.get(ENV_LOOKBACK_HOURS, "")
        lookback_hours, warning = parse_lookback_hours(raw)
        since, until = lookback_window(lookback_hours)
        window_mode = "lookback"
        if warning:
            print(f"warning: {warning}", file=sys.stderr)
    store = LedgerStore(args.db, in_memory=bool(args.dry_run))  # A14
    try:
        report = archive(
            store,
            args.hermes_root,
            since=since,
            until=until,
            dry_run=args.dry_run,
            profiles=profiles,
            snapshot_dir=args.snapshot_dir,
            window_mode=window_mode,
            lookback_hours=lookback_hours,
            warning=warning,
        )
    finally:
        store.close()
    markdown = render_markdown(report)
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, default=str))
    else:
        print(markdown)
    return 0 if report["reconciled"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
