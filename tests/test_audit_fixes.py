"""Regression tests for the 2026-12-24 audit findings (P1/P2) and ruling 32."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from adapter import archiver
from adapter.provider import LedgerProvider, hit_window
from core import lifecycle, retrieval
from core.store import LedgerStore


ARCHIVE_DAY = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")


def _archive_ts(hour: int = 12) -> float:
    y, m, d = (int(x) for x in ARCHIVE_DAY.split("-"))
    return datetime(y, m, d, hour, tzinfo=UTC).timestamp()


@pytest.fixture
def store(tmp_path):
    s = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    yield s
    s.close()


# -- ruling 32: coverage definition (R1/R2) ---------------------------------


def test_coverage_unseen_terms_weigh_as_rarest_term(store):
    store.add(kind="fact", tags=["project:p"], text="数据库 迁移 方案")
    ev = store.search("数据库 zzznotexist", tags=["project:p"], limit=3).evidence[0]
    assert ev.missing_terms == ("zzznotexist",)
    assert ev.coverage < 1.0
    # invariant: coverage == 1.0 iff nothing is missing
    full = store.search("数据库 迁移", tags=["project:p"], limit=3).evidence[0]
    assert full.missing_terms == () and full.coverage == pytest.approx(1.0)


def test_fuzzy_hit_counts_in_coverage_and_is_not_corpus_missing(store):
    store.add(kind="fact", tags=["project:p"], text="postgresql migration guide for the scheduler")
    res = store.search("postgresqll migraton", tags=["project:p"], limit=5)
    assert len(res.evidence) == 1
    ev = res.evidence[0]
    assert ev.coverage > 0.0
    assert store.corpus_missing("postgresqll migraton") == ()


def test_expanded_query_terms_include_fuzzy_candidates():
    index = retrieval.build_index(
        [("d1", retrieval.tokenizers("bigram")[0]("postgresql migration guide"))],
        force_branch="bigram",
    )
    terms = retrieval.expanded_query_terms(index, "postgresqll")
    assert "postgresql" in terms and "postgresqll" in terms


# -- store P1/P2 -------------------------------------------------------------


def test_scope_tags_are_normalised_on_read(store):
    store.add(kind="fact", tags=["session:Sess-A", "project:Proj-A"], text="归一化 调度器 延迟")
    res = store.tiered_search("调度器 延迟", session_id="Sess-A", project="Proj-A", budgets=(2, 3, 2, 3))
    tiers = {t.tier: t for t in res.tiers}
    assert tiers["session"].candidates >= 1 and tiers["project"].candidates >= 1
    # the same row is delivered once: the second tier sees it as a duplicate
    assert tiers["project"].dropped_duplicate == 1
    assert [ev.tier for ev in res.evidence] == ["session"]


def test_empty_session_guards_return_false(store):
    store.add(kind="fact", tags=["session:x"], text="内容")
    assert store.has_session_content("", "内容") is False
    assert store.live_turn_covers("", "内容") is False
    assert store.has_session_content("x", "") is False


def test_claim_version_is_monotonic_and_counts_access(store):
    a = store.add(kind="fact", tags=["session:s"], text="v1")
    b = store.add(kind="fact", tags=["session:s"], text="v2")
    lifecycle.supersede(store, a.id, b.id)
    assert len(store.claim_injections("s", [(b.id, 2)])) == 1
    assert store.claim_injections("s", [(b.id, 1)]) == []  # stale version never downgrades
    assert store.claim_injections("s2", [(b.id, 1), (b.id, 2)])[0][1] == 2  # highest offered wins
    row = store.conn.execute(
        "SELECT access_count FROM memories WHERE id = ?", (b.id,)
    ).fetchone()
    assert row["access_count"] == 2  # one for each successful claim (s and s2)


def test_claim_counts_access_and_decay_protects_it(store):
    m = store.add(kind="fact", tags=["session:s"], text="召回 计数", weight=0.8)
    store.claim_injections("s", [(m.id, 1)])
    lifecycle.decay(store, factor=0.5)
    assert store.get(m.id).weight == pytest.approx(0.8)


def test_tx_rollback_does_not_leave_phantom_index_rows(store):
    store.add(kind="fact", tags=["session:s"], text="既有行 调度器")
    with pytest.raises(RuntimeError):
        with store.tx():
            store.add(kind="fact", tags=["session:s"], text="幽灵行 zzghost")
            store.search("zzghost", tags=["session:s"], limit=5)
            raise RuntimeError("rollback")
    assert store.count() == 1
    assert store.search("zzghost", tags=["session:s"], limit=5).evidence == []


def test_search_tie_break_sorts_before_slicing(store):
    for mid in ("zzz", "mmm", "aaa"):
        store.add(kind="fact", tags=["project:p"], text="同分条目 调度器", memory_id=mid)
    assert [e.memory_id for e in store.search("调度器", tags=["project:p"], limit=1).evidence] == ["aaa"]
    assert [e.memory_id for e in store.search("调度器", tags=["project:p"], limit=2).evidence] == ["aaa", "mmm"]


def test_prune_ledger_compares_utc_instants(store):
    m = store.add(kind="fact", tags=["session:s"], text="tz")
    store.record_injections("s-old", [(m.id, 1, None)], at=datetime(2026, 12, 17, 7, 0, tzinfo=timezone(timedelta(hours=8))))
    store.record_injections("s-new", [(m.id, 1, None)], at=datetime(2026, 12, 16, 23, 0, tzinfo=timezone(timedelta(hours=-5))))
    store.prune_ledger(days=7, now=datetime(2026, 12, 24, 0, 0, tzinfo=UTC))
    left = [r[0] for r in store.conn.execute("SELECT session_id FROM injection_ledger")]
    assert left == ["s-new"]


def test_tokens_are_recomputed_when_reader_branch_differs(tmp_path):
    db = tmp_path / "ledger.db"
    s1 = LedgerStore(db, force_branch="bigram")
    s1.add(kind="fact", tags=["project:p"], text="数据库 迁移 方案")
    s1.close()
    s2 = LedgerStore(db, force_branch="jieba")
    try:
        res = s2.search("数据库", tags=["project:p"], limit=5)
        assert len(res.evidence) == 1
        branch = s2.conn.execute("SELECT token_branch FROM memories").fetchone()[0]
        assert branch == "jieba"
    finally:
        s2.close()


def test_supersede_version_chain_known_to_and_inverted_window(store):
    a = store.add(kind="fact", tags=["project:p"], text="A 版本", known_from="2026-12-20T00:00:00+00:00")
    b = store.add(kind="fact", tags=["project:p"], text="B 版本", known_from="2026-12-21T00:00:00+00:00")
    c = store.add(kind="fact", tags=["project:p"], text="C 版本", known_from="2026-12-22T00:00:00+00:00")
    lifecycle.supersede(store, a.id, b.id)
    lifecycle.supersede(store, b.id, c.id)
    assert store.get(a.id).version == 1
    assert store.get(b.id).version == 2
    assert store.get(c.id).version == 3  # old.version + 1, chain stays monotonic
    assert store.get(a.id).known_to == "2026-12-21T00:00:00+00:00"  # = new.known_from
    assert store.get(b.id).known_to == "2026-12-22T00:00:00+00:00"

    old = store.add(kind="fact", tags=["project:p"], text="旧窗", valid_from="2026-12-10T00:00:00+00:00")
    new = store.add(kind="fact", tags=["project:p"], text="新窗", valid_from="2026-12-01T00:00:00+00:00")
    with pytest.raises(ValueError, match="inverted validity window"):
        lifecycle.supersede(store, old.id, new.id)
    assert store.get(old.id).superseded_by is None  # rolled back


def test_mirror_rows_carry_project_scope_and_are_searchable(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    p.on_memory_write("add", "memory", "镜像 记忆 调度器 延迟")
    row = p._store.conn.execute(
        "SELECT tags FROM memories WHERE source = 'memory_mirror'"
    ).fetchone()
    tags = row["tags"].split()
    assert "project:alpha" in tags and "profile:dev" in tags and "session:s1" not in tags
    out = json.loads(p.handle_tool_call("memory_search", {"query": "镜像 记忆 调度器 延迟"}))
    assert out["count"] == 1
    p.shutdown()


def test_default_min_coverage_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli", agent_context="primary")
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert stats["min_coverage"] == 0.0
    p.shutdown()


def test_graveyard_duplicate_delete_and_bad_decay_factor(store):
    store.add(kind="fact", tags=["project:p"], text="墓碑一", memory_id="dup-1")
    lifecycle.delete(store, "dup-1", reason="t1")
    store.add(kind="fact", tags=["project:p"], text="墓碑二", memory_id="dup-1")
    assert lifecycle.delete(store, "dup-1", reason="t2") is True
    out = lifecycle.decay(store, factor="bad", dry_run=True)  # type: ignore[arg-type]
    assert "error" in out


def test_find_live_by_content_is_profile_scoped(store):
    a = store.add(kind="fact", tags=["profile:a"], text="同内容", profile="a", source="memory_mirror")
    store.add(kind="fact", tags=["profile:b"], text="同内容", profile="b", source="memory_mirror")
    assert store.find_live_by_content("同内容", profile="a").id == a.id
    assert store.find_live_by_content("同内容").id != a.id  # unscoped: newest
    assert store.find_live_by_content("同内容", profile="nobody") is None


# -- archiver ----------------------------------------------------------------


def _state_db(path: Path, rows: list[tuple[str, str | None, float | None]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT, profile_name TEXT,"
        " started_at REAL, last_activity_at REAL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
        " content TEXT, timestamp REAL, _compressed_summary TEXT, active INTEGER);"
    )
    ts = _archive_ts()
    conn.execute("INSERT INTO sessions VALUES ('s1', 'C:/work/p', NULL, 'default', ?, ?)", (ts, ts))
    for sid, content, stamp in rows:
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, active) VALUES (?,?,?,?,1)",
            (sid, "user", content, ts if stamp is None else stamp),
        )
    conn.commit()
    conn.close()


def test_archiver_stops_at_failed_message_and_keeps_watermark_back(tmp_path, monkeypatch):
    # A02 is triggered by a real (non-oversize) store.add failure: oversize
    # messages are truncated and stored now, so they no longer block a session.
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "正常一", None), ("s1", "正常二", None), ("s1", "正常三", None)])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    orig_add = store.add

    def fail_second(*a, **k):
        if k.get("text") == "正常二":
            raise RuntimeError("boom")
        return orig_add(*a, **k)

    monkeypatch.setattr(store, "add", fail_second)
    try:
        since, until = archiver.day_window(ARCHIVE_DAY)
        rep = archiver.archive(store, root, since=since, until=until)
        s = rep["profiles"]["default"]["sessions"][0]
        assert s["skipped_error"] == 1 and s["inserted"] == 1
        assert s["fail_open_errors"] == 1
        assert store.watermark("default", "s1") == 1  # not past the failed row
        assert rep["reconciled"] is False
        # third message was not inserted past the failing one
        assert store.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE kind = 'raw_turn'"
        ).fetchone()[0] == 1
        # rerun collides with the same failure, no duplicate row
        rep2 = archiver.archive(store, root, since=since, until=until)
        s2 = rep2["profiles"]["default"]["sessions"][0]
        assert s2["skipped_error"] == 1 and s2["inserted"] == 0
        assert store.watermark("default", "s1") == 1
        assert store.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    finally:
        store.close()


def test_archiver_error_entry_carries_every_key(tmp_path, monkeypatch):
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "消息", None)])
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    orig = archiver._archive_session

    def boom(*a, **k):
        raise RuntimeError("injected")

    monkeypatch.setattr(archiver, "_archive_session", boom)
    try:
        since, until = archiver.day_window(ARCHIVE_DAY)
        rep = archiver.archive(store, root, since=since, until=until)
        entry = rep["profiles"]["default"]["sessions"][0]
        assert entry["error"].startswith("RuntimeError")
        assert entry["fail_open_errors"] == 0 and entry["watermark_before"] == 0
        assert entry["truncated_oversize"] == 0
        archiver.render_markdown(rep)  # must not KeyError
    finally:
        monkeypatch.setattr(archiver, "_archive_session", orig)
        store.close()


def test_archiver_concurrent_runs_do_not_duplicate(tmp_path):
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "并发 A", None), ("s1", "并发 B", None), ("s1", "并发 C", None)])
    db = tmp_path / "ledger.db"
    LedgerStore(db, force_branch="bigram").close()
    orig = LedgerStore.watermark

    def slow(self, *a, **k):
        time.sleep(0.2)
        return orig(self, *a, **k)

    LedgerStore.watermark = slow  # type: ignore[assignment]
    since, until = archiver.day_window(ARCHIVE_DAY)
    errs: list[BaseException] = []

    def run():
        try:
            st = LedgerStore(db, force_branch="bigram")
            archiver.archive(st, root, since=since, until=until)
            st.close()
        except BaseException as exc:  # pragma: no cover
            errs.append(exc)

    ts = [threading.Thread(target=run) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    LedgerStore.watermark = orig  # type: ignore[assignment]
    st = LedgerStore(db, force_branch="bigram")
    try:
        assert st.conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 3
        assert not errs
    finally:
        st.close()


def test_lookback_overflow_and_dry_run_creates_no_db(tmp_path):
    assert archiver.parse_lookback_hours("1e308")[0] == archiver.DEFAULT_LOOKBACK_HOURS
    assert archiver.parse_lookback_hours("20000000")[1]
    root = tmp_path / "root"
    _state_db(root / "state.db", [("s1", "消息", None)])
    target = tmp_path / "nested" / "fresh.db"
    rc = archiver.main([
        "--dry-run", "--db", str(target), "--hermes-root", str(root),
        "--lookback-hours", "168", "--json",
    ])
    assert rc == 2 or rc == 0  # report-only; exit code reflects reconciliation only
    assert not target.exists() and not target.parent.exists()


# -- provider ----------------------------------------------------------------


def _provider(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    kwargs = {"hermes_home": "C:/scratch/profiles/dev", "platform": "cli",
              "agent_context": "primary", "agent_workspace": "hermes", "cwd": "C:/work/alpha"}
    kwargs.update(kw)
    p.initialize("s1", **kwargs)
    return p


def test_hit_window_positions_survive_length_changing_case_folding():
    text = "İ" + "甲" * 40 + " HITWORD 命中 " + "乙" * 320
    out = hit_window(text, "hitword")
    assert "HITWORD" in out
    assert len(out.strip("…")) == 200


def test_memory_search_scope_and_user_tags_are_and_not_or(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["project:alpha", "topic:q"], text="alpha 调度器 延迟")
    st.add(kind="fact", tags=["project:beta", "topic:q"], text="beta 调度器 延迟")
    out = json.loads(p.handle_tool_call("memory_search", {"query": "调度器 延迟", "project": "alpha", "tags": ["topic:q"]}))
    assert out["count"] == 1
    assert all("project:alpha" in r["tags"] for r in out["results"])
    # a tag from another project can no longer bypass the project scope
    out2 = json.loads(p.handle_tool_call("memory_search", {"query": "调度器 延迟", "project": "alpha", "tags": ["topic:none"]}))
    assert out2["count"] == 0
    p.shutdown()


def test_tool_add_builds_scope_tags_and_rejects_empty_text(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    out = json.loads(p.handle_tool_call("memory_add", {"kind": "fact", "tags": ["topic:quant"], "text": "工具写入 调度器 延迟"}))
    assert out["ok"] and any(t.startswith("project:") for t in out["tags"])
    bad = json.loads(p.handle_tool_call("memory_add", {"kind": "fact", "tags": ["topic:quant"], "text": None}))
    assert "error" in bad
    raw = p._store.conn.execute("SELECT text FROM memories").fetchall()
    assert [r[0] for r in raw] == ["工具写入 调度器 延迟"]
    p.shutdown()


def test_replace_same_content_keeps_one_live_row(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    p.on_memory_write("add", "memory", "同内容 固定文本")
    p.on_memory_write("replace", "memory", "同内容 固定文本", {"previous_content": "同内容 固定文本"})
    rows = p._store.conn.execute(
        "SELECT COUNT(*) FROM memories WHERE superseded_by IS NULL AND source = 'memory_mirror'"
    ).fetchone()[0]
    assert rows == 1
    p.shutdown()


def test_reset_switch_clears_all_pending_anchors(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    p._store.add(kind="fact", tags=["project:alpha"], text="reset 清理 调度器")
    assert p.prefetch("reset 清理 调度器", session_id="s1")
    p.on_session_switch("s1b", reset=True)
    assert not {k: v for k, v in p._pending_anchor.items() if v}
    assert p._last_recall is None
    p.shutdown()


def test_is_available_is_thread_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    bad: list[str] = []

    def worker():
        prov = LedgerProvider()
        for _ in range(25):
            if not prov.is_available():
                bad.append(prov._init_error)
                return

    ts = [threading.Thread(target=worker) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not bad
