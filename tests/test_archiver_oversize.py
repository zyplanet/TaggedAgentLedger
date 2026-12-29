"""batch5 contract 2: archiver head-truncates oversize messages (plan A).

Acceptance points follow issues/batch5_archiver_oversize.md §3.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from adapter import archiver
from core.store import MAX_CONTENT_CHARS, LedgerStore

_TS_DT = (datetime.now(UTC) - timedelta(days=1)).replace(
    hour=12, minute=0, second=0, microsecond=0
)
TS = _TS_DT.timestamp()  # yesterday noon: inside the 7-day retention window
TS_DAY = _TS_DT.strftime("%Y-%m-%d")


def _state_db(path: Path, contents: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT, profile_name TEXT,"
        " started_at REAL, last_activity_at REAL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
        " content TEXT, timestamp REAL, _compressed_summary TEXT, active INTEGER);"
    )
    conn.execute("INSERT INTO sessions VALUES ('s1', 'C:/work/p', NULL, 'default', ?, ?)", (TS, TS))
    for _sid, content in contents:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) VALUES ('s1','user',?,?,1)",
            (content, TS),
        )
    conn.commit()
    conn.close()


def _rows(store: LedgerStore) -> list[dict]:
    return [
        dict(r)
        for r in store.conn.execute(
            "SELECT id, text, tags FROM memories WHERE kind = 'raw_turn' ORDER BY rowid"
        ).fetchall()
    ]


def _archive(store: LedgerStore, root: Path, *, dry_run: bool = False) -> dict:
    since, until = archiver.day_window(TS_DAY)
    return archiver.archive(store, root, since=since, until=until, dry_run=dry_run)


def _session(rep: dict) -> dict:
    return rep["profiles"]["default"]["sessions"][0]


# -- pure function boundaries -------------------------------------------------


@pytest.mark.parametrize("length", [MAX_CONTENT_CHARS + 1, 106_826, 10_000_000])
def test_truncate_oversize_boundaries(length):
    text = "a" * length
    out, truncated = archiver.truncate_oversize(text)
    keep = MAX_CONTENT_CHARS - archiver.OVERSIZE_HEAD_RESERVE
    dropped = length - keep
    assert truncated is True
    assert out[:keep] == text[:keep]
    assert out[keep:] == f"\n…[archiver truncated {dropped} chars]"
    assert out.endswith(f"\n…[archiver truncated {dropped} chars]")
    assert len(out) <= MAX_CONTENT_CHARS
    assert out[keep:] not in text  # marker is generated, not copied from the body
    # idempotent for already-truncated text
    assert archiver.truncate_oversize(out) == (out, False)


def test_truncate_oversize_limit_boundary_and_noop():
    text = "b" * MAX_CONTENT_CHARS
    assert archiver.truncate_oversize(text) == (text, False)
    assert archiver.truncate_oversize("short") == ("short", False)
    assert archiver.truncate_oversize("") == ("", False)


def test_truncate_oversize_dropped_arithmetic_exact():
    keep = MAX_CONTENT_CHARS - archiver.OVERSIZE_HEAD_RESERVE
    text = "a" * 106_826
    out, _ = archiver.truncate_oversize(text)
    assert len(out[:keep]) == 99_936
    assert out.endswith("\n…[archiver truncated 6890 chars]")
    assert MAX_CONTENT_CHARS == 100_000


def test_count_keys_excludes_aux():
    assert archiver.TRUNCATED_OVERSIZE not in archiver.COUNT_KEYS
    assert archiver.AUX_KEYS == (archiver.TRUNCATED_OVERSIZE,)
    assert archiver.COUNT_KEYS == (
        "inserted", "skipped_compressed", "skipped_inactive",
        "skipped_empty", "skipped_live_written", "skipped_error",
    )


# -- GREEN: oversize no longer blocks the session ----------------------------


def test_oversize_session_archives_truncated_and_reconciles(tmp_path):
    big = "HEADTOKEN " + ("填充" * 52_000) + "TAILSENTINEL"  # > 100k chars, head word searchable
    assert len(big) > MAX_CONTENT_CHARS
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "正常一"), ("s1", big), ("s1", "正常三")])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        rep = _archive(store, root)
        s = _session(rep)
        assert s["truncated_oversize"] == 1
        assert s["inserted"] == 3
        assert s["skipped_error"] == 0
        assert s["reconciled"] is True
        assert rep["reconciled"] is True
        assert rep["totals"]["truncated_oversize"] == 1
        assert rep["profiles"]["default"]["totals"]["truncated_oversize"] == 1
        assert store.watermark("default", "s1") == 3

        rows = _rows(store)
        assert len(rows) == 3
        truncated = next(r["text"] for r in rows if r["text"].startswith("HEADTOKEN"))
        keep = 99_936
        assert len(truncated) <= MAX_CONTENT_CHARS
        assert truncated.startswith(big[:keep])
        assert truncated.endswith(f"\n…[archiver truncated {len(big) - keep} chars]")
        assert "TAILSENTINEL" not in truncated  # body past the cutoff dropped
        # head content still searchable
        hits = store.search("HEADTOKEN", limit=5)
        assert [h.memory_id for h in hits.evidence] == [rows[1]["id"]]

        md = archiver.render_markdown(rep)
        assert "| trunc |" in md.replace(" |trunc|", " | trunc |") or "trunc" in md
        assert "| trunc |" in md
        assert "- truncated_oversize: 1" in md

        # rerun is a zero-increment no-op
        rep2 = _archive(store, root)
        s2 = _session(rep2)
        assert s2["inserted"] == 0 and s2["truncated_oversize"] == 0
        assert s2["reconciled"] is True
        assert len(_rows(store)) == 3
        assert store.watermark("default", "s1") == 3
    finally:
        store.close()


def test_oversize_cli_exit_zero_and_marker(tmp_path, capsys):
    big = "PRODBODY " + ("x" * 106_817)  # 106,826 chars
    assert len(big) == 106_826
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "正常一"), ("s1", big), ("s1", "正常三")])
    db = tmp_path / "ledger.db"
    rc = archiver.main(["--hermes-root", str(root), "--date", TS_DAY, "--db", str(db), "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    import json

    rep = json.loads(out)
    assert rep["reconciled"] is True
    assert rep["totals"]["truncated_oversize"] == 1
    assert rep["profiles"]["default"]["sessions"][0]["inserted"] == 3


def test_dry_run_reports_truncation_without_writes(tmp_path):
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "正常一"), ("s1", "长" * 150_000), ("s1", "正常三")])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        rep = _archive(store, root, dry_run=True)
        s = _session(rep)
        assert s["truncated_oversize"] == 1
        assert s["inserted"] == 3
        assert s["reconciled"] is True
        assert rep["totals"]["truncated_oversize"] == 1
        assert _rows(store) == []
        assert store.watermark("default", "s1") == 0
    finally:
        store.close()


def test_stuck_legacy_session_is_backfilled(tmp_path):
    """A session blocked by the old archiver (row 1 archived, watermark==1)
    gets the oversize row 2 in truncated form and row 3 on the next run."""
    big = "LEGACYW " + ("y" * 140_000)
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "正常一"), ("s1", big), ("s1", "正常三")])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        # simulate the old run: only message 1 archived, watermark stuck at 1
        store.add(kind="raw_turn", tags=["project:p"], text="正常一", source="archive", session_id="s1")
        store.set_watermark("default", "s1", 1)
        assert store.watermark("default", "s1") == 1
        assert len(_rows(store)) == 1

        rep = _archive(store, root)
        s = _session(rep)
        assert s["truncated_oversize"] == 1
        assert s["inserted"] == 2
        assert s["reconciled"] is True
        assert store.watermark("default", "s1") == 3
        rows = _rows(store)
        assert len(rows) == 3
        assert rows[1]["text"].startswith(big[:99_936])
        assert rows[1]["text"].endswith(f"[archiver truncated {len(big) - 99_936} chars]")
        assert rows[2]["text"] == "正常三"

        rep2 = _archive(store, root)
        s2 = _session(rep2)
        assert s2["inserted"] == 0 and s2["truncated_oversize"] == 0
        assert len(_rows(store)) == 3
    finally:
        store.close()


# -- A02 regression: real (non-oversize) failures still block -----------------


def test_non_oversize_failure_still_blocks_and_reconciles_false(tmp_path, monkeypatch):
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "正常一"), ("s1", "正常二"), ("s1", "正常三")])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    orig_add = store.add

    def fail_second(*a, **k):
        if k.get("text") == "正常二":
            raise RuntimeError("disk full")
        return orig_add(*a, **k)

    monkeypatch.setattr(store, "add", fail_second)
    try:
        rep = _archive(store, root)
        s = _session(rep)
        assert s["skipped_error"] == 1
        assert s["fail_open_errors"] == 1
        assert s["inserted"] == 1
        assert s["truncated_oversize"] == 0
        assert s["watermark_before"] == 0 and s["watermark_after"] == 1
        assert s["reconciled"] is False
        assert rep["reconciled"] is False
        assert len(_rows(store)) == 1
        assert store.watermark("default", "s1") == 1
        md = archiver.render_markdown(rep)
        assert "- truncated_oversize: 0" in md
    finally:
        store.close()


def test_error_entry_carries_truncated_oversize_zero(tmp_path, monkeypatch):
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "消息")])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")

    def boom(*a, **k):
        raise RuntimeError("injected")

    monkeypatch.setattr(archiver, "_archive_session", boom)
    try:
        rep = _archive(store, root)
        entry = rep["profiles"]["default"]["sessions"][0]
        assert entry["truncated_oversize"] == 0
        assert rep["totals"]["truncated_oversize"] == 0
        archiver.render_markdown(rep)  # must not KeyError
    finally:
        store.close()


def test_oversize_does_not_touch_store_add_rejection(tmp_path):
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        with pytest.raises(ValueError, match="MAX_CONTENT_CHARS"):
            store.add(kind="fact", tags=["project:p"], text="z" * (MAX_CONTENT_CHARS + 1))
    finally:
        store.close()
