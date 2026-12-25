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


def test_sync_turn_messages_bind_carrier_and_compression_reuses_it(provider):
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
    assert provider._pending_anchor == {}

    # carrier alive -> no re-injection
    assert provider.on_pre_compress([user_msg, {"role": "assistant", "content": "30ms", "_row_id": 43}]) == ""
    # carrier gone -> re-inject once
    restored = provider.on_pre_compress([{"role": "assistant", "content": "30ms", "_row_id": 99}])
    assert "TPOT 延迟上限 30ms" in restored
    assert provider.on_pre_compress([{"role": "assistant", "content": "30ms", "_row_id": 99}]) == ""


def test_on_pre_compress_transcript_anchors_pending_then_checks_visibility(provider):
    _init(provider)
    store = provider._store
    assert store is not None
    mem, text = _seed_and_inject(provider)
    user_msg = {"role": "user", "content": "q", "api_content": f"{text}\n\nq", "_row_id": 77}
    # sync_turn was not called with messages; the compression transcript carries it
    assert provider.on_pre_compress([user_msg]) == ""  # anchored and alive -> nothing to redo
    row = store.ledger_rows("s1")[0]
    assert row["carrier_message_id"] == "77"
    # and a later transcript without that row re-injects
    assert "TPOT 延迟上限 30ms" in provider.on_pre_compress([{"role": "user", "_row_id": 78}])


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
    _seed_and_inject(provider)
    carrier = {"role": "user", "content": "q", "api_content": "q", "_row_id": 42}
    provider.anchor_carrier([], "42")  # no-op helper check
    ids = list(store.ledger_versions("s1"))
    provider.anchor_carrier(ids, "42")
    assert store.ledger_rows("s1")[0]["carrier_message_id"] == "42"
    # same row id but marked compressed -> counts as gone
    compressed = dict(carrier, _compressed_summary=True)
    assert "TPOT 延迟上限 30ms" in provider.on_pre_compress([compressed])


# -- one-shot batch ref: two batches in one session must never cross-anchor ---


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
    assert provider.on_pre_compress([msg_old]) == ""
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
