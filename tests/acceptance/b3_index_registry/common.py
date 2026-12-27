"""Shared helpers for the batch3 IndexRegistry acceptance gate (verifier-owned).

Contract under test (designer ruling, batch3):
  * core/index_registry.py exposes a process-wide ``registry`` with
    ``attach(path, branch) -> entry/handle`` and ``stats()`` exposing
    ``build_count / warm_threads / epoch`` per key ``(realpath(db_path), branch)``.
  * Scoring no longer holds ``_search_lock``; an immutable ``IndexState`` is read
    by reference.  ``phase_json`` keys stay
    ``prepare_ms / lock_wait_ms / tiers_ms / other_ms / sync / dirty``.
"""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get("B3_ROOT", "D:/hermes-workspace/hermes-memory"))
sys.path.insert(0, str(ROOT))

LIVE_DB = Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes-memory\ledger.db"))
LIVE_OBS = Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes-memory\ledger_obs.db"))
AS_OF = "2026-12-27T05:37:40+00:00"  # deployment #10 baseline moment (6976 rows)
# Frozen copy of the 6976-row as-of snapshot (taken 2026-12-27 15:09, before the
# raw_turn retention cron trimmed the live db).  The live ledger.db is now <=5000
# rows, so the baseline dataset is pinned here (or B3_SOURCE_DB=<path>).
FROZEN_ASOF_DB = Path("D:/hermes-workspace/_references/asof-6976-ledger.db")
FROZEN_ROWS = 6976
BASELINE_EVENTS = (178, 179, 180, 181)  # 13:36:39 / 13:37:16 / 13:37:28 / 13:37:40
SCRATCH = Path(os.environ.get("B3_SCRATCH", str(Path(tempfile.gettempdir()) / "b3_index_registry")))
REPORT_DIR = SCRATCH / "_reports"

BASELINE_CASES = [
    {"tag": "13:36:39", "event_id": 178, "session_id":
        "local-401d92d0ee9e335d969197d917ca95f3c191263a77165aa41a9311b73ec181b0",
     "profile": "default", "project": "general", "query": "我重启了"},
    {"tag": "13:37:16", "event_id": 179, "session_id":
        "local-de36eedf0ca2137c39675014dc8c820c576959c1d17c791f48be8e3c3d9cedeb",
     "profile": "default", "project": "general", "query": None},
    {"tag": "13:37:28", "event_id": 180, "session_id":
        "local-fdc784dea3fc938027bfc2517b5d73b00557d84ba14e106c145faf5f61a37d52",
     "profile": "default", "project": "general", "query": None},
    {"tag": "13:37:40", "event_id": 181, "session_id":
        "local-13b86f44662eec19edb4d19a33635183190b1fedc021cb611757249dc8028792",
     "profile": "default", "project": "general", "query": None},
]


class Checks:
    def __init__(self, title: str):
        self.title = title
        self.fails: list[str] = []
        self.rows: list[dict] = []

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        print(f"{'PASS' if cond else 'FAIL'} {name} {detail}")
        if not cond:
            self.fails.append(name)
        return bool(cond)

    def summary(self) -> int:
        print("SUMMARY:", "ALL PASS" if not self.fails else f"FAILED {sorted(set(self.fails))}")
        out = {"title": self.title, "pass": not self.fails, "fails": sorted(set(self.fails)),
               "rows": self.rows, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        (REPORT_DIR / f"{self.title}.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return 1 if self.fails else 0


def queries() -> dict[int, str]:
    """query_used_trim of the four baseline events (obs truncates to 200 chars)."""
    from core.query_clean import clean_prefetch_query

    c = sqlite3.connect(f"file:{LIVE_OBS}?mode=ro", uri=True)
    try:
        for case in BASELINE_CASES:
            if case["query"] is None:
                r = c.execute("SELECT query_used_trim FROM recall_event WHERE id = ?",
                              (case["event_id"],)).fetchone()
                case["query"] = clean_prefetch_query(r[0]).text
    finally:
        c.close()
    return {case["event_id"]: case["query"] for case in BASELINE_CASES}


def source_db() -> tuple[Path, bool]:
    """(source db path, is_frozen_asof). B3_SOURCE_DB wins; else the frozen
    6976-row snapshot if present; else the live db (memory rows are trimmed to
    <=5000 by the raw_turn retention cron, so live no longer reproduces 6976)."""
    override = os.environ.get("B3_SOURCE_DB")
    if override:
        return Path(override), False
    if FROZEN_ASOF_DB.exists():
        return FROZEN_ASOF_DB, True
    print(
        "WARNING: frozen 6976-row as-of snapshot not found "
        f"({FROZEN_ASOF_DB}); falling back to live ledger.db trimmed to {AS_OF}. "
        "The live db is trimmed by raw_turn retention, so the row count will NOT be "
        f"{FROZEN_ROWS} and baseline numbers are not reproducible. "
        "Set B3_SOURCE_DB=<path to the frozen 6976-row copy> to reproduce the baseline.",
        file=sys.stderr,
    )
    return LIVE_DB, False


def row_count(db: Path) -> int:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return int(c.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
    finally:
        c.close()


def asof_copy(dest: Path, as_of: str = AS_OF) -> Path:
    """Consistent copy of the baseline dataset (6976 rows, deployment #10 moment).

    Source resolution: ``B3_SOURCE_DB`` env -> frozen snapshot
    (``_references/asof-6976-ledger.db``) -> live ledger.db trimmed to
    ``created_at <= 2026-12-27T05:37:40+00:00`` via the sqlite backup API.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suf in ("", "-wal", "-shm"):
        p = Path(str(dest) + suf)
        if p.exists():
            p.unlink()
    src_path, frozen = source_db()
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
        if not frozen and as_of and src_path == LIVE_DB:
            with dst:
                dst.execute("DELETE FROM memories WHERE created_at > ?", (as_of,))
    finally:
        dst.close()
        src.close()
    return dest


def get_registry():
    """Return (registry, None) or (None, reason) when batch3 is not in place."""
    try:
        from core.index_registry import registry  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return None, f"core.index_registry missing: {type(exc).__name__}: {exc}"
    return registry, None


def registry_entries(registry) -> dict:
    """Best-effort view of the registry entries: {key: entry_obj}."""
    for attr in ("entries", "_entries", "snapshot"):
        v = getattr(registry, attr, None)
        if callable(v):
            try:
                v = v()
            except Exception:  # noqa: BLE001
                continue
        if isinstance(v, dict):
            return v
    stats = registry_stats(registry)
    return stats if isinstance(stats, dict) else {}


def registry_stats(registry) -> dict:
    """Normalised {key: {build_count, warm_threads, epoch}} from registry.stats()."""
    raw = registry.stats() if callable(getattr(registry, "stats", None)) else {}
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("entries"), (dict, list)):
        raw = raw["entries"]
    out: dict = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict):
                out[k] = v
    elif isinstance(raw, list):
        for v in raw:
            if isinstance(v, dict) and ("key" in v or "db_path" in v):
                key = v.get("key") or (v.get("db_path"), v.get("branch"))
                out[str(key)] = v
    return out


def stats_for(registry, db: Path, branch: str = "bigram") -> dict:
    """Find the stats row for (db, branch) tolerating key shape differences."""
    st = registry_stats(registry)
    want = str(Path(db).resolve()).replace("\\", "/").lower()
    for k, v in st.items():
        ks = str(k).replace("\\", "/").lower()
        if want in ks and (branch in ks):
            return v
    # single-entry registries: return the only row when it mentions the db
    if len(st) == 1:
        k, v = next(iter(st.items()))
        if want in str(k).replace("\\", "/").lower():
            return v
    return {}


def entry_of(registry, db: Path, branch: str = "bigram"):
    """Locate the Entry object for (db, branch) (for build_lock access)."""
    ents = registry_entries(registry)
    want = str(Path(db).resolve()).replace("\\", "/").lower()
    for k, v in ents.items():
        ks = str(k).replace("\\", "/").lower()
        if want in ks and branch in ks and not isinstance(v, dict):
            return v
    if len(ents) == 1 and not isinstance(next(iter(ents.values())), dict):
        return next(iter(ents.values()))
    return None


def pct(vals, p: float) -> float:
    xs = sorted(vals)
    return xs[min(len(xs) - 1, int(round((len(xs) - 1) * p)))]
