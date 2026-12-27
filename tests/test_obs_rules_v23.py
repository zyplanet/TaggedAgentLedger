"""obs rules v2.3 tests: R3 semantic-flag grouping + R8 dead-memory eligibility.

R3: numerator/denominator only over long/multiline events that were NOT
semantically cleaned; cleaned rows go to a cleaned INFO group (with the flag
distribution), legacy rows (query_used_len == 0, no flags) are reported apart
and stay out of the rate. Whitespace-only tidy (no flag, used_len < query_len)
is NOT cleaned and stays in the R3 denominator.

R8: candidates are non-raw_turn live rows older than r8_grace_days; denominator
is the live non-raw_turn row count (below r8_dead_min -> notes only, no flag);
raw_turn rows are an INFO line only.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("agent.memory_provider")

from core.models import Evidence, TieredResult, TierTrace  # noqa: E402
from core.obs import model, report  # noqa: E402
from core.obs.model import build_event  # noqa: E402
from core.obs.store import ObsStore  # noqa: E402
from core.query_clean import QUERY_USED_FLAG_ORDER  # noqa: E402
from core.store import LedgerStore  # noqa: E402

BASE = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
LONG = "检索 召回 模板 织团 队搞 时候 " * 60  # > long_query_chars (200)


def _ev(mid: str, *, cov: float = 0.6) -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=1.0, content=f"text {mid}", kind="fact",
        tags=(), version=1, coverage=cov, missing_terms=("织团",), tier="project",
    )


def _event(dt: datetime, *, query: str = LONG, injected: int = 0,
           used_query: str | None = None, used_flags: tuple[str, ...] = (),
           session: str = "s1"):
    evs = [_ev(f"mem_{i}") for i in range(injected)]
    tiers = [
        TierTrace("session", 2, 2, 4, 0, 0, 0, 0, [], 0.1),
        TierTrace("project", 3, 3, 4, injected, injected, 0, 0,
                  [e.memory_id for e in evs], 0.1),
    ]
    result = TieredResult(query=query, evidence=evs, tiers=tiers, duration_ms=2.0)
    return build_event(
        dt, session, query, evs, result,
        {"duration_ms": 5.0, "search_ms": 2.0, "source": "search"},
        used_query=used_query, used_flags=used_flags,
    )


def _insert(store: ObsStore, events) -> None:
    for e in events:
        store.insert_event(e)


# -- used_flags / flag order --------------------------------------------------


def test_used_flags_parser_and_frozen_flag_order():
    assert model.USED_FLAG_ORDER == tuple(QUERY_USED_FLAG_ORDER)
    assert model.used_flags(_event(BASE, used_query="x", used_flags=("last_user", "truncated"))) == (
        frozenset({"last_user", "truncated"})
    )
    assert model.used_flags(_event(BASE)) == frozenset()
    # unknown values are ignored, blanks dropped
    ev = _event(BASE)
    ev.query_used_flags = "last_user, bogus ,truncated,,"
    assert model.used_flags(ev) == frozenset({"last_user", "truncated"})


# -- R3 grouping --------------------------------------------------------------


def test_r3_buckets_three_classes_do_not_cross(tmp_path):
    """eligible (incl. whitespace-only tidy) / cleaned / legacy stay separate."""
    store = ObsStore(tmp_path / "obs.db")
    try:
        events = []
        # 20 eligible long zero-hit rows -> R3 numerator
        events += [_event(BASE + timedelta(seconds=i), injected=0) for i in range(20)]
        # 5 eligible long rows where only whitespace was tidied (used_len < query_len,
        # no flag): naive length-based cleaning detection would misclassify them.
        tidy_raw = "检索 召回   模板   织团 " + "队搞 时候 " * 70
        tidy_used = model.norm_query(tidy_raw)
        for i in range(5):
            ev = _event(BASE + timedelta(seconds=30 + i), query=tidy_raw,
                        injected=1, used_query=tidy_used)
            assert ev.query_used_len < ev.query_len and ev.query_used_flags == ""
            events.append(ev)
        # 10 cleaned long rows (last_user) -> cleaned INFO, out of the R3 rate
        events += [
            _event(BASE + timedelta(seconds=40 + i), query=LONG + " 清洗变体", injected=0,
                   used_query="一段 短 query", used_flags=("last_user",))
            for i in range(10)
        ]
        # 5 legacy long rows: old schema, query_used_len == 0 and no flags
        for i in range(5):
            ev = _event(BASE + timedelta(seconds=60 + i), query=LONG + " 旧版变体", injected=0)
            ev.query_used_len = 0
            assert ev.query_used_flags == ""
            events.append(ev)
        _insert(store, events)

        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["events"] == 40
        assert h["long_query_pool"] == 25        # 20 zero-hit + 5 whitespace-tidy
        assert h["long_query_low_cov"] == 20     # only eligible low-coverage rows
        assert h["long_query_low_cov_rate"] == pytest.approx(0.8)
        assert h["long_query_cleaned"] == 10 and h["long_query_legacy"] == 5
        assert h["long_query_cleaned_flags"] == {"last_user": 10}
        assert h["long_query_basis"] == "raw_detail"

        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        r3 = {it["rule"]: it for it in adv["items"]}["R3"]
        assert r3["measured"]["long_query_pool"] == 25
        assert r3["measured"]["long_query_cleaned"] == 10
        assert r3["measured"]["long_query_legacy"] == 5
        assert r3["measured"]["long_query_low_cov_rate"] == pytest.approx(0.8)
        notes = " | ".join(adv["notes"])
        assert "R3 cleaned INFO: 10" in notes and "last_user=10" in notes
        assert "legacy_events=5" in notes
        assert adv["r3_split"] == {
            "basis": "raw_detail", "pool": 25, "low_cov": 20, "rate": 0.8,
            "cleaned": 10, "cleaned_flags": {"last_user": 10}, "legacy": 5,
            "rolled_days_no_raw": 0,
        }
        # samples come from eligible rows only (no cleaned / legacy hash)
        ev_cleaned, ev_legacy = events[25].query_hash, events[35].query_hash
        assert r3["evidence"]
        assert all(s["query_hash"] not in (ev_cleaned, ev_legacy) for s in r3["evidence"])
        # render carries the split
        text = report.render_health(h)
        assert "cleaned=10 legacy=5" in text
    finally:
        store.close()


def test_r3_whitespace_only_tidy_is_not_cleaned_and_stays_in_denominator(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        raw = "检索 召回     模板    织团 " + "队搞 时候 " * 70
        used = model.norm_query(raw)
        events = []
        for i in range(40):
            ev = _event(BASE + timedelta(seconds=i), query=raw, injected=0, used_query=used)
            assert ev.query_used_len < ev.query_len and ev.query_used_flags == ""
            events.append(ev)
        _insert(store, events)
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["long_query_cleaned"] == 0 and h["long_query_legacy"] == 0
        assert h["long_query_pool"] == 40
        assert h["long_query_low_cov_rate"] == pytest.approx(1.0)
        assert "R3" in {it["rule"] for it in adv["items"]}
    finally:
        store.close()


def test_r3_only_cleaned_events_never_flag(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        events = [
            _event(BASE + timedelta(seconds=i), injected=0,
                   used_query="一段 短 query", used_flags=("last_user",))
            for i in range(40)
        ]
        _insert(store, events)
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        assert "R3" not in {it["rule"] for it in adv["items"]}
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["long_query_pool"] == 0
        assert h["long_query_low_cov_rate"] == 0.0
        assert h["long_query_cleaned"] == 40
        assert h["long_query_cleaned_flags"] == {"last_user": 40}
        assert any("R3 cleaned INFO: 40" in n for n in adv["notes"])
    finally:
        store.close()


def test_r3_legacy_rows_reported_apart_and_never_flag(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        events = []
        for i in range(40):
            ev = _event(BASE + timedelta(seconds=i), injected=0)
            ev.query_used_len = 0
            events.append(ev)
        _insert(store, events)
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        assert "R3" not in {it["rule"] for it in adv["items"]}
        assert any("legacy_events=40" in n for n in adv["notes"])
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["long_query_legacy"] == 40 and h["long_query_pool"] == 0
        assert h["long_query_cleaned"] == 0
    finally:
        store.close()


def test_r3_legacy_requires_positive_query_len(tmp_path):
    """An empty query is not a legacy signal even when query_used_len == 0."""
    multiline = "行一 织团\n行二 队搞\n行三 时候\n行四 模板"
    ev = _event(BASE, query=multiline, injected=0)
    assert model.r3_bucket(ev) == "eligible"
    ev.query_len = 0
    ev.query_used_len = 0
    ev.query_used_flags = ""
    # still multiline-shaped (query_lines >= template_lines) but empty raw query:
    # neither legacy (query_len > 0 is false) nor cleaned -> eligible
    assert model.r3_bucket(ev) == "eligible"
    ev2 = _event(BASE, query="短查询", injected=0)
    assert model.r3_bucket(ev2) == "other"


# -- R8 dead memories ---------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _main_db(path, rows: list[tuple[str, datetime]]):
    """rows: (kind, created_at) -> unique text per row; returns LedgerStore."""
    st = LedgerStore(path, force_branch="bigram")
    for i, (kind, created) in enumerate(rows):
        st.add(kind=kind, tags=["profile:default"], text=f"row {kind} {i} 记忆 内容",
               created_at=_iso(created))
    return st


def _obs_with_events(tmp_path, n: int = 40) -> ObsStore:
    store = ObsStore(tmp_path / "obs.db")
    for i in range(n):
        store.insert_event(_event(BASE + timedelta(seconds=i), query="检索 召回", injected=1))
    return store


def test_r8_raw_turn_heavy_and_small_fact_population_does_not_flag(tmp_path):
    """Many raw_turn + few fact rows -> R8 stays silent, raw_turn is INFO."""
    main = _main_db(tmp_path / "ledger.db", [("raw_turn", BASE - timedelta(days=10))] * 200
                    + [("fact", BASE - timedelta(days=10))] * 5)
    store = _obs_with_events(tmp_path)
    try:
        reader = report.MainReader.from_path(main.path)
        try:
            adv = report.advice(store, "24h", now=BASE + timedelta(hours=1), main_store=reader)
            assert "R8" not in {it["rule"] for it in adv["items"]}
            notes = " | ".join(adv["notes"])
            assert "raw_turn live=200" in notes
            assert "R8 not flagged: live non-raw_turn=5 < r8_dead_min=30" in notes

            h = report.health(store, "24h", now=BASE + timedelta(hours=1), main_store=reader)
            dm = h["dead_memories"]
            assert dm["raw_turn_live"] == 200
            assert dm["live_non_raw"] == 5 and dm["eligible"] == 5 and dm["dead"] == 5
            assert dm["below_denominator_min"] is True and dm["flagged"] is False
            assert dm["grace_days"] == 3
            text = report.render_health(h)
            assert "dead_memories" in text and "raw_turn live=200" in text
        finally:
            reader.close()
    finally:
        store.close()
        main.close()


def test_r8_thirty_stale_facts_flag_with_grace_window(tmp_path):
    """30 stale fact rows -> flag; rows younger than the 3-day grace are not candidates."""
    main = _main_db(
        tmp_path / "ledger.db",
        [("raw_turn", BASE - timedelta(days=10))] * 20
        + [("fact", BASE - timedelta(days=5))] * 30
        + [("fact", BASE - timedelta(days=1))] * 5,   # inside the grace window
    )
    store = _obs_with_events(tmp_path)
    try:
        reader = report.MainReader.from_path(main.path)
        try:
            adv = report.advice(store, "24h", now=BASE + timedelta(hours=1), main_store=reader)
            r8 = {it["rule"]: it for it in adv["items"]}["R8"]
            assert r8["measured"]["dead"] == 30           # the 5 young rows excluded
            assert r8["measured"]["live"] == 35           # denominator = all non-raw_turn live
            assert r8["measured"]["eligible"] == 30
            assert r8["measured"]["grace_days"] == 3
            assert r8["measured"]["raw_turn_live"] == 20
            assert len(r8["evidence"]) == 20              # capped sample
            assert any("raw_turn live=20" in n for n in adv["notes"])
            h = report.health(store, "24h", now=BASE + timedelta(hours=1), main_store=reader)
            assert h["dead_memories"]["flagged"] is True
            assert h["dead_memories"]["dead"] == 30
        finally:
            reader.close()
    finally:
        store.close()
        main.close()


def test_r8_no_main_store_is_absent_not_fake_zero(tmp_path):
    store = _obs_with_events(tmp_path)
    try:
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["dead_memories"] is None
        assert "dead_memories   : -" in report.render_health(h)
    finally:
        store.close()


def test_health_long_query_fields_and_dead_memories_in_json(tmp_path):
    """Health output carries the R3 split keys and the R8 block in --json shape."""
    store = _obs_with_events(tmp_path)
    try:
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        for key in ("long_query_pool", "long_query_cleaned", "long_query_cleaned_flags",
                    "long_query_legacy", "long_query_basis", "long_query_rolled_days_no_raw",
                    "dead_memories"):
            assert key in h, key
        assert h["long_query_rolled_days_no_raw"] == 0
    finally:
        store.close()
