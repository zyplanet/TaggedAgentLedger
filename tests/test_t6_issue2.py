"""batch6 contract 2 / issue #2: obs delivery three-state + join clock basis + quantile formula.

Acceptance points follow issues/batch6_t6_issue2.md §2.3 / §3.2 / §4.2.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.models import Evidence, TieredResult, TierTrace
from core.obs import cli as obs_cli
from core.obs import model, report, rollup
from core.obs.model import (
    RecallEvent,
    build_event,
    delivery_state,
    linear_quantile,
    parse_utc_ts,
    row_to_event,
)
from core.obs.store import ObsStore
from core.store import LedgerStore

NOW = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
NOW_ISO = "2026-12-29T10:00:00Z"
DAY = model.local_day(NOW)


def _z(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _iso_s(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def _ev(mid: str, *, tier: str = "project", cov: float = 0.6) -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=1.0, content=f"text {mid}",
        kind="fact", tags=(), version=1, coverage=cov, missing_terms=(), tier=tier,
    )


def _event(
    dt: datetime = NOW,
    *,
    session: str = "s1",
    query: str = "检索 召回",
    injected: int = 1,
    dur: float = 5.0,
    search: float = 2.0,
    cold: bool = False,
    origin: str = "live",
):
    evs = [_ev(f"mem_{i}") for i in range(injected)]
    result = TieredResult(
        query=query,
        evidence=evs,
        tiers=[TierTrace("project", 2, 2, 4, len(evs), len(evs), 0, 0,
                         [e.memory_id for e in evs], 0.1)],
        duration_ms=search,
    )
    return build_event(
        dt, session, query, evs, result,
        {"duration_ms": dur, "search_ms": search, "source": "search"},
        origin=origin, cold_start=cold,
    )


@pytest.fixture
def obs(tmp_path):
    s = ObsStore(tmp_path / "ledger_obs.db", now=lambda: NOW)
    yield s
    s.close()


def _raw_conn(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _set_delivered_at(obs_path: Path, event_id: int, dt: datetime) -> None:
    """Legacy shape: delivered_at stamped, injected/injected_ids stay NULL."""
    conn = _raw_conn(obs_path)
    try:
        conn.execute("UPDATE recall_event SET delivered_at = ? WHERE id = ?", (_z(dt), event_id))
        conn.commit()
    finally:
        conn.close()


# -- §2 claim 1: three-state delivery ----------------------------------------


def test_delivery_state_three_ways_never_nulls_as_zero():
    assert delivery_state(RecallEvent(ts=_z(NOW), day=DAY, session_id="s1")) == "undelivered"
    legacy = RecallEvent(ts=_z(NOW), day=DAY, session_id="s1", delivered_at=_z(NOW))
    assert legacy.injected is None
    assert delivery_state(legacy) == "injected_missing"
    rec = RecallEvent(ts=_z(NOW), day=DAY, session_id="s1", delivered_at=_z(NOW), injected=0)
    assert delivery_state(rec) == "recorded"
    assert delivery_state(RecallEvent(ts=_z(NOW), day=DAY, session_id="s1",
                                      delivered_at=_z(NOW), injected=3)) == "recorded"


def test_row_to_event_reads_delivered_at_and_event_id():
    row = {
        "id": 7, "ts": _z(NOW), "day": DAY, "session_id": "s1", "query_hash": "h",
        "query_trim": "q", "query_len": 1, "query_terms": 1, "query_lines": 1,
        "count": 0, "candidates": 0, "skipped_ledger": 0, "outcome": "empty",
        "duration_ms": 1.0, "search_ms": 1.0, "tiers_json": "[]", "items_json": "[]",
        "corpus_missing_json": "[]", "missed_json": "[]",
        "delivered_at": _z(NOW + timedelta(minutes=4)), "injected": 2,
        "injected_ids": '["a","b"]',
    }
    ev = row_to_event(row)
    assert ev.delivered_at == _z(NOW + timedelta(minutes=4))
    assert ev.event_id == 7
    assert delivery_state(ev) == "recorded"
    # a row without delivered_at (old dict fixture) still reads as undelivered
    row.pop("delivered_at")
    row.pop("injected")
    row.pop("injected_ids")
    row.pop("id")
    old = row_to_event(row)
    assert old.delivered_at is None and old.event_id is None
    assert delivery_state(old) == "undelivered"


def test_parse_utc_ts_formats():
    a = parse_utc_ts("2026-12-29T10:04:00.052Z")
    assert a == datetime(2026, 12, 29, 10, 4, 0, 52000, tzinfo=UTC)
    b = parse_utc_ts("2026-12-29T10:04:00+00:00")
    assert b == datetime(2026, 12, 29, 10, 4, 0, tzinfo=UTC)
    c = parse_utc_ts("2026-12-29T10:04:00")  # naive -> UTC
    assert c == datetime(2026, 12, 29, 10, 4, 0, tzinfo=UTC)
    d = parse_utc_ts("2026-12-29T18:04:00+08:00")
    assert d == datetime(2026, 12, 29, 10, 4, 0, tzinfo=UTC)
    assert parse_utc_ts(None) is None
    assert parse_utc_ts("not-a-time") is None
    assert parse_utc_ts("") is None


def test_obs_daily_delivery_json_migration_and_defaults(tmp_path):
    path = tmp_path / "ledger_obs.db"
    s = ObsStore(path, now=lambda: NOW)
    eid = s.insert_event(_event())
    s.record_delivery(eid, injected_ids=["mem_0"])
    daily = rollup.rollup_day(s, DAY, now=NOW)
    assert daily["delivery_json"]["recorded"] == 1
    assert daily["delivery_json"]["delivered"] == 1
    s.close()

    # simulate an old sidecar that predates the additive column
    conn = _raw_conn(path)
    conn.execute("ALTER TABLE obs_daily DROP COLUMN delivery_json")
    conn.commit()
    conn.close()

    s2 = ObsStore(path, now=lambda: NOW)
    try:
        assert s2.check() == ""
        assert s2.read_only is False
        row = s2.daily_row(DAY)
        assert row is not None and row["events"] == 1
        assert row["delivery_json"] == {}
        # lazy column add is idempotent across reopens
        s2.close()
        s3 = ObsStore(path, now=lambda: NOW)
        try:
            assert s3.check() == ""
            assert s3.daily_row(DAY)["delivery_json"] == {}
        finally:
            s3.close()
    finally:
        pass


def test_rollup_delivery_buckets_bitwise_and_identities(tmp_path):
    path = tmp_path / "ledger_obs.db"
    s = ObsStore(path, now=lambda: NOW)
    try:
        # 6 legacy rows (delivered_at set, injected NULL) + 5 recorded rows
        # (2 of them injected=0 -> zero_n; 3 carry 6 ids each) + 4 undelivered
        legacy_n, rec_n, zero_n, undel_n, ids_per_rec = 6, 5, 2, 4, 6
        for i in range(legacy_n):
            eid = s.insert_event(_event(NOW + timedelta(seconds=i), query=f"q{i%3}"))
            _set_delivered_at(path, eid, NOW + timedelta(seconds=i, minutes=4))
        for i in range(rec_n):
            eid = s.insert_event(_event(NOW + timedelta(seconds=100 + i), query=f"q{i%3}"))
            ids = [] if i < zero_n else [f"m{i}_{j}" for j in range(ids_per_rec)]
            s.record_delivery(eid, injected_ids=ids, at=NOW + timedelta(minutes=4))
        for i in range(undel_n):
            s.insert_event(_event(NOW + timedelta(seconds=200 + i), query=f"q{i%3}"))

        daily = rollup.rollup_day(s, DAY, now=NOW)
        dj = daily["delivery_json"]
        assert set(dj) == {"delivered", "undelivered", "recorded", "missing",
                           "injected_sum", "zero_n"}
        assert dj["delivered"] == legacy_n + rec_n
        assert dj["undelivered"] == undel_n
        assert dj["recorded"] == rec_n
        assert dj["missing"] == legacy_n
        assert dj["injected_sum"] == (rec_n - zero_n) * ids_per_rec
        assert dj["zero_n"] == zero_n
        assert dj["recorded"] + dj["missing"] == dj["delivered"]
        assert dj["delivered"] + dj["undelivered"] == daily["events"]
        # obs_daily.injected_n is the retrieval-side claim count (frozen, old impl)
        assert daily["injected_n"] == sum(int(e.count) for e in s.raw_events_between(DAY, DAY))
    finally:
        s.close()


def test_delivery_buckets_pure_with_legacy_zero_and_undelivered():
    legacy = [RecallEvent(ts=_z(NOW), day=DAY, session_id="s1", delivered_at=_z(NOW))
              for _ in range(74)]
    rec_zero = [RecallEvent(ts=_z(NOW), day=DAY, session_id="s1", delivered_at=_z(NOW),
                            injected=0, injected_ids=[]) for _ in range(3)]
    rec = [RecallEvent(ts=_z(NOW), day=DAY, session_id="s1", delivered_at=_z(NOW),
                       injected=20, injected_ids=[f"m{i}"]) for i in range(21)]
    undel = [RecallEvent(ts=_z(NOW), day=DAY, session_id="s1") for _ in range(5)]
    b = rollup.delivery_buckets(legacy + rec_zero + rec + undel)
    assert b == {
        "delivered": 98, "undelivered": 5, "recorded": 24, "missing": 74,
        "injected_sum": 420, "zero_n": 3,
    }
    assert b["recorded"] + b["missing"] == b["delivered"]
    assert b["delivered"] + b["undelivered"] == 103
    # naive avg over delivered (98) differs from the recorded-only average
    assert b["injected_sum"] / b["recorded"] == pytest.approx(17.5)
    assert b["injected_sum"] / b["delivered"] != b["injected_sum"] / b["recorded"]


def test_zero_injection_delivery_is_recorded_not_missing(tmp_path):
    s = ObsStore(tmp_path / "ledger_obs.db", now=lambda: NOW)
    try:
        eid = s.insert_event(_event(injected=0, query="零注入"))
        assert s.record_delivery(eid, injected_ids=[], at=NOW + timedelta(minutes=1)) is True
        ev = s.raw_events_between(DAY, DAY)[0]
        assert ev.injected == 0 and ev.injected_ids == []
        assert ev.delivered_at is not None
        assert delivery_state(ev) == "recorded"
        daily = rollup.rollup_day(s, DAY, now=NOW)
        assert daily["delivery_json"]["recorded"] == 1
        assert daily["delivery_json"]["zero_n"] == 1
        assert daily["delivery_json"]["missing"] == 0
        h = report.health(s, "24h", now=NOW)
        assert h["delivery"]["recorded_n"] == 1
        assert h["delivery"]["zero_n"] == 1
        assert h["delivery"]["missing_n"] == 0
        assert h["delivery"]["avg_per_recorded"] == 0.0
    finally:
        s.close()


def test_health_delivery_raw_basis_and_uncovered_rolled_day(obs, tmp_path):
    # raw day (today): 2 recorded (injected 3 + 0) + 2 legacy + 1 undelivered
    for i, n_inj in enumerate((3, 0)):
        eid = obs.insert_event(_event(NOW + timedelta(seconds=i), query=f"q{i}"))
        ids = [f"m{i}_{j}" for j in range(n_inj)]
        obs.record_delivery(eid, injected_ids=ids, at=NOW + timedelta(minutes=4))
    for i in range(2):
        eid = obs.insert_event(_event(NOW + timedelta(seconds=10 + i), query="leg"))
        _set_delivered_at(tmp_path / "ledger_obs.db", eid, NOW + timedelta(minutes=4))
    obs.insert_event(_event(NOW + timedelta(seconds=20), query="undel"))

    h = report.health(obs, "24h", now=NOW)
    dl = h["delivery"]
    assert dl["delivered_n"] == 4 and dl["undelivered_n"] == 1
    assert dl["recorded_n"] == 2 and dl["missing_n"] == 2
    assert dl["injected_sum"] == 3 and dl["zero_n"] == 1
    assert dl["covered_events"] == 5 and dl["uncovered_events"] == 0
    assert dl["avg_per_recorded"] == 3 / 2  # only recorded rows; NULL never 0
    assert dl["detail_coverage"] == 2 / 4

    # old rolled day (delivery_json '{}') in the same window -> unknown, not 0
    yday = model.add_days(DAY, -1)
    ev = _event(NOW - timedelta(days=1), query="old")
    ev.day = yday
    obs.insert_event(ev)
    assert rollup.rollup_day(obs, yday, now=NOW) is not None
    conn = _raw_conn(tmp_path / "ledger_obs.db")
    conn.execute("UPDATE obs_daily SET delivery_json='{}' WHERE day = ?", (yday,))
    conn.commit()
    conn.close()
    h2 = report.health(obs, "24h", now=NOW)
    dl2 = h2["delivery"]
    assert dl2["uncovered_events"] == 1
    assert dl2["delivered_n"] == dl["delivered_n"]      # not increased
    assert dl2["avg_per_recorded"] == dl["avg_per_recorded"]  # not dragged to 0
    assert dl2["covered_events"] == dl["covered_events"]
    assert h2["events"] == h["events"] + 1

    # rolled day WITH delivery_json aggregates normally
    assert rollup.rollup_day(obs, yday, now=NOW) is not None
    h3 = report.health(obs, "24h", now=NOW)
    assert h3["delivery"]["uncovered_events"] == 0
    assert h3["delivery"]["undelivered_n"] == dl["undelivered_n"] + 1


def test_no_null_as_zero_coercion_in_rollup_and_report_sources():
    for rel in ("core/obs/rollup.py", "core/obs/report.py"):
        text = (Path(__file__).resolve().parent.parent / rel).read_text(encoding="utf-8")
        for line in text.splitlines():
            if re.search(r"\binjected\b", line) and "injected_n" not in line \
                    and "injected_ids" not in line and "injected_sum" not in line:
                assert not re.search(r"\bor\s+0\b", line), f"{rel}: {line.strip()}"


# -- §3 claim 2: join-claims --------------------------------------------------


def _mk_main(path: Path, claims: list[tuple[str, str, str]], *, table: bool = True) -> None:
    if table:
        s = LedgerStore(path, force_branch="bigram")
        s.close()
        conn = sqlite3.connect(str(path))
        for sess, mid, at in claims:
            conn.execute(
                "INSERT INTO injection_ledger (session_id, memory_id, injected_at, content_version)"
                " VALUES (?,?,?,1)",
                (sess, mid, at),
            )
        conn.commit()
        conn.close()
    else:
        conn = sqlite3.connect(str(path))
        conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, text TEXT)")
        conn.commit()
        conn.close()


def test_join_claims_cross_minute_default_and_ts_degradation(obs, tmp_path, capsys):
    eid = obs.insert_event(_event(NOW, session="s1"))
    obs.record_delivery(eid, injected_ids=["m1"], at=datetime(2026, 12, 29, 10, 4, 0, tzinfo=UTC))
    main = tmp_path / "ledger.db"
    _mk_main(main, [("s1", "m1", _iso_s(datetime(2026, 12, 29, 10, 4, 1, tzinfo=UTC)))])

    d = report.join_claims(obs, "7d", now=NOW, main_store=report.MainReader.from_path(main))
    assert d["align"] == "delivered_at" and d["align_warning"] is None
    assert d["matched"] == 1 and d["zero_claim"] == 0 and d["partial"] == 0
    assert d["delivered"] == 1 and d["undelivered"] == 0 and d["joinable"] == 1

    d_ts = report.join_claims(obs, "7d", now=NOW, main_store=report.MainReader.from_path(main),
                              align="ts", tolerance_s=120)
    assert d_ts["zero_claim"] == 1 and d_ts["matched"] == 0
    assert d_ts["align_warning"]

    d_wide = report.join_claims(obs, "7d", now=NOW, main_store=report.MainReader.from_path(main),
                                align="ts", tolerance_s=300)
    assert d_wide["matched"] == 1 and d_wide["zero_claim"] == 0

    # CLI: json keys frozen, default align delivered_at, --align ts warns on stderr
    obs_db = tmp_path / "ledger_obs.db"
    rc = obs_cli.main(["join-claims", "--obs-db", str(obs_db), "--main-db", str(main),
                       "--now", NOW_ISO, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "window", "align", "tolerance_s", "align_warning", "events", "delivered",
        "undelivered", "skipped_no_time", "joinable", "skipped_no_ids", "matched",
        "partial", "zero_claim", "rolled_no_raw_days", "main_claims_table_missing",
        "samples",
    }
    assert payload["align"] == "delivered_at" and payload["matched"] == 1
    assert payload["align_warning"] is None and payload["tolerance_s"] == 120

    rc2 = obs_cli.main(["join-claims", "--obs-db", str(obs_db), "--main-db", str(main),
                        "--now", NOW_ISO, "--align", "ts", "--json"])
    assert rc2 == 0
    cap = capsys.readouterr()
    assert "WARNING: --align ts uses search time, not delivery time" in cap.err
    p2 = json.loads(cap.out)
    assert p2["align"] == "ts" and p2["align_warning"] and p2["zero_claim"] == 1


def test_join_claims_tolerance_boundaries_and_clamp(obs, tmp_path):
    eid = obs.insert_event(_event(NOW, session="s1"))
    obs.record_delivery(eid, injected_ids=["m1"], at=NOW)
    main = tmp_path / "ledger.db"
    _mk_main(main, [("s1", "m1", _iso_s(NOW + timedelta(seconds=120)))])
    rdr = report.MainReader.from_path(main)
    d = report.join_claims(obs, "7d", now=NOW, main_store=rdr, tolerance_s=120)
    assert d["matched"] == 1  # exactly 120 s hits

    d2 = report.join_claims(obs, "7d", now=NOW, main_store=rdr, tolerance_s=119)
    assert d2["zero_claim"] == 1  # 121 s would miss; here 120 > 119

    # clamp: negative -> 0, 3000 kept, > 3600 -> 3600
    assert report.join_claims(obs, "7d", now=NOW, main_store=rdr,
                              tolerance_s=-5)["tolerance_s"] == 0
    assert report.join_claims(obs, "7d", now=NOW, main_store=rdr,
                              tolerance_s=-5)["zero_claim"] == 1
    assert report.join_claims(obs, "7d", now=NOW, main_store=rdr,
                              tolerance_s=3000)["tolerance_s"] == 3000
    assert report.join_claims(obs, "7d", now=NOW, main_store=rdr,
                              tolerance_s=99999)["tolerance_s"] == 3600

    with pytest.raises(SystemExit) as exc:
        obs_cli.main(["join-claims", "--obs-db", str(tmp_path / "ledger_obs.db"),
                      "--main-db", str(main), "--tolerance-s", "abc"])
    assert exc.value.code != 0


def test_join_claims_session_filter_and_partial_and_zero(obs, tmp_path):
    e1 = obs.insert_event(_event(NOW, session="s1"))
    obs.record_delivery(e1, injected_ids=["a", "b"], at=NOW + timedelta(minutes=1))
    e2 = obs.insert_event(_event(NOW + timedelta(seconds=5), session="s2"))
    obs.record_delivery(e2, injected_ids=["c"], at=NOW + timedelta(minutes=1))
    main = tmp_path / "ledger.db"
    _mk_main(main, [("s1", "a", _iso_s(NOW + timedelta(minutes=1)))])  # b missing -> partial
    rdr = report.MainReader.from_path(main)

    d = report.join_claims(obs, "7d", now=NOW, main_store=rdr)
    assert d["events"] == 2 and d["joinable"] == 2
    assert d["partial"] == 1 and d["zero_claim"] == 1 and d["matched"] == 0
    assert len(d["samples"]) == 2
    for s in d["samples"]:
        assert set(s) == {"event_id", "session_id", "ts", "delivered_at",
                          "expected", "matched", "zero"}
    s1 = next(s for s in d["samples"] if s["session_id"] == "s1")
    assert s1["expected"] == 2 and s1["matched"] == 1 and s1["zero"] is False
    assert s1["event_id"] == e1

    d1 = report.join_claims(obs, "7d", now=NOW, main_store=rdr, session="s1")
    assert d1["events"] == 1 and d1["partial"] == 1 and d1["zero_claim"] == 0


def test_join_claims_legacy_fallback_and_zero_injection_skipped(obs, tmp_path):
    # legacy: injected NULL, items_json carries the ids
    e_leg = obs.insert_event(_event(NOW, session="s1", injected=2))
    _set_delivered_at(tmp_path / "ledger_obs.db", e_leg, NOW + timedelta(minutes=4))
    # zero injection recorded: injected=0, injected_ids='[]' -> skipped_no_ids
    e_zero = obs.insert_event(_event(NOW + timedelta(seconds=1), session="s1", injected=0))
    obs.record_delivery(e_zero, injected_ids=[], at=NOW + timedelta(minutes=4))
    # undelivered event -> skipped_no_time under align delivered_at
    obs.insert_event(_event(NOW + timedelta(seconds=2), session="s1"))

    main = tmp_path / "ledger.db"
    _mk_main(main, [
        ("s1", "mem_0", _iso_s(NOW + timedelta(minutes=4))),
        ("s1", "mem_1", _iso_s(NOW + timedelta(minutes=4))),
    ])
    d = report.join_claims(obs, "7d", now=NOW, main_store=report.MainReader.from_path(main))
    assert d["events"] == 3
    assert d["delivered"] == 2 and d["undelivered"] == 1
    assert d["skipped_no_time"] == 1
    assert d["skipped_no_ids"] == 1
    assert d["joinable"] == 1 and d["matched"] == 1 and d["partial"] == 0
    assert d["main_claims_table_missing"] is False


def test_join_claims_missing_main_and_missing_table(obs, tmp_path, capsys):
    eid = obs.insert_event(_event(NOW, session="s1"))
    obs.record_delivery(eid, injected_ids=["m1"], at=NOW + timedelta(minutes=1))

    # no main reader at all
    d = report.join_claims(obs, "7d", now=NOW, main_store=None)
    assert d["main_claims_table_missing"] is True
    assert d["zero_claim"] == 1 and d["events"] == 1

    # main db without injection_ledger table
    odd = tmp_path / "odd.db"
    _mk_main(odd, [], table=False)
    rdr = report.MainReader.from_path(odd)
    d2 = report.join_claims(obs, "7d", now=NOW, main_store=rdr)
    assert d2["main_claims_table_missing"] is True
    assert d2["zero_claim"] == 1

    # CLI with a missing main db file: no exception, exit 0, flag true
    rc = obs_cli.main(["join-claims", "--obs-db", str(tmp_path / "ledger_obs.db"),
                       "--main-db", str(tmp_path / "nope.db"), "--now", NOW_ISO, "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["main_claims_table_missing"] is True

    # CLI with a main db that has no injection_ledger table: exit 0, flag true
    rc2 = obs_cli.main(["join-claims", "--obs-db", str(tmp_path / "ledger_obs.db"),
                        "--main-db", str(odd), "--now", NOW_ISO, "--json"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["main_claims_table_missing"] is True


def test_join_claims_rolled_no_raw_days(obs, tmp_path):
    eid = obs.insert_event(_event(NOW, session="s1"))
    obs.record_delivery(eid, injected_ids=["m1"], at=NOW + timedelta(minutes=1))
    # a rolled day with no raw rows inside the 7d window
    yday = model.add_days(DAY, -2)
    ev = _event(NOW - timedelta(days=2), session="s9")
    ev.day = yday
    obs.insert_event(ev)
    assert rollup.rollup_day(obs, yday, now=NOW) is not None
    conn = _raw_conn(tmp_path / "ledger_obs.db")
    conn.execute("DELETE FROM recall_event WHERE day = ?", (yday,))
    conn.commit()
    conn.close()
    main = tmp_path / "ledger.db"
    _mk_main(main, [("s1", "m1", _iso_s(NOW + timedelta(minutes=1)))])
    d = report.join_claims(obs, "7d", now=NOW, main_store=report.MainReader.from_path(main))
    assert d["rolled_no_raw_days"] == 1
    assert d["events"] == 1 and d["matched"] == 1


# -- §4 claim 3: quantile formula ---------------------------------------------


def test_linear_quantile_basics():
    assert linear_quantile([], 0.5) is None
    assert linear_quantile([42.0], 0.0) == 42.0
    assert linear_quantile([42.0], 0.95) == 42.0
    vals = [5.0, 1.0, 3.0, 3.0, 9.0]
    orig = list(vals)
    assert linear_quantile(vals, 0.0) == 1.0
    assert linear_quantile(vals, 1.0) == 9.0
    assert linear_quantile(vals, 0.5) == 3.0  # n=5 -> k=2 -> v[2]=3 (ties)
    assert linear_quantile(vals, 0.25) == 3.0  # k=1 -> v[1]=3
    assert linear_quantile(vals, 0.125) == 2.0  # k=0.5 -> 1 + (3-1)*0.5
    assert vals == orig  # input not mutated
    with pytest.raises(ValueError):
        linear_quantile([1.0], 1.5)
    with pytest.raises(ValueError):
        linear_quantile([1.0], -0.1)


def test_linear_quantile_n18_exact_values():
    vals = [1, 2, 3, 4, 5, 6, 7, 8, 74.0, 74.95, 90, 100, 110, 120, 130, 140, 150, 160]
    mixed = list(reversed(vals))  # unsorted input
    p50 = linear_quantile(mixed, 0.50)
    assert round(p50, 3) == 74.475  # k=8.5 -> mean of 9th/10th
    assert p50 == pytest.approx(74.475)
    p90 = linear_quantile(mixed, 0.90)
    assert p90 == pytest.approx(143.0)  # k=15.3: 140 + (150-140)*0.3
    p95 = linear_quantile(mixed, 0.95)
    assert p95 == pytest.approx(151.5)  # k=16.15: 150 + (160-150)*0.15
    # hand formula, bitwise
    k = 0.9 * 17
    assert p90 == vals[15] + (vals[16] - vals[15]) * (k - 15)
    k = 0.95 * 17
    assert p95 == vals[16] + (vals[17] - vals[16]) * (k - 16)


def test_hist_percentile_unchanged_and_not_the_linear_formula():
    hist = model.empty_hist("dur")
    for v in (1.5, 2.0, 7.0, 15.0, 120.0, 4000.0):
        model.hist_add(hist, v, "dur")
    val, is_open = model.hist_percentile(hist, "dur", 0.5)
    assert val is not None and is_open is False
    # bucket estimate != k=q*(n-1) on the raw values
    assert val != model.linear_quantile([1.5, 2.0, 7.0, 15.0, 120.0, 4000.0], 0.5)
    assert model.hist_percentile_est(hist, "dur", 0.5) == val
    # open-ended last bucket returns its lower edge with open=True
    big = model.empty_hist("dur")
    model.hist_add(big, 999999.0, "dur")
    bval, bopen = model.hist_percentile(big, "dur", 0.9)
    assert bopen is True and bval == 120000.0


def test_health_exact_quantiles_on_raw_window(tmp_path, capsys):
    obs = ObsStore(tmp_path / "ledger_obs.db", now=lambda: NOW)
    try:
        durs = [10.0, 20.0, 30.0, 40.0, 50.0]
        srs = [1.0, 2.0, 3.0, 4.0, 5.0]
        for i, (d, s) in enumerate(zip(durs, srs)):
            obs.insert_event(_event(NOW + timedelta(seconds=i), query=f"q{i}", dur=d, search=s))
        # issue #1 later adds "not e.matched_prefix" to the exact population;
        # this fixture has no short-circuit rows (matched_prefix == ""), so the
        # exact_n and exact values below stay bit-identical after that change.
        assert all(e.matched_prefix == "" for e in obs.raw_events_between(DAY, DAY))
        h = report.health(obs, "24h", now=NOW)
        assert h["quantile_method"] == "linear(k=q*(n-1))"
        lat = h["latency_ms"]
        assert lat["exact_basis"] == "raw" and lat["exact_note"] == ""
        assert lat["exact_n"] == 5
        assert lat["p50_exact"] == round(linear_quantile(durs, 0.50), 3)
        assert lat["p95_exact"] == round(linear_quantile(durs, 0.95), 3)
        assert h["search_ms"]["p50_exact"] == round(linear_quantile(srs, 0.50), 3)
        assert h["search_ms"]["p95_exact"] == round(linear_quantile(srs, 0.95), 3)
        # est fields stay untouched
        assert lat["p50_est"] is not None and lat["p95_est"] is not None

        # CLI json == dict; text prints exact values and the footnote
        obs_db = tmp_path / "ledger_obs.db"
        assert obs_cli.main(["health", "--obs-db", str(obs_db), "--now", NOW_ISO, "--json"]) == 0
        jout = json.loads(capsys.readouterr().out)
        assert jout["latency_ms"]["p50_exact"] == lat["p50_exact"]
        assert obs_cli.main(["health", "--obs-db", str(obs_db), "--now", NOW_ISO]) == 0
        text = capsys.readouterr().out
        assert f"p50_exact={lat['p50_exact']}" in text
        assert "quantile_method : p*_exact=linear k=q*(n-1) on raw values" in text
        assert "last bucket open" in text
    finally:
        obs.close()


def test_health_exact_none_when_window_contains_rolled_day(tmp_path):
    obs = ObsStore(tmp_path / "ledger_obs.db", now=lambda: NOW)
    try:
        for i in range(3):
            obs.insert_event(_event(NOW + timedelta(seconds=i), dur=10.0 + i, search=1.0 + i))
        yday = model.add_days(DAY, -1)
        ev = _event(NOW - timedelta(days=1), dur=5000.0, search=100.0)
        ev.day = yday
        obs.insert_event(ev)
        rolled = rollup.rollup_day(obs, yday, now=NOW)
        assert rolled is not None
        h = report.health(obs, "24h", now=NOW)
        lat = h["latency_ms"]
        assert lat["p50_exact"] is None and lat["p95_exact"] is None
        assert lat["exact_n"] is None
        assert lat["exact_basis"] == "none"
        assert lat["exact_note"] == "rolled_days_in_window"
        assert h["search_ms"]["p50_exact"] is None and h["search_ms"]["p95_exact"] is None
        # est values keep the old implementation's numbers (hist over raw+rolled)
        assert lat["p50_est"] is not None and lat["p95_est"] is not None
        md = report.render_health(h)
        assert "k=q*(n-1)" in md and "last bucket open" in md
        assert "p50_exact=-" in md
    finally:
        obs.close()


def test_cold_start_events_excluded_from_exact(tmp_path):
    obs = ObsStore(tmp_path / "ledger_obs.db", now=lambda: NOW)
    try:
        obs.insert_event(_event(NOW, dur=9000.0, search=50.0, cold=True))
        obs.insert_event(_event(NOW + timedelta(seconds=1), dur=10.0, search=1.0))
        obs.insert_event(_event(NOW + timedelta(seconds=2), dur=30.0, search=3.0))
        h = report.health(obs, "24h", now=NOW)
        lat = h["latency_ms"]
        assert lat["exact_n"] == 2
        assert lat["p50_exact"] == round(linear_quantile([10.0, 30.0], 0.50), 3)
        assert lat["p95_exact"] == round(linear_quantile([10.0, 30.0], 0.95), 3)
        assert h["cold_start"]["n"] == 1
    finally:
        obs.close()
