"""batch5 contract 1: TAL contribution issue v2.1 (claims 1/2 + defects 1/2).

Acceptance points follow issues/batch5_tal_contrib_a.md §2.4 / §3.2 / §4 / §5.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from core import retrieval
from core.models import Evidence, TieredResult, TierTrace
from core.obs.api import ObsRecorder
from core.obs.model import build_event, row_to_event
from core.obs.store import ObsStore

NOW = datetime(2026, 12, 28, 9, 0, 0, tzinfo=timezone.utc)

FORBIDDEN_ZH = frozenset({
    "功能", "特点", "状态", "记忆", "删除", "检索", "查询", "预算", "索引", "召回",
    "缓存", "配置", "错误", "日志", "文件", "数据库", "用户", "系统", "任务", "结果",
    "数据", "文本", "问题", "方法", "方式", "时间", "版本", "模型", "服务", "接口",
    "测试", "删", "读", "写", "改", "查", "跑", "测",
})


def _ev(mid: str, *, tier: str = "project") -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=1.0, content=f"text {mid}",
        kind="fact", tags=(), version=1, coverage=0.8, missing_terms=(), tier=tier,
    )


def _result(evs: list[Evidence], *, kept: int | None = None) -> TieredResult:
    n_kept = len(evs) if kept is None else kept
    ids = [e.memory_id for e in evs][:n_kept] or [f"k{i}" for i in range(n_kept)]
    return TieredResult(
        query="q", evidence=evs,
        tiers=[TierTrace("project", 3, 3, n_kept, n_kept, n_kept, 0, 0, ids, 0.1)],
    )


def _row(path, row_id: int) -> dict:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute("SELECT * FROM recall_event WHERE id = ?", (row_id,)).fetchone())
    finally:
        conn.close()


def _all_rows(path) -> list[dict]:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM recall_event ORDER BY id")]
    finally:
        conn.close()


def _read_event(path, row_id: int):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return row_to_event(conn.execute(
            "SELECT * FROM recall_event WHERE id = ?", (row_id,)
        ).fetchone())
    finally:
        conn.close()


def _event(session: str = "s1", selected=None, evs=None, kept=None):
    evs = evs if evs is not None else [_ev("m0"), _ev("m1"), _ev("m2")]
    selected = evs[:1] if selected is None else selected
    return build_event(NOW, session, "检索 召回", selected, _result(evs, kept=kept), {"duration_ms": 1.0})


# -- claim 1: schema + lazy migration ----------------------------------------


def test_fresh_schema_injected_columns_types_nullable(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        assert store.check() == ""
        info = {
            str(r[1]): (str(r[2] or ""), int(r[3]))
            for r in sqlite3.connect(str(tmp_path / "obs.db")).execute("PRAGMA table_info(recall_event)")
        }
        assert info["injected"] == ("INTEGER", 0)
        assert info["injected_ids"] == ("TEXT", 0)
    finally:
        store.close()


def test_lazy_migration_adds_injected_columns_without_touching_old_rows(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    r1 = store.insert_event(_event())
    r1_delivered = store.record_delivery(r1, injected_ids=["m0"], at=NOW)
    r2 = store.insert_event(_event())
    epoch = store.get_meta("delivery_epoch_id")
    store.close()
    assert r1_delivered is True
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("ALTER TABLE recall_event DROP COLUMN injected")
        conn.execute("ALTER TABLE recall_event DROP COLUMN injected_ids")
        conn.commit()
    finally:
        conn.close()

    store2 = ObsStore(path)
    try:
        assert store2.check() == ""
        assert store2.read_only is False
        cols = {
            str(r[1])
            for r in sqlite3.connect(str(path)).execute("PRAGMA table_info(recall_event)")
        }
        assert {"injected", "injected_ids"} <= cols
        assert store2.get_meta("delivery_epoch_id") == epoch
        old1 = _row(path, r1)
        old2 = _row(path, r2)
        assert old1["delivered_at"] is not None  # old delivery stamp untouched
        assert old1["injected"] is None and old1["injected_ids"] is None
        assert old2["injected"] is None and old2["injected_ids"] is None
        # to_row() for new rows unaffected by the read-side fields
        r3 = store2.insert_event(_event())
        assert _row(path, r3)["injected"] is None
        assert len(store2.all_events()) == 3
    finally:
        store2.close()

    # second open: idempotent, no duplicate ALTER, values stable
    store3 = ObsStore(path)
    try:
        assert store3.check() == ""
        assert store3.get_meta("delivery_epoch_id") == epoch
        assert _row(path, r1)["injected"] is None  # not backfilled by migration
    finally:
        store3.close()


# -- claim 1: record_delivery matrix ----------------------------------------


def test_record_delivery_matrix_and_idempotence(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    try:
        rid = store.insert_event(_event())
        legacy = _row(path, rid)
        assert legacy["injected"] is None and legacy["injected_ids"] is None

        # None (legacy shape): delivered_at only, both detail columns NULL
        assert store.record_delivery(rid, at=NOW) is True
        row = _row(path, rid)
        assert row["delivered_at"] is not None
        assert row["injected"] is None and row["injected_ids"] is None

        # second call with ids/at is a no-op and does not overwrite
        assert store.record_delivery(rid, injected_ids=["a"], at=NOW + timedelta(seconds=1)) is False
        row2 = _row(path, rid)
        assert (row2["delivered_at"], row2["injected"], row2["injected_ids"]) == (
            row["delivered_at"], None, None,
        )

        # [] -> 0 / '[]' (distinct from NULL); order kept, no dedup/sort
        rid2 = store.insert_event(_event())
        assert store.record_delivery(rid2, injected_ids=[]) is True
        row = _row(path, rid2)
        assert row["injected"] == 0 and row["injected_ids"] == "[]"

        rid3 = store.insert_event(_event())
        assert store.record_delivery(rid3, injected_ids=["b", "a", "b"]) is True
        row = _row(path, rid3)
        assert row["injected"] == 3
        assert row["injected_ids"] == '["b","a","b"]'

        with pytest.raises(ValueError):
            store.record_delivery(rid3, injected_ids="ab")
        with pytest.raises(ValueError):
            store.record_delivery(rid3, injected_ids=123)
    finally:
        store.close()


def test_record_delivery_retention_noop(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    try:
        rid = store.insert_event(_event())
        store.delete_raw_day(NOW.astimezone().strftime("%Y-%m-%d"))
        assert store.record_delivery(rid, injected_ids=["m0"], at=NOW) is False
        conn = sqlite3.connect(str(path))
        try:
            assert conn.execute("SELECT COUNT(*) FROM recall_event").fetchone()[0] == 0
        finally:
            conn.close()
    finally:
        store.close()


def test_delivered_row_identity_bucketed_by_state(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    try:
        # candidates=5, skipped_ledger=2, delivered 3
        evs = [_ev(f"m{i}") for i in range(5)]
        event = _event(selected=evs[:3], evs=evs, kept=5)
        assert (event.candidates, event.skipped_ledger) == (5, 2)
        rid = store.insert_event(event)
        delivered_ids = [e.memory_id for e in evs[:3]]
        assert store.record_delivery(rid, injected_ids=delivered_ids) is True

        # undelivered row: legal half-way signal, only NULL asserted
        undelivered = store.insert_event(_event(selected=evs[:1], evs=evs, kept=5))
        d = _row(path, rid)
        assert d["injected"] == 3 == d["candidates"] - d["skipped_ledger"]
        assert d["injected"] == len(json.loads(d["injected_ids"]))
        assert json.loads(d["injected_ids"]) == delivered_ids
        u = _row(path, undelivered)
        assert u["injected"] is None and u["injected_ids"] is None
        # read side: NULL -> None / [] and corrupt JSON does not raise
        ev = _read_event(path, undelivered)
        assert ev.injected is None and ev.injected_ids == []
        corrupt = _event()
        corrupt_id = store.insert_event(corrupt)
        conn = sqlite3.connect(str(path))
        try:
            conn.execute(
                "UPDATE recall_event SET injected = 2, injected_ids = 'not-json' WHERE id = ?",
                (corrupt_id,),
            )
            conn.commit()
        finally:
            conn.close()
        ev2 = _read_event(path, corrupt_id)
        assert ev2.injected == 2 and ev2.injected_ids == []
    finally:
        store.close()


# -- claim 1: end-to-end join closure ---------------------------------------


def test_provider_delivery_join_closure_end_to_end(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = LedgerProvider()
    p.initialize(
        "s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
        agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha",
        resumed=False, message_count=0,
    )
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms，来源 benchmark")
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟预算 40ms，来源压测")
        q = "TPOT 延迟上限 30ms"
        text = p.prefetch(q, session_id="s1")
        assert text.startswith("## ledger recall") and "ref=" in text
        msg = {
            "role": "user", "content": q, "api_content": text + "\n\n" + q, "_row_id": 42,
        }
        p.sync_turn(q, "30ms", session_id="s1", messages=[msg])
        rows = _all_rows(tmp_path / "ledger_obs.db")
        assert len(rows) == 1 and rows[0]["delivered_at"] is not None
        injected = json.loads(rows[0]["injected_ids"])
        assert rows[0]["injected"] == len(injected) >= 1
        ledger_ids = {
            str(r["memory_id"]) for r in store.ledger_rows("s1")
        }
        assert set(injected) == ledger_ids
        assert rows[0]["injected"] == rows[0]["candidates"] - rows[0]["skipped_ledger"]
        # a second sync_turn with the same transcript must not re-stamp or add rows
        p.sync_turn(q, "30ms", session_id="s1", messages=[msg])
        rows2 = _all_rows(tmp_path / "ledger_obs.db")
        assert len(rows2) == 1
        assert rows2[0]["injected_ids"] == rows[0]["injected_ids"]
        assert rows2[0]["delivered_at"] == rows[0]["delivered_at"]
    finally:
        p.shutdown()


def test_zero_injection_path_writes_empty_array(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    try:
        rid = store.insert_event(_event(selected=[]))
        assert store.record_delivery(rid, injected_ids=[]) is True
        row = _row(path, rid)
        assert row["injected"] == 0 and row["injected_ids"] == "[]"
    finally:
        store.close()


def test_obs_recorder_forwards_injected_ids(tmp_path):
    path = tmp_path / "obs.db"
    rec = ObsRecorder(path, enabled=True, now=lambda: NOW)
    try:
        store = rec._store
        rid = store.insert_event(_event())
        assert rec.record_delivery(rid, injected_ids=["m0", "m1"]) is True
        row = _row(path, rid)
        assert row["injected"] == 2 and row["injected_ids"] == '["m0","m1"]'
    finally:
        rec.close()


# -- claim 2: ZH query-side stopwords ---------------------------------------


def test_zh_stopwords_table_closed_class_and_no_engineering_words():
    assert isinstance(retrieval.ZH_STOPWORDS, frozenset)
    for w in ("的", "地", "得", "吗", "呢", "吧", "啊", "呀", "哦", "嘛", "啦", "呗"):
        assert w in retrieval.ZH_STOPWORDS
    leaked = retrieval.ZH_STOPWORDS & FORBIDDEN_ZH
    assert not leaked, f"engineering real words must stay out of ZH_STOPWORDS: {sorted(leaked)}"
    assert {"功能", "特点", "状态"} <= FORBIDDEN_ZH
    # English words / identifiers never enter the table
    assert all(not any(ch.isascii() and ch.isalpha() for ch in w) for w in retrieval.ZH_STOPWORDS)


def test_zh_filter_drops_particles_and_keeps_real_words_jieba(monkeypatch):
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    if retrieval.b4a_tok.load_jieba() is None:
        pytest.skip("jieba not installed in this interpreter")
    _idx, q = retrieval.tokenizers("jieba")
    out = q("怎么删除记忆啊")
    assert "啊" not in out
    assert not (set(out) & retrieval.ZH_STOPWORDS)
    assert "删除" in out and "记忆" in out
    monkeypatch.setenv("LEDGER_ZH_STOPWORDS", "0")
    assert q("怎么删除记忆啊") == retrieval.b4a_tok.query_tokens("怎么删除记忆啊")
    assert "啊" in q("怎么删除记忆啊")


@pytest.mark.parametrize("branch", ["jieba", "bigram"])
def test_zh_filter_never_drops_engineering_words(monkeypatch, branch):
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    if branch == "jieba" and retrieval.b4a_tok.load_jieba() is None:
        pytest.skip("jieba not installed in this interpreter")
    _idx, q = retrieval.tokenizers(branch)
    text = "功能 特点 状态 记忆 删除 预算 索引"
    out = q(text)
    for w in ("功能", "特点", "状态", "记忆", "删除", "预算", "索引"):
        assert w in out


def test_zh_all_stopword_query_falls_back_to_longest(monkeypatch):
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    if retrieval.b4a_tok.load_jieba() is None:
        pytest.skip("jieba not installed in this interpreter")
    _idx, q = retrieval.tokenizers("jieba")
    out = q("的了吗呢")
    assert len(out) == 1 and out[0] in retrieval.ZH_STOPWORDS
    assert q("并且以及") == ["并且"]
    monkeypatch.setenv("LEDGER_ZH_STOPWORDS", "0")
    assert q("的了吗呢") == retrieval.b4a_tok.query_tokens("的了吗呢")
    assert len(q("的了吗呢")) > 1
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    assert q("") == [] and q("   ") == []


def test_zh_filter_empty_input_never_invents_token(monkeypatch):
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    assert retrieval.filter_zh_stopwords([]) == []
    assert retrieval.filter_zh_stopwords(["的", "啊"]) == ["的"]


def test_zh_filter_env_switch_and_parse_matrix(monkeypatch):
    from core.retrieval import ENV_ZH_STOPWORDS, parse_zh_stopwords, zh_stopwords_enabled

    for raw in ("", "1", "true", "YES", "on"):
        assert parse_zh_stopwords(raw) == (True, None), raw
    for raw in ("0", "false", "OFF", "no"):
        assert parse_zh_stopwords(raw) == (False, None), raw
    for raw in ("maybe", "2"):
        enabled, warning = parse_zh_stopwords(raw)
        assert enabled is True and warning and ENV_ZH_STOPWORDS in warning
    monkeypatch.delenv(ENV_ZH_STOPWORDS, raising=False)
    assert zh_stopwords_enabled() is True
    monkeypatch.setenv(ENV_ZH_STOPWORDS, "off")
    assert zh_stopwords_enabled() is False
    monkeypatch.setenv(ENV_ZH_STOPWORDS, "maybe")
    assert zh_stopwords_enabled() is True


def test_zh_stopwords_independent_of_hygiene_switch(monkeypatch):
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    monkeypatch.setenv("LEDGER_HYGIENE", "0")
    assert retrieval.filter_zh_stopwords(["的吗", "功能", "啊"]) == ["的吗", "功能"]
    monkeypatch.delenv("LEDGER_HYGIENE", raising=False)
    monkeypatch.setenv("LEDGER_ZH_STOPWORDS", "0")
    from core import _score_hygiene

    assert _score_hygiene.hygiene_enabled() is True


def test_en_and_index_side_unchanged(monkeypatch):
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    idx, q = retrieval.tokenizers("bigram")
    assert q("the and is it do does can he she are were") == []
    assert q("in on off per log in the error") == ["in", "on", "off", "per", "log", "in", "error"]
    assert idx("The AND Is cache 数据库") == retrieval.b4a_tok.tokenize("The AND Is cache 数据库")
    assert "the" in retrieval.EN_FUNCTION_WORDS
    # EN parsing stays "non-0 means on" (unchanged)
    monkeypatch.setenv("LEDGER_EN_STOPWORDS", "maybe")
    assert retrieval.en_stopwords_enabled() is True


def test_provider_config_warning_for_invalid_zh_env(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("LEDGER_ZH_STOPWORDS", "maybe")
    p = LedgerProvider()
    p.initialize(
        "s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
        agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha",
        resumed=False, message_count=0,
    )
    try:
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert "LEDGER_ZH_STOPWORDS" in (stats.get("config_warning") or "")
    finally:
        p.shutdown()

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger2.db"))
    monkeypatch.delenv("LEDGER_ZH_STOPWORDS", raising=False)
    p2 = LedgerProvider()
    p2.initialize(
        "s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
        agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha",
        resumed=False, message_count=0,
    )
    try:
        stats = json.loads(p2.handle_tool_call("memory_stats", {}))
        assert stats.get("config_warning") is None
    finally:
        p2.shutdown()


# -- defect 1 / defect 2 helpers are exercised in test_obs_v2 / test_paths --
