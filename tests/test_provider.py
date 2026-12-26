"""Adapter tests: provider contract, gates, ledger interplay, tools.

Runs against the local Hermes source tree (``HERMES_AGENT_DIR``, default
``the local Hermes Agent source tree (`HERMES_AGENT_DIR`)``) for the
``MemoryProvider`` ABC only — no Hermes manager needed here.
"""

from __future__ import annotations

import json
import threading

import pytest

pytest.importorskip("agent.memory_provider")

from adapter.provider import LedgerProvider  # noqa: E402
from core.store import LedgerStore  # noqa: E402


def _init(provider: LedgerProvider, **overrides):
    kwargs = {
        "hermes_home": str(overrides.pop("hermes_home", "C:/scratch/profiles/dev")),
        "platform": "cli",
        "agent_context": "primary",
        "agent_workspace": "hermes",
        "cwd": "C:/work/alpha",
        "resumed": False,
        "message_count": 0,
    }
    kwargs.update(overrides)
    provider.initialize("s1", **kwargs)
    return provider


@pytest.fixture
def provider(tmp_path):
    p = LedgerProvider()
    yield p
    p.shutdown()


def _store_rows(provider: LedgerProvider):
    assert provider._store is not None
    return provider._store.conn.execute("SELECT * FROM memories ORDER BY rowid").fetchall()


# -- identity / contract -----------------------------------------------------


def test_contract_basics_before_initialize(db_path):
    p = LedgerProvider()
    assert p.name == "ledger"
    assert p.is_available() is True
    assert p.unavailable_reason() == ""
    assert p.system_prompt_block() == ""
    assert p.recall_status() is None
    assert p.backup_paths() == [str(db_path)]
    schemas = p.get_tool_schemas()
    names = {s["name"] for s in schemas}
    assert names == {
        "memory_search",
        "memory_add",
        "memory_supersede",
        "memory_delete",
        "memory_restore",
        "memory_duplicates",
        "memory_decay",
        "memory_stats",
    }
    add_schema = next(s for s in schemas if s["name"] == "memory_add")
    assert set(add_schema["parameters"]["required"]) == {"kind", "tags", "text"}


def test_initialize_stores_kwargs(provider):
    _init(provider, agent_context="subagent", hermes_home="C:/scratch/profiles/work")
    assert provider._agent_context == "subagent"
    assert provider._profile == "work"
    assert provider._project == "alpha"
    assert provider._platform == "cli"
    assert provider._hermes_home == "C:/scratch/profiles/work"
    assert provider._store is not None


# -- capture: gate / dedupe --------------------------------------------------


def test_sync_turn_writes_verbatim_turn_with_tags(provider):
    _init(provider)
    provider.sync_turn("TPOT 延迟上限是多少？", "30ms，来源 benchmark", session_id="s1")
    rows = _store_rows(provider)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "raw_turn" and row["source"] == "turn"
    assert "TPOT 延迟上限是多少？" in row["text"] and "30ms，来源 benchmark" in row["text"]
    tags = row["tags"].split()
    assert {"project:alpha", "profile:dev", "session:s1"} <= set(tags)
    assert any(t.startswith("topic:") for t in tags)


@pytest.mark.parametrize("ctx", ["cron", "subagent", "flush"])
def test_non_primary_agent_context_writes_nothing(provider, ctx):
    _init(provider, agent_context=ctx)
    provider.sync_turn("问题", "回答", session_id="s1")
    assert _store_rows(provider) == []
    # the gate must be a stored value, not a missing attribute
    assert provider._agent_context == ctx


def test_resumed_dedupe_only_inside_prefix_window(provider):
    # message_count=4 -> window = ceil(4/2) = 2 sync_turn calls
    _init(provider, resumed=True, message_count=4)
    for _ in range(4):
        provider.sync_turn("继续", "好的", session_id="s1")
    assert len(_store_rows(provider)) == 3  # 1st write, 2nd deduped, 3rd+4th are real turns


def test_resumed_legacy_without_message_count_dedupes_whole_session(provider):
    _init(provider, resumed=True, message_count=None)
    for _ in range(3):
        provider.sync_turn("继续", "好的", session_id="s1")
    assert len(_store_rows(provider)) == 1


def test_new_session_short_confirmations_are_never_swallowed(provider):
    _init(provider, resumed=False, message_count=0)
    provider.sync_turn("继续", "ok", session_id="s2")
    provider.sync_turn("继续", "ok", session_id="s2")
    assert len(_store_rows(provider)) == 2


def test_resumed_dedupe_checks_store_across_restart(db_path):
    p1 = LedgerProvider()
    _init(p1, hermes_home="C:/scratch/profiles/dev", resumed=False)
    p1.sync_turn("重启前的问题", "重启前的回答", session_id="s1")
    p1.shutdown()

    p2 = LedgerProvider()
    _init(p2, resumed=True, message_count=2)  # window = 1 call
    p2.sync_turn("重启前的问题", "重启前的回答", session_id="s1")
    assert len(_store_rows(p2)) == 1  # replayed turn deduped against the store
    p2.shutdown()


# -- prefetch / ledger -------------------------------------------------------


def test_prefetch_injects_then_goes_5_0_0(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    for i in range(5):
        store.add(kind="fact", tags=["project:alpha", f"topic:t{i}"], text=f"TPOT 延迟上限 条目 {i} 30ms")
    q = "TPOT 延迟上限"
    provider.queue_prefetch(q, session_id="s1")
    first = provider.prefetch(q, session_id="s1")
    assert "TPOT 延迟上限" in first and "ledger recall" in first
    status1 = provider.recall_status()
    assert status1 is not None and status1.provider_label == "ledger" and status1.count == 5
    second = provider.prefetch(q, session_id="s1")
    assert second == ""
    assert provider.recall_status().count == 0
    third = provider.prefetch(q, session_id="s1")
    assert third == "" and provider.recall_status().count == 0
    # a different session still gets the memories
    provider.initialize("s9", hermes_home="C:/scratch/profiles/dev", platform="cli",
                        agent_context="primary", agent_workspace="C:/work/alpha")
    again = provider.prefetch(q, session_id="s9")
    assert "TPOT" in again


def test_supersede_reinjects_replacement_content(provider):
    _init(provider)
    store = provider._store
    old = store.add(kind="decision", tags=["project:alpha"], text="主库用 MySQL 8 存储")
    q = "主库 存储"
    first = provider.prefetch(q, session_id="s1")
    assert "MySQL" in first
    assert provider.prefetch(q, session_id="s1") == ""

    new = store.add(kind="decision", tags=["project:alpha"], text="存储换成 PostgreSQL 16")
    from core import lifecycle

    lifecycle.supersede(store, old.id, new.id)
    again = provider.prefetch(q, session_id="s1")
    assert "PostgreSQL" in again and "MySQL" not in again
    assert provider.recall_status().count == 1


def test_prefetch_is_fast_on_empty_query_and_never_raises(provider):
    _init(provider)
    assert provider.prefetch("", session_id="s1") == ""
    assert provider.prefetch("   ", session_id="s1") == ""
    assert provider.recall_status().count == 0


def test_prefetch_and_sync_from_background_threads(provider):
    _init(provider)
    errors: list[BaseException] = []

    def worker():
        try:
            provider.sync_turn("线程里的问题 TPOT", "线程里的回答 30ms", session_id="s1")
            provider.queue_prefetch("TPOT", session_id="s1")
            provider.prefetch("TPOT", session_id="s1")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert not errors, errors
    assert len(_store_rows(provider)) == 1


# -- tools -------------------------------------------------------------------


def _call(provider: LedgerProvider, name: str, args: dict | None = None):
    raw = provider.handle_tool_call(name, args or {}, hermes_home="C:/scratch/profiles/dev")
    assert isinstance(raw, str)
    return json.loads(raw)


def test_last_recall_items_expose_coverage_and_missing_terms(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms 用 WAL")
    store.add(kind="fact", tags=["project:alpha"], text="日志级别默认 INFO")
    text = provider.prefetch("TPOT 延迟上限 不存在的词zzz", session_id="s1")
    assert text
    stats = _call(provider, "memory_stats", {})
    items = stats["last_recall"]["items"]
    assert stats["last_recall"]["count"] == len(items) >= 1
    for item in items:
        for key in ("memory_id", "version", "tier", "score", "coverage", "missing_terms"):
            assert key in item, key
        assert 0.0 <= item["coverage"] <= 1.0
    assert any("zzz" in term for item in items for term in item["missing_terms"])
    assert {item["memory_id"] for item in items} == set(stats["last_recall"]["injected_ids"])
    assert items[0]["tier"] in ("session", "project", "profile", "global")


def test_tools_end_to_end(provider):
    _init(provider)
    bad = _call(provider, "memory_add", {"text": "没有 kind 和 tags"})
    assert "error" in bad

    added = _call(provider, "memory_add", {
        "kind": "decision", "tags": ["project:alpha", "topic:quant"], "text": "采用 int8 量化"
    })
    assert added["ok"] is True
    mid = added["memory_id"]

    found = _call(provider, "memory_search", {"query": "int8 量化"})
    assert found["count"] == 1 and found["results"][0]["memory_id"] == mid
    # project scope is a hard filter
    assert _call(provider, "memory_search", {"query": "int8 量化", "project": "other"})["count"] == 0
    assert _call(provider, "memory_search", {"query": "int8 量化", "tiers": True})["count"] == 1

    added2 = _call(provider, "memory_add", {
        "kind": "decision", "tags": ["project:alpha"], "text": "改用 fp8 量化"
    })
    sup = _call(provider, "memory_supersede", {"old_id": mid, "new_id": added2["memory_id"]})
    assert sup == {"ok": True, "changed": True}
    hit = _call(provider, "memory_search", {"query": "int8 量化"})
    assert hit["results"][0]["memory_id"] == added2["memory_id"]

    deleted = _call(provider, "memory_delete", {"memory_id": added2["memory_id"]})
    assert deleted["ok"] is True
    restored = _call(provider, "memory_restore", {"memory_id": added2["memory_id"]})
    assert restored["restored"] == 1

    dup = _call(provider, "memory_duplicates", {})
    assert dup["count"] == 0
    decay = _call(provider, "memory_decay", {})
    assert decay["decay"]["dry_run"] is True and decay["prune"]["dry_run"] is True

    provider.prefetch("fp8 量化", session_id="s1")
    stats = _call(provider, "memory_stats", {})
    for key in ("db_path", "memories", "by_kind", "superseded", "graveyard", "ledger_rows",
                "watermarks", "db_bytes", "tokenizer", "hygiene", "last_recall", "session_id",
                "profile", "project", "agent_context"):
        assert key in stats, key
    assert stats["last_recall"]["count"] >= 1


def test_unknown_tool_returns_error_json(provider):
    _init(provider)
    out = _call(provider, "nope", {})
    assert "error" in out


# -- memory tool mirror ------------------------------------------------------


def test_on_memory_write_mirrors_add_replace_remove(provider):
    _init(provider)
    provider.on_memory_write("add", "memory", "用户偏好：回复用中文", {"session_id": "s1"})
    rows = _store_rows(provider)
    assert len(rows) == 1
    assert rows[0]["source"] == "memory_mirror"
    assert {"profile:dev", "scope:builtin", "target:memory"} <= set(rows[0]["tags"].split())

    provider.on_memory_write(
        "replace", "memory", "用户偏好：回复用中文且简洁",
        {"previous_content": "用户偏好：回复用中文"},
    )
    rows = _store_rows(provider)
    assert len(rows) == 2
    old = next(r for r in rows if r["source"] == "memory_mirror" and "且简洁" not in r["text"])
    assert old["superseded_by"] is not None

    provider.on_memory_write(
        "remove", "memory", "", {"previous_content": "用户偏好：回复用中文且简洁"}
    )
    assert _call(provider, "memory_stats", {})["graveyard"] == 1


# -- compression / session / shutdown ---------------------------------------


def test_on_pre_compress_reinjects_only_unanchored_or_lost_carrier(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem = store.add(kind="fact", tags=["project:alpha"], text="压缩前必须记住的口径 30ms")
    provider.prefetch("压缩前口径", session_id="s1")
    ids = list(store.ledger_versions("s1"))
    assert mem.id in ids
    # carrier not anchored yet -> on_pre_compress has no anchored row -> no carry text
    assert provider.on_pre_compress([{"id": "msg-1", "_row_id": 1}]) == ""
    # anchor to row 9 (being compressed away): carry text only, ledger untouched
    assert provider.anchor_carrier([mem.id], "9") == 1
    carry = provider.on_pre_compress([{"id": "msg-1", "_row_id": 1}])
    assert carry.startswith("## ledger carry (pre-compression)")
    assert "压缩前必须记住的口径" in carry and "restored after compression" not in carry
    row = store.ledger_rows("s1")[0]
    assert row["carrier_message_id"] == "9" and row["released_at"] is None
    # carrier alive -> carry text again, still active, never re-injected
    carry2 = provider.on_pre_compress([{"id": "9", "_row_id": 10, "role": "user"}])
    assert carry2.startswith("## ledger carry") and store.ledger_rows("s1")[0]["released_at"] is None
    # compaction with a summary (carrier gone, carrier_line absent) -> released
    summary = {"role": "user", "content": "摘要", "_compressed_summary": True, "_row_id": 11}
    provider.sync_turn("q", "a", session_id="s1", messages=[summary])
    assert store.ledger_rows("s1") == []
    assert provider._reconcile_stats["gone_n"] == 1 and provider._reconcile_stats["released_n"] == 1
    # released row is claimable again: next prefetch re-injects it
    assert "压缩前必须记住的口径" in provider.prefetch("压缩前口径", session_id="s1")

def test_on_pre_compress_superseded_row_injects_current_replacement(provider):
    """C2: hierarchy of lost rows is settled by reconcile; a superseded row is
    released and the next prefetch claims the CURRENT replacement."""
    _init(provider)
    store = provider._store
    assert store is not None
    from core import lifecycle

    old = store.add(kind="fact", tags=["project:alpha"], text="主库使用 MySQL 8，端口 3306")
    provider.prefetch("主库 使用 端口", session_id="s1")
    provider.anchor_carrier([old.id], "7")
    new = store.add(kind="fact", tags=["project:alpha"], text="主库改用 PostgreSQL 16，端口 5432")
    lifecycle.supersede(store, old.id, new.id)

    # on_pre_compress is carry-only: no injection, ledger untouched
    carry = provider.on_pre_compress([{"id": "unrelated", "_row_id": 8}])
    assert carry.startswith("## ledger carry (pre-compression)")
    assert "PostgreSQL" not in carry and "MySQL" in carry
    assert store.ledger_rows("s1")[0]["released_at"] is None
    # reconcile (summary in the synced transcript) releases the lost old row
    summary = {"role": "user", "content": "摘要", "_compressed_summary": True, "_row_id": 9}
    provider.sync_turn("主库 使用 端口", "好", session_id="s1", messages=[summary])
    assert store.ledger_rows("s1") == []
    # the replacement resolves through resolve_current and is claimed on prefetch
    text = provider.prefetch("主库 使用 端口", session_id="s1")
    assert "PostgreSQL" in text and "MySQL" not in text
    assert store.ledger_versions("s1").get(new.id) == store.get(new.id).version
    # second prefetch must not repeat the replacement
    assert provider.prefetch("主库 使用 端口", session_id="s1") == ""

def test_ruling_14_old_carrier_never_suppresses_the_replacement(provider):
    """An alive old carrier proves the OLD text is visible, not the replacement."""
    _init(provider)
    store = provider._store
    assert store is not None
    from core import lifecycle

    old = store.add(kind="fact", tags=["project:alpha"], text="主库使用 MySQL 8，端口 3306")
    provider.prefetch("主库 使用 端口", session_id="s1")
    provider.anchor_carrier([old.id], "car-alive")
    new = store.add(kind="fact", tags=["project:alpha"], text="主库改用 PostgreSQL 16，端口 5432")
    lifecycle.supersede(store, old.id, new.id)
    # carrier alive -> carry text only (no re-injection, ledger untouched)
    carry = provider.on_pre_compress([{"id": "car-alive"}])
    assert carry.startswith("## ledger carry (pre-compression)")
    assert store.ledger_rows("s1")[0]["released_at"] is None
    # but the next prefetch must still deliver the replacement (new id/version = unseen)
    text = provider.prefetch("主库 使用 端口", session_id="s1")
    assert "PostgreSQL" in text and "MySQL" not in text


def test_on_session_switch_rebinds_and_reset_flushes(provider):
    _init(provider)
    provider.sync_turn("第一轮", "答一", session_id="s1")
    provider.on_session_switch("s2", reset=True)
    assert provider._session_id == "s2"
    assert provider._resumed is False and provider._sync_calls == 0
    provider.sync_turn("第二轮", "答二", session_id="s2")
    rows = _store_rows(provider)
    assert len(rows) == 2
    assert "session:s2" in rows[1]["tags"].split()


def test_shutdown_is_idempotent_and_durable(provider):
    _init(provider)
    provider.sync_turn("持久化的问题", "持久化的回答", session_id="s1")
    provider.shutdown()
    provider.shutdown()  # idempotent
    assert provider.recall_status() is None

    p2 = LedgerProvider()
    _init(p2)
    res = p2.handle_tool_call("memory_search", {"query": "持久化的问题", "project": "*"})
    payload = json.loads(res)
    assert payload["count"] == 1
    p2.shutdown()


def test_on_session_end_prunes_old_ledger_rows(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem = store.add(kind="fact", tags=["project:alpha"], text="过期台账")
    from datetime import UTC, datetime, timedelta

    store.record_injections("s1", [(mem.id, 1, "m")], at=datetime.now(UTC) - timedelta(days=30))
    provider.on_session_end([])
    assert store.ledger_rows("s1") == []


def test_resumed_window_uses_floor_not_ceil_ruling_d11(provider):
    """D11/P0-1: message_count=3 -> window 1 sync call; the 2nd identical turn MUST be written."""
    _init(provider, resumed=True, message_count=3)
    provider.sync_turn("继续", "好的", session_id="s1")   # call 1: inside window, dup of store? first time -> writes
    provider.sync_turn("继续", "好的", session_id="s1")   # call 2: outside window -> must write
    assert len(_store_rows(provider)) == 2


def test_resumed_window_odd_and_even_boundaries(provider):
    _init(provider, resumed=True, message_count=2)  # window = 1
    provider.sync_turn("a", "b", session_id="s1")
    provider.sync_turn("a", "b", session_id="s1")
    assert len(_store_rows(provider)) == 2

    provider.on_session_switch("s2", reset=True)
    _init(provider, resumed=True, message_count=5)  # window = 2
    for _ in range(3):
        provider.sync_turn("继续", "ok", session_id="s3")
    # call 1 writes, call 2 deduped (dup in window), call 3 writes (outside window)
    rows = [r for r in _store_rows(provider) if "session:s3" in r["tags"].split()]
    assert len(rows) == 2
