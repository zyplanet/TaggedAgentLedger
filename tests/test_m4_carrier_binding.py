"""Ruling 10 carrier binding: host message dicts (_row_id + api_content) -> anchor."""

from __future__ import annotations

import pytest

pytest.importorskip("agent.memory_provider")

from adapter.provider import LedgerProvider, message_row_id, message_text  # noqa: E402


def _init(provider: LedgerProvider):
    provider.initialize(
        "s1",
        hermes_home="C:/scratch/profiles/dev",
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes", cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )


@pytest.fixture
def provider(tmp_path):
    p = LedgerProvider()
    yield p
    p.shutdown()


def _seed_and_inject(provider: LedgerProvider, query: str = "TPOT 延迟上限"):
    store = provider._store
    assert store is not None
    mem = store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms，来源 benchmark")
    text = provider.prefetch(query, session_id="s1")
    assert "TPOT 延迟上限" in text and text.startswith("## ledger recall")
    return mem, text


def test_message_helpers():
    assert message_text({"content": "a", "api_content": "b"}) == "b"
    assert message_text({"content": "a"}) == "a"
    assert message_text({"content": [{"type": "text", "text": "x"}, {"type": "image"}]}) == "x"
    assert message_row_id({"_row_id": 42}) == "42"
    assert message_row_id({"id": "17"}) == "17"
    assert message_row_id({"_row_id": True}) is None
    assert message_row_id({"id": "msg-abc"}) is None
    assert message_row_id({}) is None


def test_sync_turn_messages_bind_carrier_and_compression_uses_carry_text(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem, text = _seed_and_inject(provider)
    assert store.ledger_rows("s1")[0]["carrier_message_id"] is None  # not anchored yet

    user_msg = {
        "role": "user",
        "content": "TPOT 延迟上限",
        "api_content": text + "\n\nTPOT 延迟上限",
        "_row_id": 42,
        "_DB_PERSISTED_MARKER": True,
    }
    provider.sync_turn("TPOT 延迟上限", "30ms", session_id="s1", messages=[user_msg])
    row = store.ledger_rows("s1")[0]
    assert row["memory_id"] == mem.id and row["carrier_message_id"] == "42"
    assert row["carrier_line"] and row["carrier_line"].startswith("- ")
    assert provider._pending_anchor == {}

    # carrier alive -> carry text (no re-injection, ledger untouched)
    carry = provider.on_pre_compress(
        [user_msg, {"role": "assistant", "content": "30ms", "_row_id": 43}]
    )
    assert carry.startswith("## ledger carry (pre-compression)")
    assert row["carrier_line"] in carry and f"(ledger:{mem.id} v1)" in carry
    assert store.ledger_rows("s1")[0]["carrier_message_id"] == "42"

    # carrier gone after compaction -> reconciled on the next sync_turn carrying
    # the compression summary: released (row kept, released_at set), claimable again
    summary = {"role": "user", "content": "摘要：之前对话已折叠", "_compressed_summary": True,
               "_row_id": 90}
    provider.sync_turn("继续", "好", session_id="s1", messages=[summary])
    assert store.ledger_rows("s1") == []  # out of the active set
    rel = store.ledger_rows("s1", include_released=True)
    assert len(rel) == 1 and rel[0]["released_at"] is not None
    assert rel[0]["carrier_message_id"] is None  # release clears the carrier
    assert provider._reconcile_stats["gone_n"] == 1
    assert provider._reconcile_stats["released_n"] == 1
    # released row no longer blocks a claim -> next prefetch re-injects
    assert "TPOT 延迟上限 30ms" in provider.prefetch("TPOT 延迟上限", session_id="s1")
    assert store.ledger_rows("s1")[0]["released_at"] is None  # active again

def test_on_pre_compress_transcript_anchors_pending_then_checks_visibility(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem, text = _seed_and_inject(provider)
    user_msg = {"role": "user", "content": "q", "api_content": f"{text}\n\nq", "_row_id": 77}
    # sync_turn was not called with messages; the compression transcript carries it
    carry = provider.on_pre_compress([user_msg])  # anchored and alive -> carry text only
    row = store.ledger_rows("s1")[0]
    assert row["carrier_message_id"] == "77"
    assert carry.startswith("## ledger carry (pre-compression)")
    assert row["carrier_line"] in carry
    # a later transcript without that row: on_pre_compress still never injects or releases
    carry2 = provider.on_pre_compress([{"role": "user", "_row_id": 78, "content": "别的"}])
    assert carry2.startswith("## ledger carry") and "ledger recall" not in carry2
    assert store.ledger_rows("s1")[0]["carrier_message_id"] == "77"
    # the reconcile settles it once the host syncs with the compression summary
    summary = {"role": "user", "content": "摘要", "_compressed_summary": True, "_row_id": 79}
    provider.sync_turn("q", "a", session_id="s1", messages=[summary])
    assert store.ledger_rows("s1") == []
    assert "TPOT 延迟上限 30ms" in provider.prefetch("TPOT 延迟上限", session_id="s1")

def test_marker_without_row_id_stays_unanchored(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem, text = _seed_and_inject(provider)
    untyped = {"role": "user", "content": "q", "api_content": f"{text}\n\nq"}  # no _row_id
    provider.sync_turn("q", "a", session_id="s1", messages=[untyped])
    assert store.ledger_rows("s1")[0]["carrier_message_id"] is None
    assert "s1" in provider._pending_anchor
    # no carrier -> on_pre_compress must not guess (no re-injection, no crash)
    assert provider.on_pre_compress([untyped]) == ""
    assert store.ledger_rows("s1")[0]["carrier_message_id"] is None

    # once a stamped dict arrives the pending anchor binds
    stamped = dict(untyped, _row_id=91)
    provider.sync_turn("q2", "a2", session_id="s1", messages=[untyped, stamped])
    assert store.ledger_rows("s1")[0]["carrier_message_id"] == "91"
    assert "s1" not in provider._pending_anchor
    # now lost carrier triggers exactly one re-injection
    assert "TPOT 延迟上限 30ms" in provider.on_pre_compress([{"role": "user", "_row_id": 5}])


def test_unrelated_messages_do_not_anchor(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    _seed_and_inject(provider)
    other = {"role": "user", "content": "别的问题", "api_content": "别的问题", "_row_id": 12}
    provider.sync_turn("别的问题", "答案", session_id="s1", messages=[other])
    assert store.ledger_rows("s1")[0]["carrier_message_id"] is None
    assert "s1" in provider._pending_anchor


def test_compressed_summary_message_does_not_keep_carrier_alive(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem, _text = _seed_and_inject(provider)
    carrier = {"role": "user", "content": "q", "api_content": "q", "_row_id": 42}
    provider.anchor_carrier([], "42")  # no-op helper check
    ids = list(store.ledger_versions("s1"))
    provider.anchor_carrier(ids, "42")
    row = store.ledger_rows("s1")[0]
    assert row["carrier_message_id"] == "42"
    carrier_line = row["carrier_line"]
    assert carrier_line
    # same row id but marked compressed -> not alive; when its carrier_line is in
    # the summary text it is classified "carried" and released (re-claimable)
    summary = {"role": "user", "content": f"折叠摘要：\n{carrier_line}",
               "_compressed_summary": True, "_row_id": 42}
    provider.on_pre_compress([summary])
    assert store.ledger_rows("s1")[0]["carrier_message_id"] == "42"  # untouched here
    provider.sync_turn("q2", "a2", session_id="s1", messages=[summary])
    assert store.ledger_rows("s1") == []
    assert provider._reconcile_stats["carried_n"] == 1
    assert provider._reconcile_stats["released_n"] == 1

def _two_batches(provider: LedgerProvider):
    """Two injected batches of the same size in one session, distinct ids/text."""
    store = provider._store
    assert store is not None
    a1 = store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms 基准口径")
    a2 = store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 40ms 压测口径")
    text1 = provider.prefetch("TPOT 延迟上限", session_id="s1")
    b1 = store.add(kind="fact", tags=["project:alpha"], text="Redis 缓存淘汰策略 allkeys-lru")
    b2 = store.add(kind="fact", tags=["project:alpha"], text="Redis 缓存淘汰策略 volatile-ttl")
    text2 = provider.prefetch("Redis 缓存淘汰策略", session_id="s1")
    assert text1 and text2
    return (a1, a2), text1, (b1, b2), text2


def _ref_of(text: str) -> str:
    head = text.split("\n", 1)[0]
    assert "ref=" in head, head
    return head.split("ref=", 1)[1].rstrip(")")


def test_two_batches_same_count_get_distinct_refs(provider):
    _init(provider)
    _, text1, _, text2 = _two_batches(provider)
    h1, h2 = text1.split("\n", 1)[0], text2.split("\n", 1)[0]
    assert "count=2" in h1 and "count=2" in h2
    assert _ref_of(text1) != _ref_of(text2)
    assert h1 != h2


def test_old_message_does_not_swallow_new_batch(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    (a1, a2), text1, (b1, b2), text2 = _two_batches(provider)
    msg_old = {"role": "user", "content": "TPOT 延迟上限",
               "api_content": f"{text1}\n\nTPOT 延迟上限", "_row_id": 100}
    msg_new = {"role": "user", "content": "Redis 缓存淘汰策略",
               "api_content": f"{text2}\n\nRedis 缓存淘汰策略", "_row_id": 200}

    # only the OLD message is present: it binds batch 1, batch 2 stays pending
    carry = provider.on_pre_compress([msg_old])
    assert carry.startswith("## ledger carry (pre-compression)")
    ledger = store.ledger_versions("s1")
    assert set(ledger) == {a1.id, a2.id, b1.id, b2.id}
    carriers = {r["memory_id"]: r["carrier_message_id"] for r in store.ledger_rows("s1")}
    assert carriers[a1.id] == "100" and carriers[a2.id] == "100"
    assert carriers[b1.id] is None and carriers[b2.id] is None

    # transcript with both messages: batch 2 must bind to its OWN message (200), not 100
    provider.sync_turn("Redis 缓存淘汰策略", "lru", session_id="s1",
                       messages=[msg_old, msg_new])
    carriers = {r["memory_id"]: r["carrier_message_id"] for r in store.ledger_rows("s1")}
    assert carriers[b1.id] == "200" and carriers[b2.id] == "200"
    assert carriers[a1.id] == "100" and carriers[a2.id] == "100"

def test_both_batches_pending_bind_to_their_own_messages(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    (a1, _a2), text1, (b1, _b2), text2 = _two_batches(provider)
    msg_old = {"role": "user", "content": "q1", "api_content": f"{text1}\n\nq1", "_row_id": 11}
    msg_new = {"role": "user", "content": "q2", "api_content": f"{text2}\n\nq2", "_row_id": 22}
    # one call sees both pending batches and the whole transcript
    provider.sync_turn("q2", "a2", session_id="s1", messages=[msg_old, msg_new])
    carriers = {r["memory_id"]: r["carrier_message_id"] for r in store.ledger_rows("s1")}
    assert carriers[a1.id] == "11" and carriers[b1.id] == "22"
    assert "s1" not in provider._pending_anchor


def test_ref_seen_without_row_id_stays_pending(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    _seed_and_inject(provider)
    pending_text = provider._pending_anchor["s1"][0]
    token = pending_text["ref"]
    stamped = {"role": "user", "content": "q", "api_content": f"## ledger recall (session=s1, count=1, ref={token})\n\nq"}
    provider.sync_turn("q", "a", session_id="s1", messages=[stamped])
    assert store.ledger_rows("s1")[0]["carrier_message_id"] is None
    assert "s1" in provider._pending_anchor
    provider.sync_turn("q", "a", session_id="s1", messages=[dict(stamped, _row_id=55)])
    assert store.ledger_rows("s1")[0]["carrier_message_id"] == "55"


def test_pending_queue_caps_at_eight_and_stats_are_reported(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    for i in range(10):
        store.add(kind="fact", tags=["project:alpha"], text=f"主题词{i} 唯一记录 内容{i}")
        provider.prefetch(f"主题词{i} 唯一记录", session_id="s1")
    assert len(provider._pending_anchor["s1"]) == 8
    snap = provider._anchor_snapshot()
    assert snap["batches"] == 10 and snap["rows"] == 10
    assert snap["anchored_batches"] == 0 and snap["pending_batches"] == 8
    import json
    stats = json.loads(provider.handle_tool_call("memory_stats", {}))
    for key in ("batches", "anchored_batches", "rows", "anchored_rows",
                "pending_batches", "pending_rows", "all_pending_batches"):
        assert key in stats["anchor"], key
