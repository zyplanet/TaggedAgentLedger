#!/usr/bin/env python3
"""Clean historical ``role:user`` tags from non-``raw_turn`` memories (#5).

``role`` (``role:user`` / ``role:assistant``) means "who said this line" and is
only meaningful on ``kind='raw_turn'`` rows. A legacy migration copied an old
``role`` column into tags using the column default ``user``, which pinned
"caller did not say" as a silent ``role:user`` on facts / notes. This script
removes that residue with one semantic predicate; it never touches ``raw_turn``
rows and never touches the ``graveyard`` (deleted history does not take part in
supersede inheritance or recall).

Usage::

    python tools/clean_role_tags.py [--db PATH] [--apply] [--json]

Default is a **dry run** (read-only connection, writes nothing). ``--apply``
runs one immediate transaction; each row is updated with the optimistic guard
``UPDATE memories SET tags=? WHERE id=? AND tags=?``. Exit codes: 0 = ok,
1 = ``--apply`` and rows still match afterwards, 2 = argument / database error.

``matched_before`` / ``matched_after`` count **actionable** rows: rows selected
by the predicate whose tags stay non-empty after removing ``role:user``.
Predicate rows whose tags would become empty (CHECK violation) are never
written; they are counted in ``skipped_empty_tags`` only and excluded from
``matched_*`` / ``by_source`` / ``samples`` — that is what keeps the rerun
idempotent (``matched_before == 0``) and the exit code green once every
fixable row has been cleaned.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.paths import resolve_db_path  # noqa: E402

# The one predicate (by semantics, never by path scope):
#   kind != 'raw_turn' AND tags contains the exact token role:user
# No scope:builtin / source filter (it would miss source='tool' agent notes),
# no superseded_by IS NULL filter (dead rows are cleaned too: supersede merges
# tags as a union, so a surviving dead row would keep re-seeding role:user).
PREDICATE = "kind != 'raw_turn' AND (' ' || tags || ' ') LIKE '% role:user %'"
ROLE_TAG = "role:user"
MAX_SAMPLES = 20

_SELECT = (
    "SELECT id, kind, source, tags, superseded_by FROM memories"
    f" WHERE {PREDICATE} ORDER BY rowid"
)


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _strip_role(tags: str) -> str:
    """Drop tokens exactly equal to ``role:user``; keep the rest in order."""
    return " ".join(t for t in tags.split() if t != ROLE_TAG)


def _sample(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "source": row["source"],
        "dead": bool(row["superseded_by"]),
    }


def _actionable(rows: Iterable[sqlite3.Row]) -> tuple[list[sqlite3.Row], int]:
    """Split predicate rows into (actionable, skipped_empty_tags)."""
    ok: list[sqlite3.Row] = []
    skipped = 0
    for r in rows:
        if _strip_role(str(r["tags"] or "")):
            ok.append(r)
        else:
            skipped += 1
    return ok, skipped


def _run(db_path: Path, *, apply: bool) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {
        "db": str(db_path),
        "apply": bool(apply),
        "matched_before": 0,
        "matched_after": None,
        "updated": 0,
        "dead_rows_updated": 0,
        "by_source": {},
        "skipped_empty_tags": 0,
        "conflicts": 0,
        "samples": [],
    }
    if not db_path.is_file():
        raise FileNotFoundError(f"database not found: {db_path}")

    if not apply:
        conn = _connect_readonly(db_path)
        try:
            rows = conn.execute(_SELECT).fetchall()
        finally:
            conn.close()
        todo, skipped = _actionable(rows)
        result["matched_before"] = len(todo)
        result["skipped_empty_tags"] = skipped
        result["samples"] = [_sample(r) for r in todo[:MAX_SAMPLES]]
        for r in todo:
            src = str(r["source"] or "")
            result["by_source"][src] = result["by_source"].get(src, 0) + 1
        return result, 0

    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(_SELECT).fetchall()
            todo, skipped = _actionable(rows)
            result["matched_before"] = len(todo)
            result["skipped_empty_tags"] = skipped
            for r in todo:
                src = str(r["source"] or "")
                result["by_source"][src] = result["by_source"].get(src, 0) + 1
                new_tags = _strip_role(str(r["tags"] or ""))
                cur = conn.execute(
                    "UPDATE memories SET tags=? WHERE id=? AND tags=?",
                    (new_tags, r["id"], r["tags"]),
                )
                if cur.rowcount != 1:
                    result["conflicts"] += 1
                    continue
                result["updated"] += 1
                if r["superseded_by"]:
                    result["dead_rows_updated"] += 1
                if len(result["samples"]) < MAX_SAMPLES:
                    result["samples"].append(_sample(r))
            left, left_skipped = _actionable(
                conn.execute(_SELECT).fetchall()
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        result["matched_after"] = len(left)
        result["skipped_empty_tags"] = max(int(result["skipped_empty_tags"]), left_skipped)
    finally:
        conn.close()
    return result, (1 if result["matched_after"] != 0 else 0)


def _print_human(res: dict[str, Any]) -> None:
    mode = "APPLY" if res["apply"] else "DRY-RUN"
    print(f"[clean_role_tags {mode}] db={res['db']}")
    print(f"  matched_before     : {res['matched_before']}")
    print(f"  matched_after      : {res['matched_after']}")
    print(f"  updated            : {res['updated']}")
    print(f"  dead_rows_updated  : {res['dead_rows_updated']}")
    print(f"  skipped_empty_tags : {res['skipped_empty_tags']}")
    print(f"  conflicts          : {res['conflicts']}")
    if res["by_source"]:
        print(f"  by_source          : {res['by_source']}")
    for s in res["samples"]:
        print(f"  - {s['id']} kind={s['kind']} source={s['source']} dead={s['dead']}")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Remove role:user tags from non-raw_turn memories (#5)."
    )
    parser.add_argument("--db", default=None, help="ledger.db path (default: resolve_db_path())")
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:  # argparse already printed usage; normalise to 2
        return int(exc.code) if isinstance(exc.code, int) else 2

    db_path = Path(args.db) if args.db else Path(resolve_db_path())
    try:
        res, code = _run(db_path, apply=bool(args.apply))
    except (OSError, sqlite3.Error) as exc:
        print(f"clean_role_tags: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        _print_human(res)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
