"""obs v1.3 tests: E18/E19/D1-D4 fixes — cap algorithm, rolled-window fidelity,
missing-term evidence, R9 live gating."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("agent.memory_provider")

from core.models import Evidence, TieredResult, TierTrace  # noqa: E402
from core.obs import model, report, rollup  # noqa: E402
from core.obs.model import build_event  # noqa: E402
from core.obs.store import ObsStore  # noqa: E402

BASE = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)


def _ev(mid: str, *, cov: float = 0.6, missing: tuple[str, ...] = ("织团", "队搞")) -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=1.0, content=f"text {mid}", kind="fact",
        tags=(), version=1, coverage=cov, missing_terms=missing, tier="project",
    )


def _event(dt: datetime, *, session: str = "s1", query: str = "检索 召回", injected: int = 1,
           candidates: int | None = None, origin: str = "live", dur: float = 5.0,
           cache: bool = False, corpus_missing: tuple[str, ...] = (),
           missing: tuple[str, ...] = ("织团", "队搞"), cand_missing: tuple[str, ...] | None = None):
    n_cand = candidates if candidates is not None else injected
    evs = [
        _ev(f"mem_{i}", missing=missing if i < injected else (cand_missing or missing))
        for i in range(n_cand)
    ]
    result = TieredResult(
        query=query,
        evidence=evs,
        tiers=[
            TierTrace("session", 2, 2, 4, 0, 0, 0, 0, [], 0.1),
            TierTrace("project", 3, 3, 4, n_cand, n_cand, 0, 0,
                      [e.memory_id for e in evs], 0.1),
        ],
        corpus_missing=tuple(corpus_missing),
        duration_ms=2.0,
    )
    return build_event(
        dt, session, query, evs[:injected], result,
        {"duration_ms": dur, "search_ms": 2.0, "source": "cache" if cache else "search"},
    )


def _seed(store: ObsStore, events, refs=()):
    for e in events:
        store.insert_event(e)
    for r in refs:
        store.insert_ref(**r)


TEMPLATE_QUERY = "Rules\n房间消息模板 织团 队搞 时候\nline3\nline4\n" + "模板噪声 " * 45


# -- D1: cap uses logical occupancy, stops when it fits, never drops today ----


def test_cap_stops_after_enough_days_and_keeps_the_rest(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        today_dt = BASE
        today = model.local_day(today_dt)
        days = [model.add_days(today, -k) for k in range(11, 0, -1)]  # 11 complete days before today
        events = []
        for d in days:
            day_dt = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=1)
            events.extend(_event(day_dt, injected=2, candidates=2) for _ in range(40))
        _seed(store, events)
        for d in days:
            assert rollup.rollup_day(store, d) is not None
        full_logical = store.logical_bytes()
        assert full_logical > 0

        # measure in a copy how much logical space dropping the 3 oldest days frees
        probe_path = tmp_path / "probe.db"
        src = sqlite3.connect(str(tmp_path / "obs.db"))
        dst = sqlite3.connect(str(probe_path))
        src.backup(dst)
        src.close()
        dst.close()
        probe = ObsStore(probe_path)
        try:
            for d in days[:3]:
                probe.delete_raw_day(d)
            cap = probe.logical_bytes()
        finally:
            probe.close()
        assert cap < full_logical

        out = rollup.enforce_retention(store, today, cap_bytes=cap)
        assert out["cap_dropped_days"] == days[:3]
        assert out["cap_overflow"] is False
        assert store.logical_bytes() <= cap
        remaining = sorted(d for d, _n, _m in store.raw_days())
        assert remaining == sorted(days[3:])
        assert store.count_events() == 8 * 40  # the other 8 days' raw rows are intact
        # every day (dropped or not) still has its rollup
        for d in days:
            assert store.daily_row(d)["events"] == 40
    finally:
        store.close()


def test_cap_never_deletes_today_and_flags_cap_overflow(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        today = model.local_day(BASE)
        _seed(store, [_event(BASE, injected=1) for _ in range(30)])
        out = rollup.enforce_retention(store, today, cap_bytes=1)
        assert out["cap_dropped_days"] == []
        assert out["cap_overflow"] is True
        assert out["expired_raw_days"] == []
        assert store.count_events() == 30  # today's raw survives
        assert store.get_meta("cap_overflow") == "1"
        # a later run with enough room clears the flag
        out2 = rollup.enforce_retention(store, today, cap_bytes=50 * 1024 * 1024)
        assert out2["cap_overflow"] is False
        assert store.get_meta("cap_overflow") == "0"
    finally:
        store.close()


# -- D2: rolled-only windows keep search_source / max_dur_ms ------------------


def test_rolled_window_reports_search_source_and_max_latency(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        days = [model.local_day(BASE - timedelta(days=k)) for k in range(1, 8)]
        events = []
        for i, d in enumerate(days):
            day_dt = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=1)
            for j in range(12):
                events.append(_event(day_dt, injected=1, cache=(j % 3 == 0), dur=10.0 + (i * 12 + j) % 7))
        _seed(store, events)
        for d in days:
            rollup.rollup_day(store, d)
        h = report.health(store, "7d", now=BASE + timedelta(hours=1))
        assert h["rolled_days"] == 7 and h["raw_days"] == 0
        assert h["events"] == 84
        assert h["search_source"]["cache"] == 28
        assert h["search_source"]["search"] == 56
        assert h["search_source"]["cache"] + h["search_source"]["search"] == h["events"]
        assert h["latency_ms"]["max"] is not None and h["latency_ms"]["max"] >= 10.0
        text = report.render_health(h)
        assert "cache=28 / search=56" in text
        lat_line = [ln for ln in text.splitlines() if ln.startswith("latency_ms")][0]
        assert "max=-" not in lat_line  # warm-only max is present even in a rolled window
    finally:
        store.close()


# -- D3: 30d window exact (no 14-day numerator / 30-day denominator) ----------


def test_30d_window_template_and_ref_metrics_are_exact(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        today = model.local_day(BASE)
        old = model.add_days(today, -25)  # raw will expire, rollup stays
        mid = model.add_days(today, -20)
        old_dt = datetime.strptime(old, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=1)
        mid_dt = datetime.strptime(mid, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=1)
        events = []
        events += [_event(old_dt, query=TEMPLATE_QUERY, injected=0, candidates=0, missing=("织团", "队搞")) for _ in range(30)]
        events += [_event(BASE, query=TEMPLATE_QUERY, injected=0, candidates=0, missing=("织团", "队搞")) for _ in range(30)]
        # 10 non-template events with residual missing terms on another rolled day
        events += [_event(mid_dt, query="普通 查询", injected=1, candidates=1, missing=("时候",)) for _ in range(10)]
        refs = [
            {"session_id": "s1", "memory_id": "mem_0", "signal": "lexical_reuse", "overlap_n": 2},
            {"session_id": "s1", "memory_id": "mem_0", "signal": "lexical_reuse", "overlap_n": 2},
            {"session_id": "s1", "memory_id": "mem_1", "signal": "searched_again", "overlap_n": 1},
        ]
        _seed(store, events)
        store._now = lambda: mid_dt  # observe_ref rows land on the rolled day
        _seed(store, (), refs)
        out = rollup.maintenance(store, now=BASE + timedelta(hours=1))
        assert out["errors"] == []
        # raw for the old day is gone, its rollup is not
        raw_days = [d for d, _n, _m in store.raw_days()]
        assert old not in raw_days and mid not in raw_days

        h = report.health(store, "30d", now=BASE + timedelta(hours=1))
        assert h["events"] == 70
        assert h["rolled_days"] == 2 and h["raw_days"] == 1
        # template metrics use the SAME basis as events (30d), not the raw subset
        d_old, d_mid = store.daily_row(old), store.daily_row(mid)
        assert d_old["multiline_n"] == 30 and d_mid["multiline_n"] == 0
        assert h["multiline_n"] == 60
        assert h["multiline_zero_hit"] == pytest.approx(1.0)
        assert d_old["missing_occ_n"] == 0 and d_mid["missing_occ_n"] == 10
        assert h["template_missing_share"] == pytest.approx(0.0)  # 0 template missing terms
        # add template events WITH residual missing terms to exercise the ratio
        more = [_event(BASE, query=TEMPLATE_QUERY, injected=1, candidates=1, missing=("织团",))
                for _ in range(30)]
        _seed(store, more)
        h2 = report.health(store, "30d", now=BASE + timedelta(hours=1))
        # 100 events: 30 old template + 30 today template zero-hit + 30 today template
        # injected (1 residual term each) + 10 mid normal (1 residual term each)
        assert h2["events"] == 100
        assert h2["multiline_n"] == 90
        assert h2["n_terms"] == 40
        assert h2["template_missing_share"] == pytest.approx(0.75)  # 30 template / 40 occ
        # ref(proxy) survives raw expiry of the rolled day
        assert h["ref_proxy"]["lexical_reuse"] == 2
        assert h["ref_proxy"]["searched_again"] == 1
        assert h["ref_proxy"]["memories_touched"] == 2
        assert h["corpus_missing"] == []
    finally:
        store.close()


# -- D4: corpus_missing / missed_json evidence --------------------------------


def test_zero_hit_template_window_has_corpus_missing_and_missed_terms(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        zero_events = [
            _event(BASE, query=TEMPLATE_QUERY, injected=0, candidates=0,
                   corpus_missing=("统计词", "罕见词"))
            for _ in range(30)
        ]
        _seed(store, zero_events)
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["events"] == 30
        assert h["top_missing"] == [] and h["n_terms"] == 0  # nothing was injected
        assert h["corpus_missing"] == [["统计词", 30], ["罕见词", 30]]
        assert h["n_corpus_terms"] == 60
        text = report.render_health(h)
        assert "corpus_missing" in text and "统计词×30" in text

        # already-injected candidates -> their missing terms land in missed_json
        store2 = ObsStore(tmp_path / "obs2.db")
        try:
            claimed = [
                _event(BASE, query="被 拦掉", injected=1, candidates=3,
                       missing=("残词",), cand_missing=("被拒词", "另一词"))
                for _ in range(30)
            ]
            _seed(store2, claimed)
            daily = rollup.RollupDay.build(model.local_day(BASE), claimed, [])
            assert daily["missing_occ_n"] > 0
            assert "被拒词" in daily["missing_terms"]
            assert daily["corpus_missing_terms"] == {}
            h2 = report.health(store2, "24h", now=BASE + timedelta(hours=1))
            assert any(t == "被拒词" for t, _c in h2["top_missing"])
            # corpus_missing terms are NOT folded into top_missing (E19)
            assert all(t != "统计词" for t, _c in h2["top_missing"])
        finally:
            store2.close()
    finally:
        store.close()


# -- E20: R9 is live-gated like R8 -------------------------------------------


def test_r9_live_gate_and_v2_proxy_hold(tmp_path):
    """E20 live gate stays; E29-3 disables the ref-driven rules until v2."""
    store = ObsStore(tmp_path / "obs.db")
    try:
        evs = []
        for i in range(12):
            for k in range(5):
                ev = _event(BASE + timedelta(seconds=k), injected=1, candidates=1, origin="replay")
                ev.items = [{"id": f"mem_r{i}", "ver": 1, "tier": "project", "score": 1.0,
                             "coverage": 0.6, "missing": []}]
                ev.query_hash = f"hash{i}"
                evs.append(ev)
        _seed(store, evs)
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1), origins=("replay",))
        assert adv["live_only_rules_skipped"] == ["R8", "R9"]
        assert adv["ref_rules_disabled"] == ["R6", "R9"]
        live = {"R4", "R6", "R8", "R9"}
        assert not (live & {it["rule"] for it in adv["items"]})

        # same events as live -> live_only_rules_skipped is gone, R6/R9 still off
        live_events = []
        for e in evs:
            e2 = _event(BASE + timedelta(seconds=1), injected=1, candidates=1)
            e2.items = e.items
            e2.query_hash = e.query_hash
            live_events.append(e2)
        store2 = ObsStore(tmp_path / "obs2.db")
        try:
            _seed(store2, live_events)
            adv2 = report.advice(store2, "24h", now=BASE + timedelta(hours=1))
            rules = {it["rule"] for it in adv2["items"]}
            assert "live_only_rules_skipped" not in adv2
            assert adv2["ref_rules_disabled"] == ["R6", "R9"]
            assert "R9" not in rules and "R6" not in rules
            assert "note : ref(proxy) is a provisional proxy (O1 pending)" in report.render_advice(adv2)
        finally:
            store2.close()
    finally:
        store.close()


def test_e29_dur_buckets_seconds_scale_and_open_flag(tmp_path):
    """E29-1/E30-1: 6700ms -> 5-10s bucket; 80s -> 60-120s; >120s -> open lower bound."""
    store = ObsStore(tmp_path / "obs.db")
    try:
        evs = [_event(BASE, injected=1, dur=6700.0) for _ in range(30)]
        _seed(store, evs)
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert 5000.0 <= h["latency_ms"]["p95_est"] < 10000.0
        assert h["latency_ms"]["p95_open"] is False and h["latency_ms"]["p50_open"] is False
        assert h["latency_ms"]["max"] == 6700.0
        daily = rollup.RollupDay.build(model.local_day(BASE), evs, [])
        assert len(daily["dur_hist"]) == 17
        assert daily["dur_hist"][12] == 30  # [5000,10000)
    finally:
        store.close()

    # E30-1: the 80s cold-start reading lands in 60-120s, no longer open
    store2 = ObsStore(tmp_path / "obs2.db")
    try:
        evs = [_event(BASE, injected=1, dur=80000.0) for _ in range(30)]
        _seed(store2, evs)
        h = report.health(store2, "24h", now=BASE + timedelta(hours=1))
        assert 60000.0 <= h["latency_ms"]["p95_est"] < 120000.0
        assert h["latency_ms"]["p95_open"] is False
        daily = rollup.RollupDay.build(model.local_day(BASE), evs, [])
        assert daily["dur_hist"][15] == 30  # (60000,120000]
    finally:
        store2.close()

    # open bucket (>120s) -> lower bound + *_open True + text render
    store3 = ObsStore(tmp_path / "obs3.db")
    try:
        evs = [_event(BASE, injected=1, dur=200000.0) for _ in range(30)]
        _seed(store3, evs)
        h = report.health(store3, "24h", now=BASE + timedelta(hours=1))
        assert h["latency_ms"]["p95_est"] == 120000.0 and h["latency_ms"]["p95_open"] is True
        assert h["latency_ms"]["p50_open"] is True
        line = [ln for ln in report.render_health(h).splitlines() if ln.startswith("latency_ms")][0]
        assert "p95_est=≥120000" in line
        adv = report.advice(store3, "24h", now=BASE + timedelta(hours=1))
        assert any("lower bound (open bucket)" in n for n in adv["notes"])
    finally:
        store3.close()


def test_e30_cold_start_excluded_from_latency_but_counted(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        cold = _event(BASE, injected=1, dur=80000.0)
        cold.cold_start = 1
        warm = [_event(BASE, injected=1, dur=5000.0) for _ in range(29)]
        evs = [cold] + warm
        _seed(store, evs)
        daily = rollup.RollupDay.build(model.local_day(BASE), evs, [])
        assert daily["events"] == 30 and daily["hit_rate"] == 1.0  # cold still counted as a call
        assert sum(daily["dur_hist"]) == 29 and daily["dur_hist"][15] == 0
        assert daily["cold_n"] == 1 and daily["cold_max_ms"] == 80000.0
        assert daily["max_dur_ms"] == 5000.0

        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["events"] == 30 and h["hit_rate"] == 1.0
        assert h["latency_ms"]["max"] == 5000.0  # warm-only
        assert h["latency_ms"]["p95_est"] < 10000.0
        assert h["cold_start"] == {"n": 1, "max": 80000.0}
        assert "cold_start      : n=1  max=80000.0" in report.render_health(h)
    finally:
        store.close()


def test_e30_additive_columns_migrate_in_place(tmp_path):
    """E30-4: a deployed sidecar missing only additive columns migrates, keeps rows."""
    from core.obs.api import ObsRecorder

    path = tmp_path / "obs.db"
    seed = ObsRecorder(path)
    assert seed.record_recall(_event(BASE, injected=1)) is not None
    seed.close()
    # simulate the pre-E30 file: drop the additive columns, keep everything else
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE recall_event DROP COLUMN cold_start")
    conn.execute("ALTER TABLE obs_daily DROP COLUMN cold_n")
    conn.execute("ALTER TABLE obs_daily DROP COLUMN cold_max_ms")
    conn.commit()
    conn.close()

    rec = ObsRecorder(path)
    got = rec.record_recall(_event(BASE, injected=2))
    assert got is not None and rec.suppressed == 0 and rec.degraded is False
    obs = ObsStore(path)
    try:
        assert obs.get_meta("schema_version") == "1"
        cols = {r[1] for r in obs._conn.execute("PRAGMA table_info(recall_event)").fetchall()}
        assert "cold_start" in cols
        eccols = {r[1] for r in obs._conn.execute("PRAGMA table_info(obs_daily)").fetchall()}
        assert {"cold_n", "cold_max_ms"} <= eccols
        assert len(obs.all_events()) == 2  # the pre-E30 row survived
        h = report.health(obs, "24h", now=BASE + timedelta(hours=1))
        assert h["events"] == 2 and h["cold_start"]["n"] == 0
    finally:
        obs.close()
        rec.close()


def test_e29_bad_queries_five_len_buckets_and_worst_cell(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        long_q = "模板噪声 " * 130  # ~650 chars, multiline via prefix
        long_q = "Rules\n模板噪声 织团\nline3\nline4\n" + long_q
        mid_q = TEMPLATE_QUERY  # ~270 chars -> 200-600 bucket
        events = ([_event(BASE, query=long_q, injected=0, candidates=0) for _ in range(10)]
                  + [_event(BASE, query=mid_q, injected=0, candidates=0) for _ in range(10)])
        _seed(store, events)
        bq = report.bad_queries(store, "24h", now=BASE + timedelta(hours=1))
        labels = [b["bucket"] for b in bq["dims"]["len"]]
        assert labels == ["≤20", "20-80", "80-200", "200-600", ">600"]
        by = {b["bucket"]: b for b in bq["dims"]["len"]}
        assert by[">600"]["n"] == 10 and by["200-600"]["n"] == 10
        wc = bq["worst_cell"]
        assert wc["cell"] == "len>600 × multiline" and wc["n"] == 10
        assert wc["sample_hash"] == events[0].query_hash
    finally:
        store.close()


# -- provider end-to-end: corpus_missing / missed_json actually flow ---------


def test_provider_events_capture_corpus_missing_and_missed_json(tmp_path, monkeypatch):
    import json

    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                 agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha",
                 resumed=False, message_count=0)
    try:
        json.loads(p.handle_tool_call("memory_add", {
            "kind": "decision", "tags": ["project:alpha"],
            "text": "决策：检索召回使用 tiered_search 四层漏斗并保留 carry_over 续传",
        }))
        p.prefetch("tiered_search 四层漏斗 zzzneverappears", session_id="s1")
        p.prefetch("tiered_search 四层漏斗 zzzneverappears", session_id="s1")
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            events = obs.all_events()
            refs = obs.raw_refs_between("2020-01-01", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        finally:
            obs.close()
        assert len(events) == 2
        first, second = events
        # tokenizer normalises/stems the OOV word, so match on the shared prefix
        assert any("zzzneverappear" in t for t in first.corpus_missing), first.corpus_missing
        # second prefetch: the only candidate is already claimed -> items empty,
        # its missing term lands in missed_json and iter_terms picks it up
        assert second.items == [] and second.candidates == 1 and second.count == 0
        assert any("zzzneverappear" in t for t in second.missed), second.missed
        assert list(model.iter_terms(second)) == second.missed
        assert isinstance(refs, list)
    finally:
        p.shutdown()


def _stale_sidecar(path) -> None:
    """An old sidecar: schema_version=1, recall_event lacks E16/E19 columns."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE obs_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO obs_meta VALUES ('schema_version','1')")
    conn.execute(
        "CREATE TABLE recall_event (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
        " day TEXT NOT NULL, session_id TEXT NOT NULL, profile TEXT, project TEXT,"
        " query_hash TEXT NOT NULL, query_trim TEXT NOT NULL, query_len INTEGER NOT NULL,"
        " query_terms INTEGER NOT NULL, count INTEGER NOT NULL, candidates INTEGER NOT NULL,"
        " skipped_ledger INTEGER NOT NULL, coverage_min REAL, coverage_max REAL,"
        " outcome TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', duration_ms REAL NOT NULL,"
        " search_ms REAL NOT NULL, search_source TEXT NOT NULL DEFAULT 'search',"
        " tiers_json TEXT NOT NULL, items_json TEXT NOT NULL, corpus_missing_json TEXT NOT NULL"
        " DEFAULT '[]', origin TEXT NOT NULL DEFAULT 'live')"
    )
    conn.execute("INSERT INTO recall_event (ts, day, session_id, query_hash, query_trim,"
                 " query_len, query_terms, count, candidates, skipped_ledger, outcome,"
                 " duration_ms, search_ms, tiers_json, items_json) VALUES"
                 " ('2026-12-25T09:00:00.000Z','2026-12-25','s1','h','q',1,1,1,1,0,'ok',1,1,'[]','[]')")
    conn.commit()
    conn.close()


def test_stale_sidecar_fails_loudly_every_time_and_file_is_untouched(tmp_path):
    """E24-1: stale latch; every write reports stale (never 'closed database')."""
    import hashlib

    from core.obs.api import ObsRecorder

    path = tmp_path / "obs.db"
    _stale_sidecar(path)
    before = hashlib.sha256(path.read_bytes()).hexdigest()

    rec = ObsRecorder(path)
    for i in range(1, 4):
        assert rec.record_recall(_event(BASE, injected=1)) is None
        assert rec.suppressed == i, (i, rec.last_error)
        assert "stale obs schema" in rec.last_error and "delete" in rec.last_error
        assert "closed database" not in rec.last_error
        if i == 2:
            block = rec.stats_block({"batches": 0, "rows": 0, "anchored_batches": 0,
                                     "anchored_rows": 0, "pending_rows": 0})
            assert block["degraded"] is True and block["suppressed_writes"] == 2
            assert "closed database" not in rec.last_error
    # reads never count as lost events (E24-2)
    block = rec.stats_block({})
    assert block["suppressed_writes"] == 3 and block["degraded"] is True
    # the store latched: no re-open, handle never published, file byte-identical
    assert rec._store.stale is True and rec._store._conn is None
    assert rec._store.check() == rec._store.open_error
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    rec.close()


def test_cli_refuses_stale_sidecar_without_traceback(tmp_path, capsys):
    from core.obs import cli

    path = tmp_path / "obs.db"
    _stale_sidecar(path)
    import hashlib

    before = hashlib.sha256(path.read_bytes()).hexdigest()
    rc = cli.main(["health", "--obs-db", str(path), "--now", "2026-12-25T10:00:00+00:00"])
    captured = capsys.readouterr()
    assert rc != 0
    assert "stale obs schema" in captured.err and "delete" in captured.err
    assert "Traceback" not in captured.err and captured.out == ""
    rc2 = cli.main(["maintenance", "--obs-db", str(path)])
    captured2 = capsys.readouterr()
    assert rc2 != 0
    assert "stale obs schema" in captured2.err and "Traceback" not in captured2.err
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_bad_queries_bucket_flag_gated_with_low_sample(tmp_path):
    """E23-2: flag keeps the min_events gate, low_sample surfaces the signal."""
    store = ObsStore(tmp_path / "obs.db")
    try:
        small = [_event(BASE, query=TEMPLATE_QUERY, injected=0, candidates=0) for _ in range(12)]
        _seed(store, small)
        bq = report.bad_queries(store, "24h", now=BASE + timedelta(hours=1))
        tpl = {b["bucket"]: b for b in bq["dims"]["template"]}
        mb = tpl["multiline(≥3 行)"]
        assert mb["n"] == 12 and mb["zero_hit"] == 1.0
        assert mb["flag"] is False and mb["low_sample"] is True
        assert bq["worst_cell"]["n"] == 12  # worst_cell is descriptive, never gated
        text = report.render_bad_queries(bq)
        assert "(low_sample n=12)" in text and "← flag" not in text
    finally:
        store.close()

    store2 = ObsStore(tmp_path / "obs2.db")
    try:
        big = [_event(BASE, query=TEMPLATE_QUERY, injected=0, candidates=0) for _ in range(30)]
        _seed(store2, big)
        bq2 = report.bad_queries(store2, "24h", now=BASE + timedelta(hours=1))
        mb2 = {b["bucket"]: b for b in bq2["dims"]["template"]}["multiline(≥3 行)"]
        assert mb2["n"] == 30 and mb2["low_sample"] is False and mb2["flag"] is True
        text2 = report.render_bad_queries(bq2)
        assert "[dim=template] multiline(≥3 行): n=30 hit=0.00 zero=1.00 cov=- ← flag" in text2
    finally:
        store2.close()
