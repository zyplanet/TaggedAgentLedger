"""P1-2 atomic claim_injections + D8 compression ledger migration."""

from __future__ import annotations

import json
import threading

import pytest

from adapter.provider import LedgerProvider
from core.store import LedgerStore


@pytest.fixture
def store(tmp_path):
    s = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    yield s
    s.close()


# -- P1-2 claim_injections ---------------------------------------------------


def test_claim_injections_atomic_and_version_aware(store):
    a = store.add(kind="fact", tags=["project:p"], text="甲 事实")
    b = store.add(kind="fact", tags=["project:p"], text="乙 事实")

    first = store.claim_injections("s1", [(a.id, 1), (b.id, 1), (a.id, 1)])
    assert [c[0] for c in first] == [a.id, b.id]  # duplicate candidate collapsed
    assert store.claim_injections("s1", [(a.id, 1), (b.id, 1)]) == []

    # a version bump (supersede) makes the row claimable again
    from core import lifecycle

    c = store.add(kind="fact", tags=["project:p"], text="丙 事实")
    lifecycle.supersede(store, b.id, c.id)
    claimed = store.claim_injections("s1", [(c.id, store.get(c.id).version)])
    assert [x[0] for x in claimed] == [c.id]
    assert len(store.ledger_rows("s1")) == 3


def test_claim_injections_concurrent_threads_disjoint(store):
    rows = [store.add(kind="fact", tags=["project:p"], text=f"并发领取 条目 {i}") for i in range(12)]
    candidates = [(r.id, r.version) for r in rows]
    results: list[list[str]] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def worker():
        try:
            barrier.wait(timeout=5)
            claimed = store.claim_injections("s1", candidates)
            results.append([mid for mid, _ver, _c in claimed])
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    flat = [mid for part in results for mid in part]
    assert len(flat) == len(set(flat)) == 12  # every row claimed exactly once
    assert len(store.ledger_rows("s1")) == 12


# -- D8 migrate_ledger -------------------------------------------------------


def test_migrate_ledger_moves_rows_nulls_carrier_and_keeps_conflicts(store):
    a = store.add(kind="fact", tags=["project:p"], text="甲事实")
    b = store.add(kind="fact", tags=["project:p"], text="乙事实")
    store.record_injections("old", [(a.id, 1, "car-1"), (b.id, 1, "car-2")])
    # new session already has a row for b at a different version -> must not be overwritten
    store.record_injections("new", [(b.id, 5, "car-9")])

    moved = store.migrate_ledger("old", "new")
    assert moved == 1
    assert store.ledger_rows("old") == []
    rows = {r["memory_id"]: r for r in store.ledger_rows("new")}
    assert set(rows) == {a.id, b.id}
    assert rows[a.id]["carrier_message_id"] is None
    assert rows[a.id]["content_version"] == 1 and rows[a.id]["injected_at"]
    assert rows[b.id]["content_version"] == 5 and rows[b.id]["carrier_message_id"] == "car-9"
    assert store.migrate_ledger("old", "new") == 0  # nothing left to move
    assert store.migrate_ledger("new", "new") == 0  # same session -> no-op


# -- provider: compression rotation (host sequence) -------------------------


def _provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                 agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha")
    return p


def test_compression_switch_migrates_ledger_and_reconcile_allows_reinjection(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    a = st.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms")
    b = st.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 40ms")
    assert p.prefetch("TPOT 延迟上限", session_id="s1")
    assert len(st.ledger_rows("s1")) == 2
    assert all(st.ledger_rows("s1")[i]["carrier_line"] for i in range(2))

    # host sequence: carrier alive -> carry text only, then switch(reason="compression")
    alive_msg = {"role": "user", "content": "q", "api_content": "q", "_row_id": 77,
                 "_DB_PERSISTED_MARKER": True}
    p.anchor_carrier([a.id, b.id], "77")
    assert p.on_pre_compress([alive_msg]).startswith("## ledger carry (pre-compression)")

    p.on_session_switch("s2", parent_session_id="s1", reset=False, reason="compression")
    assert p._session_id == "s2"
    assert st.ledger_rows("s1") == []  # only active rows were moved
    rows = {r["memory_id"]: r for r in st.ledger_rows("s2")}
    assert set(rows) == {a.id, b.id}
    assert all(r["carrier_message_id"] is None for r in rows.values())
    assert all(r["carrier_line"] for r in rows.values())  # bytes travel with the row
    assert json.loads(p.handle_tool_call("memory_stats", {}))["ledger_migrated"] == 2

    # migrated rows still suppress re-injection until the transcript is reconciled
    assert p.prefetch("TPOT 延迟上限", session_id="s2") == ""
    # no anchored row in s2 yet -> on_pre_compress yields no carry text
    assert p.on_pre_compress([{"role": "user", "content": "别的", "_row_id": 90}]) == ""

    # D13: the next sync_turn carrying the compaction summary settles the migrated
    # rows through the unbound branch (carrier_line not in the surviving
    # transcript) -> released -> claimable again
    summary = {"role": "user", "content": "摘要：上一轮对话已折叠", "_compressed_summary": True,
               "_row_id": 91}
    p.sync_turn("继续", "好", session_id="s2", messages=[summary])
    assert st.ledger_rows("s2") == []
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert stats["carrier"]["unbound_n"] == 2 and stats["carrier"]["released_n"] == 2
    assert p.prefetch("TPOT 延迟上限", session_id="s2") != ""  # re-injectable
    assert len(st.ledger_rows("s2")) == 2  # active again after re-claim
    p.shutdown()

@pytest.mark.parametrize("reason,reset", [("", False), ("compression", True), ("new", False)])
def test_non_compression_or_reset_switch_does_not_migrate(tmp_path, monkeypatch, reason, reset):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms")
    assert p.prefetch("TPOT 延迟上限", session_id="s1")
    p.on_session_switch("s2", reason=reason, reset=reset)
    assert len(st.ledger_rows("s1")) == 1  # old rows untouched
    assert st.ledger_rows("s2") == []
    # new session re-injects (correct: nothing was migrated)
    assert "TPOT 延迟上限" in p.prefetch("TPOT 延迟上限", session_id="s2")
    p.shutdown()
