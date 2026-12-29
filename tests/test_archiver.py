"""Archiver: read-only state.db -> ledger store, idempotency, skip, reconciliation."""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from adapter import archiver
from core import lifecycle
from core.store import LedgerStore

def _recent_day(days_ago: int = 1) -> str:
    """Archive-window day relative to today.

    ``archive()`` runs ``trim_raw_turns`` (RAW_TURN_RETENTION_DAYS = 7) right
    after writing, so a hard-coded fixture date rots out of the tests as soon
    as the wall clock moves past it; derive the day from ``now`` instead.
    """
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


DAY = _recent_day(1)       # archive window day
PREV_DAY = _recent_day(2)  # day before the window
NEXT_DAY = _recent_day(0)  # today (outside the window)


def _make_state_db(path: Path) -> sqlite3.Connection:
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
    return conn


def _epoch(day: str, hour: int = 12) -> float:
    y, m, d = (int(x) for x in day.split("-"))
    return datetime(y, m, d, hour, tzinfo=UTC).timestamp()


def _fixture_root(tmp_path: Path) -> Path:
    root = tmp_path / "hermes-root"
    conn = _make_state_db(root / "state.db")
    conn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES ('s-default', 'C:/work/proj-a', NULL, 'default', ?, ?)",
        (_epoch(DAY, 10), _epoch(DAY, 9)),
    )
    conn.commit()
    conn.close()

    pconn = _make_state_db(root / "profiles" / "dev" / "state.db")
    pconn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES ('sess-in', 'C:/work/proj-b', 'proj-x', 'dev', ?, ?)",
        (_epoch(DAY, 11), _epoch(DAY, 9)),
    )
    pconn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES ('sess-out', 'C:/work/proj-b', NULL, 'dev', ?, ?)",
        (_epoch(PREV_DAY, 11), _epoch(PREV_DAY, 9)),
    )
    # NULL last_activity_at falls back to started_at
    pconn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES ('sess-null-activity', 'C:/work/proj-c', NULL, 'dev', NULL, ?)",
        (_epoch(DAY, 8),),
    )
    rows = [
        ("sess-in", "user", "TPOT 延迟上限是多少？vllm 的 WAL 并发", _epoch(DAY, 11), 0, 1),
        ("sess-in", "assistant", "30ms，用 WAL + busy_timeout=5000", _epoch(DAY, 11), 0, 1),
        ("sess-in", "assistant", "", _epoch(DAY, 11), 0, 1),  # empty
        ("sess-in", "assistant", "压缩摘要占位", _epoch(DAY, 11), 1, 1),  # compressed
        ("sess-in", "assistant", "失活消息", _epoch(DAY, 11), 0, 0),  # inactive
        ("sess-out", "user", "窗口外的消息", _epoch(PREV_DAY, 11), 0, 1),
        ("sess-null-activity", "user", "回退到 started_at 的消息", _epoch(DAY, 8), 0, 1),
    ]
    pconn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp, _compressed_summary, active)"
        " VALUES (?,?,?,?,?,?)",
        rows,
    )
    pconn.commit()
    pconn.close()
    return root


def _window(day: str | None = None) -> tuple[float, float]:
    return archiver.day_window(day or DAY)


# -- windows / discovery -----------------------------------------------------


def test_day_window_is_utc_day_epoch():
    since, until = archiver.day_window("2026-12-22")
    assert since == datetime(2026, 12, 22, tzinfo=UTC).timestamp()
    assert until - since == 86400.0
    now = datetime(2026, 12, 23, 3, 30, tzinfo=UTC)
    assert archiver.day_window(None, now=now) == archiver.day_window("2026-12-22")


def test_list_state_dbs_covers_default_and_profiles(tmp_path):
    root = _fixture_root(tmp_path)
    (root / "profiles" / "empty").mkdir(parents=True)
    found = archiver.list_state_dbs(root)
    assert [p for p, _ in found] == ["default", "dev"]
    assert found[0][1] == root / "state.db"
    assert found[1][1] == root / "profiles" / "dev" / "state.db"


# -- archive semantics -------------------------------------------------------


def test_first_run_archives_then_rerun_is_noop(tmp_path):
    root = _fixture_root(tmp_path)
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until)
        assert report["reconciled"] is True
        dev = report["profiles"]["dev"]
        sess = {s["session_id"]: s for s in dev["sessions"]}
        assert set(sess) == {"sess-in", "sess-null-activity"}  # window by epoch, sess-out excluded
        assert sess["sess-in"]["candidates"] == 5
        assert sess["sess-in"]["inserted"] == 2
        assert sess["sess-in"]["skipped_empty"] == 1
        assert sess["sess-in"]["skipped_compressed"] == 1
        assert sess["sess-in"]["skipped_inactive"] == 1
        assert sess["sess-in"]["watermark_after"] == 5
        assert report["profiles"]["default"]["totals"]["inserted"] == 0  # session had no messages
        assert sess["sess-null-activity"]["inserted"] == 1
        assert store.count() == 3

        rows = store.conn.execute(
            "SELECT kind, source, tags, project, profile, session_id, text FROM memories ORDER BY rowid"
        ).fetchall()
        by_session = {}
        for r in rows:
            by_session.setdefault(r["session_id"], []).append(r)
        in_rows = by_session["sess-in"]
        assert len(in_rows) == 2
        user_row = next(r for r in in_rows if "role:user" in r["tags"].split())
        assert user_row["kind"] == "raw_turn" and user_row["source"] == "archive"
        # ruling 26: cwd basename wins over project_id ("proj-b", not "proj-x")
        assert user_row["project"] == "proj-b" and user_row["profile"] == "dev"
        assert {"project:proj-b", "profile:dev", "session:sess-in", "topic:tpot", "topic:vllm"} <= set(
            user_row["tags"].split()
        )
        assert "TPOT 延迟上限是多少？" in user_row["text"]
        assert by_session["sess-null-activity"][0]["project"] == "proj-c"

        again = archiver.archive(store, root, since=since, until=until)
        assert again["totals"]["inserted"] == 0
        assert again["sessions_in_window"] == 3  # same window, but nothing new
        assert all(
            s["candidates"] == 0
            for p in again["profiles"].values()
            for s in p["sessions"]
        )
        assert store.count() == 3
        assert store.watermark("dev", "sess-in") == 5
    finally:
        store.close()


def test_dry_run_writes_nothing(tmp_path):
    root = _fixture_root(tmp_path)
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until, dry_run=True)
        assert report["totals"]["inserted"] == 3
        assert store.count() == 0
        assert store.watermark("dev", "sess-in") == 0
    finally:
        store.close()


def test_profile_filter(tmp_path):
    root = _fixture_root(tmp_path)
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until, profiles=["dev"])
        assert list(report["profiles"]) == ["dev"]
    finally:
        store.close()


# -- skip live-written overlap (4-way LIKE + fail-open) ----------------------


def test_skip_live_written_respects_prefix_boundary_and_line_segments(tmp_path):
    root = tmp_path / "root"
    conn = _make_state_db(root / "state.db")
    sessions = [
        ("sess-short", "C:/work/p", None, "default", _epoch(DAY), _epoch(DAY)),
        ("sess-short-extension", "C:/work/p", None, "default", _epoch(DAY), _epoch(DAY)),
    ]
    conn.executemany(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES (?,?,?,?,?,?)",
        sessions,
    )
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
        [
            ("sess-short", "user", "TPOT 延迟上限是多少", _epoch(DAY)),
            ("sess-short-extension", "user", "TPOT 延迟上限是多少", _epoch(DAY)),
            ("sess-short-extension", "assistant", "30ms", _epoch(DAY)),
            ("sess-short-extension", "user", "30", _epoch(NEXT_DAY)),  # substring, not a line
        ],
    )
    conn.commit()
    conn.close()

    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        # live write exists only for the LONGER session id, and only for the turn text
        store.add(
            kind="raw_turn",
            tags=["profile:dev", "project:p", "session:sess-short-extension"],
            text="TPOT 延迟上限是多少\n30ms",
            session_id="sess-short-extension",
            source="turn",
        )
        since, until = archiver.day_window(DAY)
        report = archiver.archive(store, root, since=since, until=until)
        sess = {s["session_id"]: s for s in report["profiles"]["default"]["sessions"]}
        # sess-short must NOT be skipped just because sess-short-extension has the same text
        assert sess["sess-short"]["inserted"] == 1
        assert sess["sess-short"]["skipped_live_written"] == 0
        # the extension session skips the two messages covered by its live turn row
        assert sess["sess-short-extension"]["skipped_live_written"] == 2
        # 3 messages in that session: 2 covered by the live turn row, "30" is not a line segment
        assert sess["sess-short-extension"]["inserted"] == 1
    finally:
        store.close()


def test_live_turn_covers_matches_tag_in_any_position(store):
    store.add(
        kind="raw_turn",
        tags=["profile:p", "session:sess-center", "project:q"],
        text="问题\n回答",
        session_id="sess-center",
        source="turn",
    )
    assert store.live_turn_covers("sess-center", "问题") is True
    assert store.live_turn_covers("sess-center", "回答") is True
    assert store.live_turn_covers("sess-center", "问题\n回答") is True
    assert store.live_turn_covers("sess-center", "问") is False
    assert store.live_turn_covers("sess-center-2", "问题") is False
    # a row from another source never counts as a live write
    store.add(kind="fact", tags=["session:sess-center"], text="问题", source="tool")
    # has_session_content is exact-content only; segment coverage belongs to live_turn_covers
    assert store.has_session_content("sess-center", "问题\n回答", source="turn") is True
    assert store.has_session_content("sess-center", "问题", source="turn") is False
    assert store.has_session_content("sess-center", "问题", source="tool") is True
    assert store.live_turn_covers("sess-center", "问题") is True  # unchanged by the tool row


def test_fail_open_archives_when_overlap_lookup_errors(tmp_path, monkeypatch):
    root = _fixture_root(tmp_path)
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        def boom(*_a, **_k):
            raise RuntimeError("store hiccup")

        monkeypatch.setattr(store, "live_turn_covers", boom)
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until)
        assert report["fail_open_errors"] > 0
        assert report["totals"]["inserted"] == 3  # archived rather than dropped
        assert report["reconciled"] is True
    finally:
        store.close()


# -- source safety / snapshots ----------------------------------------------


def test_source_db_is_not_modified(tmp_path):
    root = _fixture_root(tmp_path)
    db = root / "profiles" / "dev" / "state.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        archiver.archive(store, root, since=since, until=until)
    finally:
        store.close()
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_backup_api_snapshot_sees_wal_rows_that_a_main_file_copy_loses(tmp_path):
    live = tmp_path / "state.db"
    conn = sqlite3.connect(str(live))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
    conn.commit()
    conn.executemany("INSERT INTO messages (content) VALUES (?)", [(f"msg {i}",) for i in range(200)])
    conn.commit()  # rows now live in state.db-wal, main file not yet checkpointed

    main_only = tmp_path / "main-only.db"
    shutil.copy2(live, main_only)  # what NOT to do
    try:
        main_count = sqlite3.connect(str(main_only)).execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    except sqlite3.OperationalError:  # the table itself lives in the WAL
        main_count = 0

    snap = archiver.snapshot_with_backup_api(live, tmp_path / "snapshot.db")
    snap_count = sqlite3.connect(str(snap)).execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    conn.close()
    assert snap_count == 200
    assert main_count < 200, "main-file copy must be the documented lossy path"


# -- promotion candidates / report ------------------------------------------


def test_promotion_candidates_reflect_access_and_supersede(tmp_path):
    root = _fixture_root(tmp_path)
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        a = store.add(kind="fact", tags=["project:p", "topic:tpot"], text="TPOT 结论 30ms")
        b = store.add(kind="fact", tags=["project:p", "topic:tpot"], text="TPOT 结论 40ms")
        lifecycle.record_access(store, a.id)
        lifecycle.record_access(store, a.id)
        lifecycle.supersede(store, a.id, b.id)
        store.add(kind="fact", tags=["project:p", "topic:other"], text="无关主题")
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until)
        top = report["promotion_candidates"][0]
        assert top["topic"] == "topic:tpot"
        assert top["accesses"] == 2 and top["superseded"] == 1
        assert top["rows"] >= 2  # archived fixture messages also carry topic:tpot
    finally:
        store.close()


def test_render_markdown_has_tables_and_totals(tmp_path):
    root = _fixture_root(tmp_path)
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until)
        md = archiver.render_markdown(report)
        assert "# ledger archive report" in md
        assert "Per-session reconciliation" in md
        assert "| dev |" in md and "inserted" in md
        assert "Promotion candidates" in md
        assert "reconciled: True" in md
    finally:
        store.close()


def test_cli_main_writes_report(tmp_path, capsys):
    root = _fixture_root(tmp_path)
    report_path = tmp_path / "reports" / "archive.md"
    rc = archiver.main(
        [
            "--hermes-root", str(root),
            "--date", DAY,
            "--db", str(tmp_path / "ledger.db"),
            "--report", str(report_path),
        ]
    )
    assert rc == 0
    assert "ledger archive report" in report_path.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "# ledger archive report" in out


# -- rolling lookback window (M6: 3-hourly cron for a machine that is off overnight) --


def _root_with_activity(root: Path, entries: list[tuple[str, float, list[str]]]) -> Path:
    """One state.db (default profile) with sessions at given epoch activities."""
    conn = _make_state_db(root / "state.db")
    for sid, activity, msgs in entries:
        conn.execute(
            "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
            " VALUES (?, 'C:/work/p', NULL, 'default', ?, ?)",
            (sid, activity, activity),
        )
        conn.executemany(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
            [(sid, "user", text, activity) for text in msgs],
        )
    conn.commit()
    conn.close()
    return root


def test_lookback_window_is_half_open_rolling():
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    since, until = archiver.lookback_window(72, now=now)
    assert until == now.timestamp()
    assert since == now.timestamp() - 72 * 3600.0
    with pytest.raises(ValueError):
        archiver.lookback_window(0, now=now)
    with pytest.raises(ValueError):
        archiver.lookback_window(-1, now=now)


def test_parse_lookback_hours_falls_back_on_bad_values():
    assert archiver.parse_lookback_hours(None) == (72.0, None)
    assert archiver.parse_lookback_hours("") == (72.0, None)
    assert archiver.parse_lookback_hours("48") == (48.0, None)
    assert archiver.parse_lookback_hours(3) == (3.0, None)
    for bad in ("0", "-5", "abc", "nan", "inf", "-inf", 0, -1, float("nan"), float("inf"), True):
        hours, warning = archiver.parse_lookback_hours(bad)
        assert hours == 72.0 and warning, (bad, hours, warning)


def test_rolling_window_boundaries_across_utc_boundary(tmp_path):
    now = datetime.now(UTC)
    e = now.timestamp()
    root = _root_with_activity(
        tmp_path / "root",
        [
            ("s-3h", e - 3 * 3600, ["三小时前的消息"]),
            ("s-24h", e - 24 * 3600, ["一天前的消息"]),
            ("s-48h", e - 48 * 3600, ["两天前的消息"]),
            ("s-71h", e - 71 * 3600, ["七十一小时前的消息"]),
            ("s-73h", e - 73 * 3600, ["窗口外的老消息"]),
        ],
    )
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = archiver.lookback_window(72, now=now)
        report = archiver.archive(store, root, since=since, until=until,
                                  window_mode="lookback", lookback_hours=72)
        assert report["reconciled"] is True
        assert report["window"]["mode"] == "lookback"
        assert report["window"]["lookback_hours"] == 72
        sessions = {s["session_id"] for s in report["profiles"]["default"]["sessions"]}
        assert sessions == {"s-3h", "s-24h", "s-48h", "s-71h"}  # 73h excluded
        assert report["totals"]["inserted"] == 4
        assert store.count() == 4
        # idempotent re-run with the same window
        again = archiver.archive(store, root, since=since, until=until,
                                 window_mode="lookback", lookback_hours=72)
        assert again["totals"]["inserted"] == 0 and again["sessions_in_window"] == 4
        assert all(s["candidates"] == 0 for s in again["profiles"]["default"]["sessions"])
    finally:
        store.close()


def test_shutdown_gap_picked_up_by_overlapping_lookback_runs(tmp_path):
    """Machine off 20 hours: the next 72h run still sees the missed messages, no dupes."""
    now = datetime.now(UTC)
    base = now.timestamp() - 40 * 3600  # last run was 40h ago
    root = _root_with_activity(
        tmp_path / "root",
        [("s-before-gap", base - 3600, ["关机前的消息"])],
    )
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        # run 1 just before shutdown (window ending at base)
        s1, u1 = archiver.lookback_window(72, now=datetime.fromtimestamp(base, UTC))
        r1 = archiver.archive(store, root, since=s1, until=u1, lookback_hours=72, window_mode="lookback")
        assert r1["totals"]["inserted"] == 1
        # 20h of downtime produced a message that never got archived in real time
        conn = sqlite3.connect(str(root / "state.db"))
        gap_ts = base + 20 * 3600
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
            ("s-before-gap", "user", "关机期间产生的消息", gap_ts),
        )
        conn.commit()
        conn.close()
        # three 3-hourly runs with overlapping windows: only the new message is added once
        for step in (23, 26, 29):
            s, u = archiver.lookback_window(72, now=datetime.fromtimestamp(base + step * 3600, UTC))
            r = archiver.archive(store, root, since=s, until=u, lookback_hours=72, window_mode="lookback")
            assert r["reconciled"] is True
            assert r["totals"]["inserted"] == (1 if step == 23 else 0)
        assert store.count() == 2
    finally:
        store.close()


def test_cli_lookback_mode_env_override_and_invalid_fallback(tmp_path, monkeypatch, capsys):
    now = datetime.now(UTC).timestamp()
    root = _root_with_activity(
        tmp_path / "root", [("s-now", now - 600, ["刚刚的消息"])]
    )
    db = tmp_path / "ledger.db"

    # invalid env value -> warning, default 72h, still archives
    monkeypatch.setenv("LEDGER_ARCHIVE_LOOKBACK_HOURS", "abc")
    rc = archiver.main(["--hermes-root", str(root), "--db", str(db), "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "invalid lookback hours" in captured.err
    import json as _json

    payload = _json.loads(captured.out)
    assert payload["window"]["mode"] == "lookback"
    assert payload["window"]["lookback_hours"] == 72.0
    assert "invalid lookback hours" in payload["window"]["warning"]
    assert payload["totals"]["inserted"] == 1

    # env override respected (24h), explicit flag beats env (6h)
    monkeypatch.setenv("LEDGER_ARCHIVE_LOOKBACK_HOURS", "24")
    capsys.readouterr()
    archiver.main(["--hermes-root", str(root), "--db", str(db), "--json"])
    assert _json.loads(capsys.readouterr().out)["window"]["lookback_hours"] == 24.0
    archiver.main(["--hermes-root", str(root), "--db", str(db), "--lookback-hours", "6", "--json"])
    assert _json.loads(capsys.readouterr().out)["window"]["lookback_hours"] == 6.0

    # --date still works and reports date mode
    archiver.main(["--hermes-root", str(root), "--db", str(db), "--date", DAY, "--json"])
    out = _json.loads(capsys.readouterr().out)
    assert out["window"]["mode"] == "date" and "lookback_hours" not in out["window"]


# -- ruling 26: archived and live-written rows share one project naming rule --


def test_project_slug_shared_rule():
    from adapter.topics import project_slug

    assert project_slug(r"C:\work\lora") == "lora"
    assert project_slug("C:/work/vlm/") == "vlm"
    assert project_slug("C:/work/alpha") == "alpha"
    assert project_slug("p_078a50f2") == "p_078a50f2"
    assert project_slug("") == "general"
    assert project_slug(None) == "general"
    assert project_slug("  ....  ", "") == ""
    assert project_slug("My Project (2)") == "my-project-2"


def test_archived_project_tag_equals_sync_turn_tag(tmp_path):
    """Same session: archiver (cwd basename) and sync_turn (workspace basename) agree."""
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    root = tmp_path / "root"
    conn = _make_state_db(root / "state.db")
    ws = r"C:\work\lora"
    conn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES ('s-lora', ?, 'p_078a50f2', 'default', ?, ?)",
        (ws, _epoch(DAY), _epoch(DAY)),
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s-lora','user','cuda 训练配置',?)",
        (_epoch(DAY),),
    )
    conn.commit()
    conn.close()

    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        report = archiver.archive(store, root, since=since, until=until)
        assert report["reconciled"] is True

        provider = LedgerProvider()
        provider.initialize(
            "s-live",
            hermes_home=str(tmp_path / "profiles" / "dev"),
            platform="cli",
            agent_context="primary",
            agent_workspace="hermes",
            cwd=ws,
            resumed=False,
            message_count=0,
        )
        # the provider must write into the same store instance under test
        provider._store.close()
        provider._store = store
        provider.sync_turn("cuda 学习率", "1e-4", session_id="s-live")

        rows = store.conn.execute(
            "SELECT source, project, tags FROM memories ORDER BY rowid"
        ).fetchall()
        archived = next(r for r in rows if r["source"] == "archive")
        live = next(r for r in rows if r["source"] == "turn")
        assert archived["project"] == "lora" and live["project"] == "lora"
        assert "project:lora" in archived["tags"].split()
        assert "project:lora" in live["tags"].split()
        # no project_id-derived namespace remains
        assert not any("project:p_" in r["tags"] for r in rows)
    finally:
        store.close()


def test_unknown_project_id_without_cwd_falls_back_to_general(tmp_path):
    """D6: project_id only maps through projects.db; unknown id + no cwd -> general."""
    root = tmp_path / "root"
    conn = _make_state_db(root / "state.db")
    conn.execute(
        "INSERT INTO sessions (id, cwd, project_id, profile_name, last_activity_at, started_at)"
        " VALUES ('s-nocwd', NULL, 'p_abc123', 'default', ?, ?)",
        (_epoch(DAY), _epoch(DAY)),
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s-nocwd','user','无 cwd 的会话',?)",
        (_epoch(DAY),),
    )
    conn.commit()
    conn.close()
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since, until = _window()
        archiver.archive(store, root, since=since, until=until)
        row = store.conn.execute("SELECT project, tags FROM memories").fetchone()
        assert row["project"] == "general" and "project:general" in row["tags"].split()
    finally:
        store.close()
