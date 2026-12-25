import pytest

from core import lifecycle
from core.store import LedgerStore


def test_add_get_and_stats(store):
    m = store.add(
        kind="decision",
        tags=["project:p"],
        text="量化用 int8",
        project="p",
        profile="dev",
        session_id="s1",
    )
    got = store.get(m.id)
    assert got is not None and got.text == "量化用 int8"
    assert got.tags == ("project:p",)
    assert got.version == 1
    stats = store.stats()
    assert stats["memories"] == 1 and stats["by_kind"] == {"decision": 1}
    assert stats["tokenizer"] == "bigram"
    assert stats["hygiene"] == {
        "enabled": False,
        "coverage_boost": False,
        "layer_enabled": True,
        "coverage_beta": 0.10,
    }


def test_search_scope_is_hard_filter_and_scores_desc(store):
    a = store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限是 30ms")
    b = store.add(kind="fact", tags=["project:beta"], text="TPOT 延迟上限是 50ms")
    res = store.search("TPOT 延迟上限", tags=["project:alpha"], limit=5)
    assert [e.memory_id for e in res.evidence] == [a.id]
    assert res.evidence[0].score > 0
    res_all = store.search("TPOT 延迟上限", limit=5)
    assert {e.memory_id for e in res_all.evidence} == {a.id, b.id}
    assert [e.score for e in res_all.evidence] == sorted(
        [e.score for e in res_all.evidence], reverse=True
    )


def test_search_kinds_filter_and_tie_break_is_stable(store):
    ids = [
        store.add(kind="fact", tags=["project:p"], text="相同 文本 内容").id
        for _ in range(3)
    ]
    res = store.search("相同 文本", kinds=["fact"], limit=3)
    assert [e.memory_id for e in res.evidence] == sorted(ids)
    assert store.search("相同 文本", kinds=["decision"], limit=3).evidence == []


def test_coverage_and_missing_terms_are_reported(store):
    store.add(kind="fact", tags=["project:p"], text="BM25 检索用 WAL 写库")
    store.add(kind="fact", tags=["project:p"], text="延迟上限的判定口径")
    res = store.search("BM25 检索 延迟 zzzznotthere", limit=3)
    ev = res.evidence[0]
    assert 0.0 < ev.coverage < 1.0
    assert "zzzznotthere" in ev.missing_terms
    assert set(ev.missing_terms) & {"延迟"}


def test_supersede_redirects_and_inherits(store):
    old = store.add(
        kind="decision", tags=["project:p", "topic:db"], text="主库用 MySQL 8", valid_from="2026-01-01T00:00:00+00:00"
    )
    new = store.add(
        kind="decision", tags=["project:p"], text="存储换成 PostgreSQL 16", valid_from="2026-06-01T00:00:00+00:00"
    )
    assert lifecycle.supersede(store, old.id, new.id) is True
    # idempotent second call
    assert lifecycle.supersede(store, old.id, new.id) is False

    old_row = store.get(old.id)
    new_row = store.get(new.id)
    assert old_row.superseded_by == new.id
    assert old_row.valid_to == new_row.valid_from == "2026-06-01T00:00:00+00:00"
    assert old_row.known_to is not None
    # inheritance: tags and index tokens of the old row
    assert set(old_row.tags) <= set(new_row.tags)
    assert new_row.version == 2

    # matching the OLD vocabulary must land on the NEW row, scored by the old match
    res = store.search("MySQL 主库", limit=5)
    assert [e.memory_id for e in res.evidence] == [new.id]
    assert res.evidence[0].matched_memory_id == old.id
    assert res.redirected == 1

    # scoped query on the inherited topic tag still finds the replacement
    scoped = store.search("主库", tags=["topic:db"], limit=5)
    assert [e.memory_id for e in scoped.evidence] == [new.id]

    # superseded rows excluded even when asked by id text; include_superseded keeps both
    both = store.search("MySQL 主库", include_superseded=True, limit=5)
    assert {e.memory_id for e in both.evidence} == {old.id, new.id}


def test_supersede_rejects_self_cycle_and_double(store):
    a = store.add(kind="fact", tags=["t"], text="a 事实")
    b = store.add(kind="fact", tags=["t"], text="b 事实")
    c = store.add(kind="fact", tags=["t"], text="c 事实")
    with pytest.raises(ValueError):
        lifecycle.supersede(store, a.id, a.id)
    lifecycle.supersede(store, a.id, b.id)
    with pytest.raises(ValueError):
        lifecycle.supersede(store, a.id, c.id)
    with pytest.raises(ValueError):
        lifecycle.supersede(store, b.id, a.id)  # would be a cycle
    with pytest.raises(LookupError):
        lifecycle.supersede(store, "missing", b.id)


def test_delete_archives_and_restore_returns_original(store):
    m = store.add(
        kind="preference", tags=["profile:dev", "topic:style"], text="回复要简洁", weight=0.7
    )
    lifecycle.record_access(store, m.id)
    before = store.get(m.id)
    assert lifecycle.delete(store, m.id, reason="test-delete") is True
    assert store.get(m.id) is None
    assert lifecycle.graveyard_size(store) == 1
    row = store.conn.execute("SELECT * FROM graveyard WHERE id = ?", (m.id,)).fetchone()
    assert row["reason"] == "test-delete" and row["deleted_at"]
    assert store.search("回复要简洁", limit=3).evidence == []

    assert lifecycle.restore(store, memory_id=m.id) == 1
    after = store.get(m.id)
    assert after == before
    assert lifecycle.graveyard_size(store) == 0
    assert lifecycle.restore(store, memory_id=m.id) == 0


def test_restore_by_session_takes_newest_and_graveyard_cap(store, monkeypatch):
    from core import lifecycle as lc

    one = store.add(kind="raw_turn", tags=["session:s"], text="第一轮", session_id="s")
    two = store.add(kind="raw_turn", tags=["session:s"], text="第二轮", session_id="s")
    lifecycle.delete(store, one.id)
    lifecycle.delete(store, two.id)
    assert lifecycle.restore(store, session_id="s") == 1
    assert store.get(two.id) is not None and store.get(one.id) is None

    # graveyard cap
    for i in range(5):
        mid = store.add(kind="fact", tags=["t"], text=f"cap {i}").id
        lifecycle.delete(store, mid)
    with store.tx() as conn:
        removed = lc._enforce_graveyard_cap(conn, cap=2)
    assert removed >= 3
    assert lifecycle.graveyard_size(store) == 2


def test_decay_protects_accessed_and_dry_run_writes_nothing(store):
    untouched = store.add(kind="fact", tags=["t"], text="没人看过", weight=0.8)
    touched = store.add(kind="fact", tags=["t"], text="被召回过", weight=0.8)
    lifecycle.record_access(store, touched.id)

    dry = lifecycle.decay(store, factor=0.5, dry_run=True)
    assert dry["dry_run"] is True and dry["touched"] == 1 and dry["protected"] == 1
    assert store.get(untouched.id).weight == pytest.approx(0.8)

    out = lifecycle.decay(store, factor=0.5)
    assert out["touched"] == 1
    assert store.get(untouched.id).weight == pytest.approx(0.4)
    assert store.get(touched.id).weight == pytest.approx(0.8 + lifecycle.REINFORCE_DELTA)


def test_decay_dry_run_never_raises(store):
    out = lifecycle.decay(store, factor=2.0, dry_run=True)
    assert "error" in out and out["dry_run"] is True
    with pytest.raises(ValueError):
        lifecycle.decay(store, factor=2.0)


def test_prune_guard_caps_at_half_when_store_is_large(store):
    ids = []
    for i in range(12):
        ids.append(store.add(kind="fact", tags=["t"], text=f"低权重行 {i}", weight=0.1).id)
    high = store.add(kind="fact", tags=["t"], text="高权重行", weight=0.9)
    dry = lifecycle.prune(store, floor=0.2, dry_run=True)
    assert dry["would_remove"] == 6 and dry["guard_active"] is True
    assert store.count() == 13

    out = lifecycle.prune(store, floor=0.2)
    assert out["removed"] == 6
    assert store.count() == 7
    assert store.get(high.id) is not None


def test_prune_guard_stands_down_below_ten_rows(store):
    for i in range(3):
        store.add(kind="fact", tags=["t"], text=f"小库行 {i}", weight=0.05)
    out = lifecycle.prune(store, floor=0.2)
    assert out["guard_active"] is False and out["removed"] == 3
    assert store.count() == 0
    assert lifecycle.graveyard_size(store) == 3


def test_prune_skips_accessed_rows(store):
    a = store.add(kind="fact", tags=["t"], text="被召回的低权", weight=0.05)
    lifecycle.record_access(store, a.id)
    store.add(kind="fact", tags=["t"], text="没被召回的低权", weight=0.05)
    out = lifecycle.prune(store, floor=0.2, protect_accessed=True)
    assert out["removed"] == 1
    assert store.get(a.id) is not None


def test_duplicates_report_only(store):
    a = store.add(kind="fact", tags=["t"], text="同一句话  内容")
    b = store.add(kind="fact", tags=["t"], text="同一句话 内容")
    store.add(kind="fact", tags=["t"], text="另一句话")
    groups = lifecycle.duplicates(store, min_size=2)
    assert len(groups) == 1 and set(groups[0]["ids"]) == {a.id, b.id}
    assert store.count() == 3  # nothing merged


def test_backup_paths_lists_existing_sidecars(db_path):
    from core.paths import backup_paths

    assert backup_paths(db_path) == [str(db_path)]
    s = LedgerStore(db_path, force_branch="bigram")
    try:
        s.add(kind="fact", tags=["project:p"], text="backup paths 用例")
        paths = backup_paths(db_path)
        assert paths[0] == str(db_path)
    finally:
        s.close()


def test_compact_reports_disk_bytes(db_path):
    s = LedgerStore(db_path, force_branch="bigram")
    try:
        for i in range(20):
            s.add(kind="fact", tags=["t"], text=f"compact 行 {i}")
        out = s.compact()
        assert "before" in out and "after" in out
        assert set(out["after"]) == {"main", "wal", "shm"}
    finally:
        s.close()
