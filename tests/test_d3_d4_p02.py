"""D4 health metric, D3 active SQL pushdown, P0-2 mirror residual."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from adapter import archiver
from adapter.provider import LedgerProvider
from core.store import LedgerStore


ARCHIVE_DAY = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")


def _archive_ts(hour: int = 12) -> float:
    y, m, d = (int(x) for x in ARCHIVE_DAY.split("-"))
    return datetime(y, m, d, hour, tzinfo=UTC).timestamp()


def _provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                 agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha")
    return p


# -- D4 ----------------------------------------------------------------------


def test_health_counts_duplicate_groups_by_session_tag_and_content(tmp_path):
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        assert store.stats()["health"]["dup_groups_session_tag_content"] == 0
        a = store.add(kind="raw_turn", tags=["session:s1"], text="同一句话 内容")
        b = store.add(kind="raw_turn", tags=["profile:dev", "session:s1", "project:p"], text="同一句话  内容")
        store.add(kind="raw_turn", tags=["session:s2"], text="同一句话 内容")  # other session tag
        health = store.stats()["health"]
        assert health["dup_groups_session_tag_content"] == 1
        assert health["dup_extra_rows_session_tag_content"] == 1
        # superseded rows leave the health metric
        from core import lifecycle

        c = store.add(kind="raw_turn", tags=["session:s1"], text="新版本 内容")
        lifecycle.supersede(store, a.id, c.id)
        lifecycle.supersede(store, b.id, c.id)
        # both duplicates are superseded now: s1 has only c, s2 has one row -> 0 groups
        assert store.stats()["health"]["dup_groups_session_tag_content"] == 0
    finally:
        store.close()


# -- D3 ----------------------------------------------------------------------


def test_archiver_active_pushdown_null_counts_as_active(tmp_path):
    root = tmp_path / "root"
    db = root / "state.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT,"
        " profile_name TEXT, last_activity_at REAL, started_at REAL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,"
        " role TEXT, content TEXT, timestamp REAL,"
        " _compressed_summary INTEGER DEFAULT 0, active INTEGER);"
    )
    ts = _archive_ts()
    conn.execute("INSERT INTO sessions VALUES ('s1','C:/work/p',NULL,'default',?,?)", (ts, ts))
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp, _compressed_summary, active)"
        " VALUES (?,?,?,?,0,?)",
        [
            ("s1", "user", "活跃消息一", ts, 1),
            ("s1", "user", "活跃消息二", ts, None),   # NULL counts as active
            ("s1", "user", "失活消息一", ts, 0),
            ("s1", "user", "失活消息二", ts, 0),
        ],
    )
    conn.commit()
    conn.close()

    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = archiver.day_window(ARCHIVE_DAY)
        report = archiver.archive(store, root, since=since, until=until)
        s = report["profiles"]["default"]["sessions"][0]
        assert s["candidates"] == 4
        assert s["inserted"] == 2 and s["skipped_inactive"] == 2
        assert s["reconciled"] is True and s["watermark_after"] == 4
        texts = [r["text"] for r in store.conn.execute("SELECT text FROM memories")]
        assert sorted(texts) == ["活跃消息一", "活跃消息二"]
        # re-run: nothing new (watermark covers the inactive rows too)
        again = archiver.archive(store, root, since=since, until=until)
        assert again["totals"]["inserted"] == 0
        assert again["profiles"]["default"]["sessions"][0]["candidates"] == 0
    finally:
        store.close()


# -- P0-2 residual -----------------------------------------------------------


def test_replace_with_unknown_previous_content_warns_and_degrades(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["profile:dev", "scope:builtin"], text="原有记忆条目")
    p.on_memory_write("replace", "memory", "改写后的条目", {"previous_content": "不存在的旧内容"})
    rows = st.conn.execute("SELECT text FROM memories WHERE source = 'memory_mirror'").fetchall()
    assert [r["text"] for r in rows] == ["改写后的条目"]  # degraded to a plain add
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert "previous_content not found" in stats["last_memory_write_warning"]
    p.shutdown()


def test_remove_with_empty_content_still_deletes_by_previous_content(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    p.on_memory_write("add", "memory", "待删除的记忆条目", {})
    p.on_memory_write("remove", "memory", "", {"previous_content": "待删除的记忆条目"})
    assert st.get(st.find_live_by_content("待删除的记忆条目").id if st.find_live_by_content("待删除的记忆条目") else "") is None
    assert json.loads(p.handle_tool_call("memory_stats", {}))["graveyard"] == 1

    # remove for an unknown entry: warning, nothing deleted, no crash
    p.on_memory_write("remove", "memory", "", {"previous_content": "从来没有过的条目"})
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert stats["graveyard"] == 1
    assert "remove: previous_content not found" in stats["last_memory_write_warning"]
    p.shutdown()
