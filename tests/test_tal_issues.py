"""Company issues C1 + appendix A + C3 (delivery segment) on the TAL tree.

Acceptance points (tal-company-issues freeze 2026-12-26 §1/§2/§3):
- C1: event candidates == sum(per-tier kept), never len(evidence); per-tier
  ``candidates == kept + dup + low + budget_cut`` with budget_cut counted in
  the admit loop; skipped_ledger from its own source (admitted - claimed).
- Appendix A guard: cap = sum(budgets) when carry_over else sum(active base);
  cap > final_limit raises with both numbers in the message.
- C3: two additive columns (delivered_at, channel), delivery_epoch_id in
  obs_meta written once, record_delivery idempotent / retention no-op, rollup
  only counts channel='recall'.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from core.models import Evidence, TieredResult, TierTrace
from core.obs import model as obs_model
from core.obs import rollup
from core.obs.model import build_event
from core.obs.store import ObsStore, StaleSchemaError
from core.store import LedgerStore, budget_cap

NOW = datetime(2026, 12, 26, 9, 0, 0, tzinfo=timezone.utc)


def _ev(mid: str, *, tier: str = "project", cov: float = 0.8) -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=1.0, content=f"text {mid}",
        kind="fact", tags=(), version=1, coverage=cov, missing_terms=(), tier=tier,
    )


def _store(tmp_path, name: str = "ledger.db") -> LedgerStore:
    return LedgerStore(tmp_path / name, force_branch="bigram")


# -- C1 ---------------------------------------------------------------------


def test_build_event_candidates_comes_from_tiers_not_evidence():
    # Constructed to mirror a truncated result (sum kept 12, evidence 10): the
    # old algorithm (len(evidence)) would report 10 and skipped_ledger 12-count.
    evs = [_ev(f"m{i}") for i in range(10)]
    result = TieredResult(
        query="q", evidence=evs,
        tiers=[
            TierTrace("session", 2, 2, 5, 5, 5, 0, 0, [f"m{i}" for i in range(5)], 0.1),
            TierTrace("project", 3, 3, 7, 7, 7, 0, 0, [f"p{i}" for i in range(7)], 0.1),
        ],
    )
    event = build_event(NOW, "s1", "q", evs[:4], result, {"duration_ms": 1.0})
    assert event.candidates == 12  # sum(tier.kept), not len(evidence)=10
    assert event.count == 4
    assert event.skipped_ledger == 10 - 4  # admitted(10) - claimed(4), own source


def test_candidates_identity_with_cross_tier_duplicate(tmp_path):
    s = _store(tmp_path)
    try:
        shared = s.add(kind="fact", tags=["session:s1", "project:alpha"], text="共享记忆 TPOT 预算 30ms")
        for i in range(3):
            s.add(kind="fact", tags=["session:s1"], text=f"会话 TPOT 预算 {i}")
        for i in range(3):
            s.add(kind="fact", tags=["project:alpha"], text=f"项目 TPOT 预算 {i}")
        res = s.tiered_search(
            "TPOT 预算", session_id="s1", project="alpha", profile="dev",
            budgets=(2, 3, 2, 3), final_limit=10,
        )
        # identity: pre-admit candidates == sum(kept), strictly below raw hits
        candidates = sum(t.kept for t in res.tiers)
        assert candidates == len(res.evidence)
        raw = sum(t.candidates for t in res.tiers)
        assert candidates < raw  # the cross-tier duplicate was dropped in a tier
        for t in res.tiers:
            assert t.candidates == t.kept + t.dropped_duplicate + t.dropped_low_coverage + t.budget_cut
        ev = build_event(NOW, "s1", "TPOT 预算", res.evidence, res, {"duration_ms": 1.0})
        assert ev.candidates == candidates
        assert shared.id in [e.memory_id for e in res.evidence]
    finally:
        s.close()


def test_budget_cut_is_counted_in_the_admit_loop(tmp_path):
    s = _store(tmp_path)
    try:
        for i in range(3):
            s.add(kind="fact", tags=["session:s1"], text=f"预算计数 TPOT 预算 {i}")
        res = s.tiered_search("TPOT 预算", session_id="s1", budgets=(1, 0, 0, 0), final_limit=1)
        t = res.tiers[0]
        assert t.tier == "session"
        assert (t.candidates, t.kept, t.dropped_duplicate, t.dropped_low_coverage) == (3, 1, 0, 0)
        assert t.budget_cut == 2  # counted after the budget break, not derived
        assert t.candidates == t.kept + t.dropped_duplicate + t.dropped_low_coverage + t.budget_cut
    finally:
        s.close()


def test_budget_cap_helper_and_guard_message():
    assert budget_cap((2, 3, 2, 3), (True, True, True, True), True) == 10
    assert budget_cap((6, 3, 2, 3), (True, False, False, True), True) == 14  # inactive pass on
    assert budget_cap((6, 3, 2, 3), (True, False, False, True), False) == 9  # session 6 + global 3


def test_provider_budget_overflow_raises_with_two_numbers(tmp_path):
    s = _store(tmp_path)
    try:
        s.add(kind="fact", tags=["session:s1"], text="越界配置 TPOT 预算")
        with pytest.raises(ValueError) as ei:
            s.tiered_search("TPOT 预算", session_id="s1", budgets=(6, 3, 2, 3), final_limit=10)
        msg = str(ei.value)
        assert "14" in msg and "10" in msg
    finally:
        s.close()


# -- C3 ---------------------------------------------------------------------


def test_fresh_store_epoch_zero_and_delivery_is_idempotent(tmp_path):
    obs = ObsStore(tmp_path / "obs.db")
    try:
        assert obs.check() == ""
        assert obs.get_meta("delivery_epoch_id") == "0"
        evs = [_ev(f"m{i}") for i in range(2)]
        result = TieredResult(
            query="q", evidence=evs,
            tiers=[TierTrace("project", 3, 3, 2, 2, 2, 0, 0, ["m0", "m1"], 0.1)],
        )
        row_id = obs.insert_event(build_event(NOW, "s1", "q", evs[:1], result, {"duration_ms": 1.0}))
        rows = obs.all_events()
        assert len(rows) == 1
        raw = obs.all_events()
        assert raw[0].candidates == 2 and raw[0].skipped_ledger == 1
        # warm-only row: delivered_at NULL, channel default 'recall'
        conn = sqlite3.connect(str(tmp_path / "obs.db"))
        try:
            got = conn.execute(
                "SELECT delivered_at, channel FROM recall_event WHERE id = ?", (row_id,)
            ).fetchone()
        finally:
            conn.close()
        assert got == (None, "recall")
        assert obs.record_delivery(row_id, at=NOW) is True
        assert obs.record_delivery(row_id, at=NOW + timedelta(seconds=1)) is False
        conn = sqlite3.connect(str(tmp_path / "obs.db"))
        try:
            delivered = conn.execute(
                "SELECT delivered_at FROM recall_event WHERE id = ?", (row_id,)
            ).fetchone()[0]
            n = conn.execute("SELECT COUNT(*) FROM recall_event").fetchone()[0]
        finally:
            conn.close()
        assert delivered is not None and n == 1  # no second row, stamp not overwritten
    finally:
        obs.close()


def test_record_delivery_after_retention_is_silent_noop(tmp_path):
    obs = ObsStore(tmp_path / "obs.db")
    try:
        evs = [_ev("m0")]
        result = TieredResult(
            query="q", evidence=evs,
            tiers=[TierTrace("project", 3, 3, 1, 1, 1, 0, 0, ["m0"], 0.1)],
        )
        row_id = obs.insert_event(build_event(NOW, "s1", "q", evs, result, {"duration_ms": 1.0}))
        obs.delete_raw_day(NOW.astimezone().strftime("%Y-%m-%d"))
        assert obs.record_delivery(row_id, at=NOW) is False
        assert obs.all_events() == []  # nothing resurrected
    finally:
        obs.close()


def test_migration_adds_columns_once_and_epoch_sticks(tmp_path):
    path = tmp_path / "obs.db"
    obs = ObsStore(path)
    evs = [_ev("m0"), _ev("m1")]
    result = TieredResult(
        query="q", evidence=evs,
        tiers=[TierTrace("project", 3, 3, 2, 2, 2, 0, 0, ["m0", "m1"], 0.1)],
    )
    r1 = obs.insert_event(build_event(NOW, "s1", "q", evs[:1], result, {"duration_ms": 1.0}))
    r2 = obs.insert_event(build_event(NOW + timedelta(minutes=1), "s1", "q", evs[:1], result,
                                      {"duration_ms": 1.0}))
    obs.close()
    # Simulate an old sidecar: no delivered_at / channel columns, no epoch meta.
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("ALTER TABLE recall_event DROP COLUMN delivered_at")
        conn.execute("ALTER TABLE recall_event DROP COLUMN channel")
        conn.execute("DELETE FROM obs_meta WHERE key = 'delivery_epoch_id'")
        conn.commit()
    finally:
        conn.close()
    obs2 = ObsStore(path)
    try:
        assert obs2.check() == ""
        c = sqlite3.connect(str(path))
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(recall_event)")}
        finally:
            c.close()
        assert {"delivered_at", "channel"} <= cols
        assert obs2.get_meta("delivery_epoch_id") == str(max(r1, r2))
        rows = obs2.all_events()
        assert [r.candidates for r in rows] == [2, 2]
        conn = sqlite3.connect(str(path))
        try:
            got = conn.execute("SELECT delivered_at, channel FROM recall_event ORDER BY id").fetchall()
        finally:
            conn.close()
        assert got == [(None, "recall"), (None, "recall")]
        # a new warm-only row after upgrade is > epoch (pending, not unobserved)
        r3 = obs2.insert_event(build_event(NOW + timedelta(minutes=2), "s1", "q", evs[:1],
                                           result, {"duration_ms": 1.0}))
        assert r3 > int(obs2.get_meta("delivery_epoch_id"))
    finally:
        obs2.close()
    # second open: epoch is not refreshed (INSERT OR IGNORE keeps the first value)
    obs3 = ObsStore(path)
    try:
        assert obs3.check() == ""
        assert obs3.get_meta("delivery_epoch_id") == str(max(r1, r2))
    finally:
        obs3.close()


def test_rollup_ignores_tool_channel_rows(tmp_path):
    obs = ObsStore(tmp_path / "obs.db")
    try:
        evs = [_ev("m0")]
        result = TieredResult(
            query="q", evidence=evs,
            tiers=[TierTrace("project", 3, 3, 1, 1, 1, 0, 0, ["m0"], 0.1)],
        )
        day = NOW.astimezone().strftime("%Y-%m-%d")
        recall_id = obs.insert_event(build_event(NOW, "s1", "q", evs, result, {"duration_ms": 1.0}))
        tool_id = obs.insert_event(build_event(NOW, "s1", "tool q", evs, result,
                                               {"duration_ms": 1.0}))
        conn = sqlite3.connect(str(tmp_path / "obs.db"))
        try:
            conn.execute("UPDATE recall_event SET channel = 'tool' WHERE id = ?", (tool_id,))
            conn.commit()
        finally:
            conn.close()
        daily = rollup.rollup_day(obs, day, now=NOW + timedelta(hours=1))
        assert daily is not None and daily["events"] == 1
        assert daily["injected_n"] == 1
        assert recall_id == 1
    finally:
        obs.close()


def test_schema_version_still_one_and_stale_still_loud(tmp_path):
    path = tmp_path / "obs.db"
    obs = ObsStore(path)
    obs.check()
    assert obs.get_meta("schema_version") == str(obs_model.SCHEMA_VERSION) == "1"
    obs.close()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("ALTER TABLE recall_event DROP COLUMN missed_json")
        conn.commit()
    finally:
        conn.close()
    obs2 = ObsStore(path)
    try:
        msg = obs2.check()
        assert "stale obs schema" in msg and "missed_json" in msg
        assert obs2.stale is True
    finally:
        obs2.close()


# -- provider integration (C1 k-probe, C3 delivered_at, guard surface) -------


def _provider(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = LedgerProvider()
    p.initialize(
        "s1",
        hermes_home="C:/scratch/profiles/dev",
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes",
        cwd="C:/work/alpha",
        resumed=False,
        message_count=0,
    )
    return p


def _obs_raw(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "ledger_obs.db"))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM recall_event ORDER BY id")]
    finally:
        conn.close()


def test_second_prefetch_skips_k_and_identity_holds(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms，来源 benchmark")
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟预算 40ms，来源压测")
        q = "TPOT 延迟上限 30ms"
        assert p.prefetch(q, session_id="s1")
        text2 = p.prefetch(q, session_id="s1")
        assert text2 == ""  # everything was already injected at this version
        rows = _obs_raw(tmp_path)
        assert len(rows) == 2
        ev1, ev2 = rows
        k = sum(
            int(t["kept"]) for t in json.loads(ev1["tiers_json"])
        )
        admitted = k
        assert ev2["count"] == admitted - k == 0
        assert ev2["skipped_ledger"] == k
        assert ev2["candidates"] == admitted
        assert ev2["delivered_at"] is None  # nothing delivered -> warm-only row
        assert ev1["delivered_at"] is None  # not anchored by a host message yet
    finally:
        p.shutdown()


def test_prefetch_warm_then_anchor_stamps_delivered_at(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms，来源 benchmark")
        q = "TPOT 延迟上限 30ms"
        text = p.prefetch(q, session_id="s1")
        assert text.startswith("## ledger recall") and "ref=" in text
        assert _obs_raw(tmp_path)[0]["delivered_at"] is None
        msg = {
            "role": "user", "content": q, "api_content": text + "\n\n" + q, "_row_id": 42,
        }
        p.sync_turn(q, "30ms", session_id="s1", messages=[msg])
        rows = _obs_raw(tmp_path)
        assert rows[0]["delivered_at"] is not None
        assert rows[0]["count"] == len(json.loads(rows[0]["items_json"])) == 1
        # a second sync_turn with the same transcript must not re-stamp or add rows
        p.sync_turn(q, "30ms", session_id="s1", messages=[msg])
        rows2 = _obs_raw(tmp_path)
        assert len(rows2) == 1 and rows2[0]["delivered_at"] == rows[0]["delivered_at"]
    finally:
        p.shutdown()


def test_budget_overflow_surfaces_config_warning_and_error_event(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_TIER_BUDGETS", "6,3,2,3")
    p = _provider(tmp_path, monkeypatch)
    try:
        store = p._store
        assert store is not None
        store.add(kind="fact", tags=["session:s1"], text="越界配置 TPOT 预算")
        text = p.prefetch("TPOT 预算", session_id="s1")
        assert text == ""
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert "14" in (stats.get("config_warning") or "") and "10" in stats["config_warning"]
        ev = _obs_raw(tmp_path)[0]
        assert ev["outcome"] == "error"
        assert "14" in ev["error"] and "10" in ev["error"]
    finally:
        p.shutdown()
