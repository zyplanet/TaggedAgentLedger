"""Injection ledger (session + content_version) and archive watermark."""

from datetime import UTC, datetime, timedelta


def test_incremental_injection_5_then_0_then_0(store):
    ids = [store.add(kind="fact", tags=["project:p"], text=f"TPOT 预算 条目 {i}").id for i in range(5)]
    first = [(i, 1) for i in ids]
    unseen = store.unseen("s1", first)
    assert len(unseen) == 5
    store.record_injections("s1", [(mid, ver, f"msg-{n}") for n, (mid, ver) in enumerate(unseen)])
    assert store.unseen("s1", first) == []
    # second and later turns: nothing new -> caller returns ""
    assert store.unseen("s1", first) == []


def test_superseded_content_version_is_reinjected(store):
    from core import lifecycle

    old = store.add(kind="decision", tags=["project:p"], text="主库用 MySQL 8")
    store.record_injections("s1", [(old.id, 1, "m1")])
    assert store.unseen("s1", [(old.id, 1)]) == []

    new = store.add(kind="decision", tags=["project:p"], text="存储换成 PostgreSQL 16")
    lifecycle.supersede(store, old.id, new.id)
    assert store.get(new.id).version == 2
    # the current row (new id) was never injected -> it is unseen
    assert store.unseen("s1", [(new.id, store.get(new.id).version)]) == [
        (new.id, store.get(new.id).version)
    ]
    # even if new had been injected at v1, the version bump makes it unseen again
    store.record_injections("s1", [(new.id, 1, "m1")])
    assert store.unseen("s1", [(new.id, 2)]) == [(new.id, 2)]


def test_ledger_is_per_session(store):
    m = store.add(kind="fact", tags=["project:p"], text="共享事实 TPOT")
    store.record_injections("s1", [(m.id, 1, "m1")])
    assert store.unseen("s2", [(m.id, 1)]) == [(m.id, 1)]
    assert len(store.ledger_rows("s1")) == 1 and len(store.ledger_rows("s2")) == 0


def test_ledger_carrier_roundtrip_and_clear_and_prune(store):
    m = store.add(kind="fact", tags=["project:p"], text="carrier 用例")
    store.record_injections("s1", [(m.id, 1, "msg-42")])
    row = store.ledger_rows("s1")[0]
    assert row["carrier_message_id"] == "msg-42" and row["content_version"] == 1

    now = datetime.now(UTC)
    store.record_injections("s1", [(m.id, 1, "msg-42")], at=now - timedelta(days=30))
    assert store.prune_ledger(days=7, now=now) == 1
    assert store.ledger_rows() == []

    store.record_injections("s1", [(m.id, 1, None)])
    assert store.clear_ledger("s1") == 1
    assert store.ledger_versions("s1") == {}


def test_watermark_is_monotonic_and_keyed_by_profile_and_session(store):
    assert store.watermark("dev", "s1") == 0
    assert store.set_watermark("dev", "s1", 10) is True
    assert store.watermark("dev", "s1") == 10
    # lower rowid never moves the watermark back
    assert store.set_watermark("dev", "s1", 7) is False
    assert store.watermark("dev", "s1") == 10
    assert store.set_watermark("dev", "s1", 10) is False
    assert store.set_watermark("dev", "s1", 11) is True
    # same session id in another profile is a different watermark
    assert store.watermark("other", "s1") == 0
    assert store.set_watermark("other", "s1", 3) is True
    assert store.watermark("other", "s1") == 3
    assert store.watermark("dev", "s1") == 11
    assert len(store.watermarks()) == 2
