"""raw_turn retention window: 7d / 200 per session / 2MB / global 5000.

Layered trim archives to graveyard BEFORE deletion (restorable), never
de-duplicates, and the next archiver run must not re-insert trimmed rows.
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from adapter import archiver
from core import lifecycle
from core.store import (
    RAW_TURN_GLOBAL_CAP,
    RAW_TURN_RETENTION_DAYS,
    RAW_TURN_SESSION_MAX_BYTES,
    RAW_TURN_SESSION_MAX_ROWS,
    RAW_TURN_TRIM_REASON,
    LedgerStore,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def test_retention_constants():
    assert RAW_TURN_RETENTION_DAYS == 7
    assert RAW_TURN_SESSION_MAX_ROWS == 200
    assert RAW_TURN_SESSION_MAX_BYTES == 2_000_000
    assert RAW_TURN_GLOBAL_CAP == 5000
    assert RAW_TURN_TRIM_REASON == "raw-turn-retention"


def test_expired_rows_archived_restorable_and_not_deduped(tmp_path):
    st = LedgerStore(tmp_path / "r.db", force_branch="bigram")
    try:
        old = st.add(
            kind="raw_turn", tags=["session:s1"], text="很旧 一条", session_id="s1",
            created_at=_iso(NOW - timedelta(days=8)),
        )
        fresh = st.add(
            kind="raw_turn", tags=["session:s1"], text="新 一条", session_id="s1",
            created_at=_iso(NOW - timedelta(days=1)),
        )
        dup1 = st.add(
            kind="raw_turn", tags=["session:s1"], text="重复 内容", session_id="s1",
            created_at=_iso(NOW - timedelta(days=2)),
        )
        dup2 = st.add(
            kind="raw_turn", tags=["session:s1"], text="重复 内容", session_id="s1",
            created_at=_iso(NOW - timedelta(days=2)),
        )
        rep = st.trim_raw_turns(now=NOW)
        assert rep["removed"] == 1 and rep["stages"]["expired"] == 1
        assert rep["live_before"] == 4 and rep["live_after"] == 3
        assert st.get(old.id) is None
        assert st.get(fresh.id) is not None
        # no de-duplication: both identical rows stay
        assert st.get(dup1.id) is not None and st.get(dup2.id) is not None
        # archived first, then trimmed -> restorable
        row = st.conn.execute("SELECT reason FROM graveyard WHERE id = ?", (old.id,)).fetchone()
        assert row is not None and row["reason"] == RAW_TURN_TRIM_REASON
        assert lifecycle.restore(st, memory_id=old.id) == 1
        assert st.get(old.id) is not None
        assert st.get(old.id).text == "很旧 一条"
    finally:
        st.close()


def test_per_session_row_cap_keeps_newest_200(tmp_path):
    st = LedgerStore(tmp_path / "rows.db", force_branch="bigram")
    try:
        ids = []
        with st.batch():
            for i in range(205):
                m = st.add(
                    kind="raw_turn", tags=["session:s1"], text=f"第 {i} 条",
                    session_id="s1",
                    created_at=_iso(NOW - timedelta(minutes=205 - i)),
                )
                ids.append(m.id)
        rep = st.trim_raw_turns(now=NOW)
        assert rep["stages"]["per_session_rows"] == 5
        assert rep["live_after"] == 200
        assert st.get(ids[0]) is None and st.get(ids[4]) is None
        assert st.get(ids[5]) is not None and st.get(ids[-1]) is not None
        assert lifecycle.graveyard_size(st) == 5
    finally:
        st.close()


def test_per_session_byte_cap(tmp_path):
    st = LedgerStore(tmp_path / "bytes.db", force_branch="bigram")
    try:
        # each row is 30 UTF-8 bytes; budget 100 bytes keeps the 3 newest
        ids = []
        with st.batch():
            for i in range(10):
                m = st.add(
                    kind="raw_turn", tags=["session:s1"], text="条" * 10,
                    session_id="s1",
                    created_at=_iso(NOW - timedelta(minutes=10 - i)),
                )
                ids.append(m.id)
        rep = st.trim_raw_turns(now=NOW, session_bytes=100)
        assert rep["stages"]["per_session_bytes"] == 7
        assert rep["live_after"] == 3
        assert [st.get(i) is not None for i in ids] == [False] * 7 + [True] * 3
    finally:
        st.close()


def test_global_cap_default_5000_trims_oldest_raw_turns(tmp_path):
    st = LedgerStore(tmp_path / "global.db", force_branch="bigram")
    try:
        with st.batch():
            for s in range(26):
                for j in range(196):
                    st.add(
                        kind="raw_turn", tags=[f"session:s{s}"], text=f"小 {s}-{j}",
                        session_id=f"s{s}",
                    )
        assert st.count() == 26 * 196 == 5096
        rep = st.trim_raw_turns(now=NOW)
        assert rep["stages"]["global_cap"] == 96
        assert st.count() == 5000 == rep["live_after"]
        assert lifecycle.graveyard_size(st) == 96
        again = st.trim_raw_turns(now=NOW)
        assert again["removed"] == 0
    finally:
        st.close()


def test_global_cap_counts_all_kinds_but_trims_only_raw_turns(tmp_path):
    st = LedgerStore(tmp_path / "mix.db", force_branch="bigram")
    try:
        with st.batch():
            for i in range(6):
                st.add(kind="fact", tags=["t"], text=f"事实 {i}")
            for i in range(8):
                st.add(
                    kind="raw_turn", tags=["session:s1"], text=f"轮次 {i}",
                    session_id="s1",
                    created_at=_iso(NOW - timedelta(minutes=8 - i)),
                )
        rep = st.trim_raw_turns(now=NOW, global_cap=10)
        # 14 live > 10 -> trim 4 oldest raw_turns, facts untouched
        assert rep["stages"]["global_cap"] == 4
        assert st.count() == 10
        assert sum(1 for m in st.live_rows() if m.kind == "fact") == 6
        assert sum(1 for m in st.live_rows() if m.kind == "raw_turn") == 4
    finally:
        st.close()


def _make_state_db(path, session_id, messages, ts):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT, profile_name TEXT,
            last_activity_at REAL, started_at REAL, archived INTEGER DEFAULT 0,
            parent_session_id TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,
            content TEXT, timestamp REAL, _compressed_summary INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1, api_content TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES (?, 'C:/work/proj-a', NULL, 'dev', ?, ?)",
        (session_id, ts, ts),
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp, _compressed_summary, active)"
        " VALUES (?, ?, ?, ?, 0, 1)",
        [(session_id, role, content, ts) for role, content in messages],
    )
    conn.commit()
    conn.close()


def test_archiver_does_not_reinsert_trimmed_rows(tmp_path):
    st = LedgerStore(tmp_path / "arc.db", force_branch="bigram")
    try:
        ts = NOW.timestamp()
        st.add(
            kind="raw_turn", tags=["session:s1", "profile:dev"], text="用户问题\n助手回答",
            session_id="s1", source="turn",
            created_at=_iso(NOW - timedelta(days=10)),
        )
        st.add(
            kind="raw_turn", tags=["session:s1", "profile:dev"], text="单独消息",
            session_id="s1", source="turn",
            created_at=_iso(NOW - timedelta(days=10)),
        )
        rep = st.trim_raw_turns(now=NOW)
        assert rep["removed"] == 2 and lifecycle.graveyard_size(st) == 2
        root = tmp_path / "hermes-root"
        _make_state_db(
            root / "profiles" / "dev" / "state.db", "s1",
            [("user", "用户问题"), ("assistant", "助手回答"), ("user", "单独消息")], ts,
        )
        report = archiver.archive(
            st, root, since=ts - 3600, until=ts + 3600, dry_run=False,
        )
        totals = report["totals"]
        assert totals["inserted"] == 0, "trimmed rows must not be re-inserted"
        assert totals["skipped_live_written"] == 3
        assert report["reconciled"] is True
        assert st.count() == 0
    finally:
        st.close()


# -- tombstone table (hash-only, durable) -------------------------------------


def test_tombstone_shape_hash_only_and_survives_graveyard_eviction(tmp_path):
    st = LedgerStore(tmp_path / "ts.db", force_branch="bigram")
    try:
        cols = [r["name"] for r in st.conn.execute("PRAGMA table_info(tombstone)").fetchall()]
        assert cols == [
            "session_key", "content_hash", "match_kind", "source", "reason", "created_at"
        ]
        idx = {
            r["name"]
            for r in st.conn.execute("PRAGMA index_list(tombstone)").fetchall()
        }
        assert "idx_tombstone_hash" in idx
        # turn row: whole hash (kind 0) + each line segment hash (kind 1)
        st.add(
            kind="raw_turn", tags=["session:s1"], text="用户问题\n助手回答",
            session_id="s1", source="turn",
            created_at=_iso(NOW - timedelta(days=10)),
        )
        st.trim_raw_turns(now=NOW)
        rows = st.conn.execute(
            "SELECT session_key, content_hash, match_kind, source, reason FROM tombstone"
            " ORDER BY match_kind, content_hash"
        ).fetchall()
        assert rows, "trim must write tombstones"
        assert all(r["session_key"] == "s1" for r in rows)
        assert all(len(r["content_hash"]) == 64 for r in rows)
        assert {r["match_kind"] for r in rows} == {0, 1}
        assert all(r["reason"] == RAW_TURN_TRIM_REASON and r["source"] == "turn" for r in rows)
        assert st.graveyard_covers("s1", "用户问题")
        assert st.graveyard_covers("s1", "助手回答")
        assert st.graveyard_covers("s1", "用户问题\n助手回答")
        assert not st.graveyard_covers("s1", "别的 消息")
        assert not st.graveyard_covers("s2", "用户问题")
        # cap eviction / clearing graveyard does NOT break the "do not re-insert"
        # invariant: covers only reads the tombstone table
        with st.tx():
            st.conn.execute("DELETE FROM graveyard")
        assert lifecycle.graveyard_size(st) == 0
        assert st.graveyard_covers("s1", "用户问题")
    finally:
        st.close()


def test_explicit_delete_tombstones_but_prune_and_supersede_do_not(tmp_path):
    st = LedgerStore(tmp_path / "t2.db", force_branch="bigram")
    try:
        low = st.add(
            kind="fact", tags=["session:s1"], text="低 权重 待 剪", weight=0.05,
            session_id="s1",
        )
        out = lifecycle.prune(st, floor=0.2)
        assert out["removed"] == 1 and st.get(low.id) is None
        assert lifecycle.graveyard_size(st) == 1
        assert st.conn.execute("SELECT COUNT(*) FROM tombstone").fetchone()[0] == 0
        assert not st.graveyard_covers("s1", "低 权重 待 剪")

        gone = st.add(kind="fact", tags=["session:s1"], text="用户 显式 删除", session_id="s1")
        assert lifecycle.delete(st, gone.id, reason="manual")
        assert st.graveyard_covers("s1", "用户 显式 删除")
        n_after_delete = st.conn.execute("SELECT COUNT(*) FROM tombstone").fetchone()[0]
        assert n_after_delete >= 1

        old = st.add(kind="fact", tags=["session:s1"], text="旧 事实", session_id="s1")
        new = st.add(kind="fact", tags=["session:s1"], text="新 事实", session_id="s1")
        assert lifecycle.supersede(st, old.id, new.id)
        assert st.conn.execute("SELECT COUNT(*) FROM tombstone").fetchone()[0] == n_after_delete
        assert not st.graveyard_covers("s1", "旧 事实")
    finally:
        st.close()


def test_restore_deletes_tombstones_and_live_turn_covers_takes_over(tmp_path):
    st = LedgerStore(tmp_path / "t3.db", force_branch="bigram")
    try:
        row = st.add(
            kind="raw_turn", tags=["session:s1"], text="问 一句\n答 一句",
            session_id="s1", source="turn",
        )
        assert lifecycle.delete(st, row.id)
        assert st.graveyard_covers("s1", "问 一句")
        assert st.graveyard_covers("s1", "答 一句")
        assert lifecycle.restore(st, memory_id=row.id) == 1
        assert st.conn.execute("SELECT COUNT(*) FROM tombstone").fetchone()[0] == 0
        assert not st.graveyard_covers("s1", "问 一句")
        # the restored live turn row takes over the archiver skip decision
        assert st.live_turn_covers("s1", "问 一句")
        assert st.live_turn_covers("s1", "问 一句\n答 一句")
    finally:
        st.close()


def test_tombstone_ttl_90_days(tmp_path):
    st = LedgerStore(tmp_path / "t4.db", force_branch="bigram")
    try:
        old = st.add(
            kind="raw_turn", tags=["session:s1"], text="过期 轮次", session_id="s1",
            created_at=_iso(NOW - timedelta(days=10)),
        )
        st.trim_raw_turns(now=NOW)
        assert st.graveyard_covers("s1", "过期 轮次")
        assert st.conn.execute("SELECT COUNT(*) FROM tombstone").fetchone()[0] >= 1
        # 91 days later the TTL prune drops the tombstone
        st.trim_raw_turns(now=NOW + timedelta(days=91))
        assert st.conn.execute("SELECT COUNT(*) FROM tombstone").fetchone()[0] == 0
        assert not st.graveyard_covers("s1", "过期 轮次")
    finally:
        st.close()


def test_archiver_skips_trimmed_rows_even_with_graveyard_cleared(tmp_path):
    """Next-day re-run still skips after the graveyard snapshot is gone."""
    st = LedgerStore(tmp_path / "arc2.db", force_branch="bigram")
    try:
        ts = NOW.timestamp()
        st.add(
            kind="raw_turn", tags=["session:s1", "profile:dev"], text="问 题\n答 案",
            session_id="s1", source="turn",
            created_at=_iso(NOW - timedelta(days=10)),
        )
        st.trim_raw_turns(now=NOW)
        with st.tx():
            st.conn.execute("DELETE FROM graveyard")
        root = tmp_path / "hermes-root"
        _make_state_db(
            root / "profiles" / "dev" / "state.db", "s1",
            [("user", "问 题"), ("assistant", "答 案")], ts,
        )
        report = archiver.archive(st, root, since=ts - 3600, until=ts + 3600, dry_run=False)
        assert report["totals"]["inserted"] == 0
        assert report["totals"]["skipped_live_written"] == 2
        assert report["reconciled"] is True
    finally:
        st.close()
