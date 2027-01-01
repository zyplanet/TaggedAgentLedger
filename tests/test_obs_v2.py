"""obs v2 tests: rollup, retention/cap, reports (Q1-Q4), ref signals, CLI, cron hook."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("agent.memory_provider")

from adapter.provider import LedgerProvider  # noqa: E402
from core.models import Evidence, TieredResult, TierTrace  # noqa: E402
from core.obs import model, report, rollup  # noqa: E402
from core.obs.api import ObsRecorder  # noqa: E402
from core.obs.model import build_event  # noqa: E402
from core.obs.store import ObsStore  # noqa: E402

BASE = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)


def _ev(mid: str, *, tier: str = "project", cov: float = 0.6,
        missing: tuple[str, ...] = ("织团", "队搞")) -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=1.0, content=f"text {mid}", kind="fact",
        tags=(), version=1, coverage=cov, missing_terms=missing, tier=tier,
    )


def _event(dt: datetime, *, session: str = "s1", query: str = "检索 召回", injected: int = 1,
           candidates: int | None = None, tiers: list[TierTrace] | None = None,
           origin: str = "live", error: str = "", dur: float = 5.0, search: float = 2.0,
           origin_cache: bool = False):
    evs = [_ev(f"mem_{i}", tier="project") for i in range(candidates if candidates is not None else injected)]
    result = TieredResult(
        query=query,
        evidence=evs,
        tiers=tiers if tiers is not None else [
            TierTrace("session", 2, 2, 4, 0, 0, 0, 0, [], 0.1),
            TierTrace("project", 3, 3, 4, len(evs), len(evs), 0, 0,
                      [e.memory_id for e in evs], 0.1),
        ],
        duration_ms=search,
    )
    return build_event(
        dt, session, query, evs[:injected], result,
        {"duration_ms": dur, "search_ms": search, "source": "cache" if origin_cache else "search"},
        error, origin=origin,
    )


def _seed_store(store: ObsStore, events, refs=()) -> None:
    for e in events:
        store.insert_event(e)
    for r in refs:
        store.insert_ref(**r)


# -- rollup -----------------------------------------------------------------


def test_rollup_day_build_metrics_and_zero_hit_split(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    day = "2026-12-25"
    try:
        events = [
            _event(BASE, injected=2, candidates=2, query="检索 召回"),
            _event(BASE + timedelta(minutes=1), injected=0, candidates=0, query="没有命中"),
            _event(BASE + timedelta(minutes=2), injected=0, candidates=3, query="检索 召回"),
            _event(BASE + timedelta(minutes=3), query="错误 查询", injected=0, candidates=0,
                   error="ValueError: boom"),
        ]
        events[2].skipped_ledger = 3  # all candidates already injected
        refs = [
            {"session_id": "s1", "memory_id": "mem_0", "signal": "lexical_reuse", "overlap_n": 2,
             "ts": "2026-12-25T09:05:00.000Z", "day": day},
        ]
        daily = rollup.RollupDay.build(day, events, refs, now=BASE + timedelta(hours=1))
        assert daily["events"] == 4
        assert daily["ok_n"] == 1 and daily["empty_n"] == 2 and daily["error_n"] == 1
        assert daily["dedup_empty_n"] == 1
        assert daily["zero_hit_rate"] == pytest.approx(0.25)  # only count=0 & candidates=0
        assert daily["hit_rate"] == pytest.approx(0.25)
        assert daily["injected_n"] == 2
        assert sum(daily["count_hist"]) == 4
        assert sum(daily["coverage_hist"]) == 1  # only injected events carry coverage
        assert sum(daily["dur_hist"]) == 4 and sum(daily["search_dur_hist"]) == 4
        assert daily["repeat_query_n"] == 1  # second "检索 召回" in the same session/day
        assert daily["tier_funnel"]["project"]["kept"] == 5  # 2 + 0 + 3 + 0 (pre-claim kept, C1)
        assert daily["drop_reason"]["already_injected"] == 3  # event 3: 3 candidates, all claimed
        # 2 from the injected items' residual missing + 1 from missed_json
        # (the 3 already-claimed candidates carry the same missing term, E19)
        assert daily["missing_terms"]["织团"] == 3
        assert daily["ref_rows"] == 1 and daily["ref_memories"] == 1
        assert daily["memory_day"]["mem_0"]["injected_n"] == 1
        assert daily["memory_day"]["mem_0"]["ref_n"] == 1
        assert daily["top_queries"][0][0] == events[0].query_hash

        # E13: replay/fixture rows never enter the rollup
        mixed = events + [_event(BASE, origin="replay"), _event(BASE, origin="fixture")]
        assert rollup.RollupDay.build(day, mixed, refs)["events"] == 4
        # rows from another day are ignored too
        assert rollup.RollupDay.build(day, [_event(BASE + timedelta(days=1))], refs)["events"] == 0
    finally:
        store.close()


def test_rollup_persist_is_idempotent_and_seq_counts_recomputes(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        _seed_store(store, [_event(BASE, injected=2, candidates=2)])
        day = "2026-12-25"
        first = rollup.rollup_day(store, day, now=BASE)
        assert first["rollup_seq"] == 1
        row = store.daily_row(day)
        assert row["events"] == 1 and row["rollup_seq"] == 1
        again = rollup.rollup_day(store, day, now=BASE)
        assert again["rollup_seq"] == 2
        row2 = store.daily_row(day)
        assert row2["rollup_seq"] == 2
        assert row2["events"] == 1 and row2["injected_n"] == 2  # replaced, not accumulated
    finally:
        store.close()


def test_30_day_simulation_retention_cap_and_live_only(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        start = BASE - timedelta(days=29)
        events = []
        for d in range(30):
            for i in range(2):
                events.append(_event(start + timedelta(days=d, minutes=i), injected=1, candidates=1))
            events.append(_event(start + timedelta(days=d), injected=1, candidates=1, origin="replay"))
        _seed_store(store, events)
        day30 = BASE + timedelta(hours=1)
        out = rollup.maintenance(store, now=day30)
        assert out["errors"] == []
        # 29 complete days (today is 2026-12-25, which is never rolled up)
        assert len(out["rolled"]) == 29

        # raw keeps 14 calendar days (today + 13 before); replay rows expire with raw
        raw_days = [d for d, _n, _m in store.raw_days()]
        today = model.local_day(day30)
        assert raw_days == sorted(raw_days)
        assert raw_days[0] == model.add_days(today, -13)
        assert all(d >= model.add_days(today, -13) for d in raw_days)
        assert len(raw_days) == 14

        # obs_daily keeps all 30 rolled days; replay never counted (2 live + 1 replay -> 2)
        rolled = store.daily_rows("2026-11-25", "2026-12-31")
        assert len(rolled) == 29
        assert all(r["events"] == 2 for r in rolled)
        assert all(r["rollup_seq"] == 1 for r in rolled)
        assert len(store.memory_day_rows("2026-11-25", "2026-12-31")) == 29

        # idempotent: second maintenance does not re-roll or bump rollup_seq
        out2 = rollup.maintenance(store, now=day30)
        assert out2["rolled"] == []
        assert all(r["rollup_seq"] == 1 for r in store.daily_rows("2026-11-25", "2026-12-31"))

        # 20MB-style cap: tiny cap drops the earliest raw day only, obs_daily intact
        oldest_raw = raw_days[0]
        out3 = rollup.enforce_retention(store, today, cap_bytes=1)
        assert out3["cap_dropped_days"][0] == oldest_raw
        remaining = [d for d, _n, _m in store.raw_days()]
        assert oldest_raw not in remaining
        assert store.daily_row(oldest_raw) is not None
        assert store.daily_row(oldest_raw)["events"] == 2
    finally:
        store.close()


def test_window_does_not_double_count_across_rollup_boundary(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        day1, day2 = BASE, BASE + timedelta(days=1)
        _seed_store(store, [_event(day1, injected=1) for _ in range(3)] + [_event(day2, injected=1) for _ in range(2)])
        rollup.rollup_day(store, model.local_day(day1), now=day2)
        now = day2 + timedelta(hours=1)
        d = report.health(store, "7d", now=now)
        assert d["events"] == 5  # 3 from obs_daily + 2 from raw, not 8
        assert d["rolled_days"] == 1 and d["raw_days"] == 1
    finally:
        store.close()


# -- Q1/Q4 ------------------------------------------------------------------


def test_advice_insufficient_window_below_min_events(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        _seed_store(store, [_event(BASE, injected=0, candidates=0) for _ in range(5)])
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        assert adv["status"] == "insufficient_window"
        assert adv["events"] == 5 and adv["min_events"] == 30 and adv["items"] == []
        h = report.health(store, "24h", now=BASE + timedelta(hours=1))
        assert h["verdict"].startswith("insufficient_window")
        assert "insufficient_window" in report.render_advice(adv)
    finally:
        store.close()


def _replay_fixture_events(now: datetime, n: int = 36):
    """36 events that must trip R1 (budget), R3 (template query), R5 (dup)."""
    events = []
    template_query = "Rules\n房间消息模板 织团 队搞 时候\nline3\nline4\n" + "房间消息模板 织团 队搞 时候 " * 30
    for i in range(n):
        if i < 12:
            # zero-hit template query: no tier kept anything, so the event's
            # pre-admit candidates is 0 too (C1: candidates == sum(tier.kept)).
            tiers = [
                TierTrace("session", 2, 2, 5, 0, 0, 0, 0, [], 0.1),
                TierTrace("profile", 3, 3, 6, 0, 0, 0, 0, [], 0.1),
            ]
            ev = _event(now, query=template_query, injected=0, candidates=0, tiers=tiers, origin="replay")
        elif i < 24:
            # budget cut + cross-tier duplicate on one tier: trace candidates 5
            # == kept 3 + dup 1 + budget_cut 1 (the identity is now a real check).
            tiers = [
                TierTrace("session", 2, 2, 5, 0, 0, 0, 0, [], 0.1),
                TierTrace("project", 3, 3, 6, 5, 3, 1, 0, ["m0", "m1", "m2"], 0.1, 1),
            ]
            ev = _event(now, query=f"dup {i}", injected=1, candidates=3, tiers=tiers, origin="replay")
        else:
            ev = _event(now, query=f"normal {i}", injected=1, candidates=1, origin="replay")
        events.append(ev)
    return events


def test_advice_flags_r1_r3_r5_from_replay_events(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        events = _replay_fixture_events(BASE)
        _seed_store(store, events)
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1), origins=("replay",))
        rules = {it["rule"]: it for it in adv["items"]}
        assert "R1" in rules and "R3" in rules and "R5" in rules, rules.keys()
        assert rules["R1"]["evidence"]["tier"] == "project"
        assert rules["R1"]["measured"]["rate"] >= 0.10
        assert rules["R5"]["measured"]["duplicate"] > 0
        assert rules["R3"]["evidence"][0]["query_hash"]  # sample carries a hash
        # replay data stays out of obs_daily (E13)
        rollup.rollup_day(store, model.local_day(BASE))
        assert store.daily_row(model.local_day(BASE)) is None
        bq = report.bad_queries(store, "24h", now=BASE + timedelta(hours=1), origins=("replay",))
        wc = bq["worst_cell"]
        assert wc is not None and wc["n"] == 12
        template_hash = events[0].query_hash
        assert wc["sample_hash"] == template_hash
        tpl = {b["bucket"]: b for b in bq["dims"]["template"]}
        assert tpl["multiline(≥3 行)"]["n"] == 12 and tpl["multiline(≥3 行)"]["zero_hit"] == 1.0
    finally:
        store.close()


def test_r7_relative_baseline_and_env_override(tmp_path, monkeypatch):
    store = ObsStore(tmp_path / "obs.db")
    try:
        # 7 prior days at ~5ms p50
        for d in range(7, 0, -1):
            day_dt = BASE - timedelta(days=d)
            evs = [_event(day_dt, injected=1, dur=5.0, search=2.0) for _ in range(4)]
            _seed_store(store, evs)
            assert rollup.rollup_day(store, model.local_day(day_dt), now=day_dt + timedelta(hours=1))
        # window day: 30 events with p95 in the 500-1000ms bucket
        evs = [_event(BASE, injected=1, dur=700.0, search=650.0) for _ in range(30)]
        _seed_store(store, evs)
        monkeypatch.delenv(model.ENV_R7_MS, raising=False)
        adv = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        r7 = next(it for it in adv["items"] if it["rule"] == "R7")
        assert r7["measured"]["baseline_source"] == "7d_median"
        assert r7["measured"]["baseline_ms"] == pytest.approx(3.5, abs=1.0)  # 5ms bucket, interpolated p50
        assert r7["measured"]["ratio"] >= 2.0

        # env absolute override: set it high so R7 does not fire
        monkeypatch.setenv(model.ENV_R7_MS, "100000")
        adv2 = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        assert "R7" not in {it["rule"] for it in adv2["items"]}
        # ... and low enough that it fires from env
        monkeypatch.setenv(model.ENV_R7_MS, "100")
        adv3 = report.advice(store, "24h", now=BASE + timedelta(hours=1))
        r7b = next(it for it in adv3["items"] if it["rule"] == "R7")
        assert r7b["measured"]["baseline_source"] == "env"
    finally:
        store.close()


def test_health_render_contains_frozen_lines(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        _seed_store(store, _replay_fixture_events(BASE))
        h = report.health(store, "24h", now=BASE + timedelta(hours=1), origins=("replay",))
        text = report.render_health(h)
        for needle in ("events", "hit_rate", "zero_hit=", "dedup_empty=", "search_source",
                       "latency_ms", "drop_reason", "tier_funnel", "top_missing", "verdict"):
            assert needle in text, needle
        assert h["search_source"]["search"] + h["search_source"]["cache"] == 36
    finally:
        store.close()


# -- provider ref signals + summary + CLI -----------------------------------


def _init(provider: LedgerProvider, **overrides):
    kwargs = {
        "hermes_home": "C:/scratch/profiles/dev", "platform": "cli", "agent_context": "primary",
        "agent_workspace": "hermes", "cwd": "C:/work/alpha", "resumed": False, "message_count": 0,
    }
    kwargs.update(overrides)
    provider.initialize("s1", **kwargs)
    return provider


def _call(provider: LedgerProvider, name: str, args: dict):
    return json.loads(provider.handle_tool_call(name, args))


def test_proxy_ref_signals_and_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        text = "决策：检索召回使用 tiered_search 四层漏斗，预算 12/12 并保留 carry_over 续传机制"
        _call(p, "memory_add", {"kind": "decision", "tags": ["project:alpha"], "text": text})
        import time as _pt2

        _end2 = _pt2.time() + 5
        while not p._obs_df and _pt2.time() < _end2:
            _pt2.sleep(0.02)  # df builds in the background after initialize
        query = "检索召回 tiered_search 四层漏斗 预算 carry_over"
        out = p.prefetch(query, session_id="s1")
        assert out
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            ev = obs.all_events()[0]
            import time as _pt

            _end = _pt.time() + 5
            while not p._obs_df and _pt.time() < _end:
                _pt.sleep(0.02)
            assert p._obs_df, "df cache built in background after initialize"
            # lexical_reuse: a new turn reusing >=2 rare words of the injected item
            p.sync_turn(text, "好的", session_id="s1")
            refs = obs.raw_refs_between("2020-01-01", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            reuse = [r for r in refs if r["signal"] == "lexical_reuse"]
            assert reuse and reuse[0]["memory_id"] == ev.items[0]["id"]
            assert reuse[0]["overlap_n"] >= 2 and reuse[0]["event_id"] is not None
            # searched_again: searching for what was just injected
            _call(p, "memory_search", {"query": query})
            refs = obs.raw_refs_between("2020-01-01", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            assert any(r["signal"] == "searched_again" for r in refs)
        finally:
            obs.close()
        # summary block inside memory_stats.obs
        obs_block = _call(p, "memory_stats", {})["obs"]
        assert obs_block["events"] == 1 and obs_block["hit_rate"] == 1.0
        assert obs_block["advice_status"] == "insufficient_window"
        assert obs_block["search_source"]["search"] == 1
        assert obs_block["skipped_prefetch"] == 0
        # blank query bumps skipped_prefetch and creates no event (E2)
        p.prefetch("   ", session_id="s1")
        obs_block2 = _call(p, "memory_stats", {})["obs"]
        assert obs_block2["skipped_prefetch"] == 1 and obs_block2["events"] == 1
    finally:
        p.shutdown()


def _lock_held(lock) -> bool:
    """True when the CURRENT thread holds ``lock`` (3.11+ without version forks).

    ``RLock.locked()`` only exists on 3.14+, and a bare
    ``acquire(blocking=False)`` probe is useless on an RLock held by the same
    thread (re-entrant: acquire succeeds and looks "unheld"). ``_is_owned()``
    is the standard "held by this thread" check on 3.11-3.13; acquire/release
    stays only as a last resort.
    """
    locked = getattr(lock, "locked", None)
    if callable(locked):
        return bool(locked())
    owned = getattr(lock, "_is_owned", None)
    if callable(owned):
        return bool(owned())
    got = lock.acquire(blocking=False)
    if got:
        lock.release()
    return not got


def test_lock_held_helper_true_and_false():
    import threading

    lock = threading.RLock()
    assert _lock_held(lock) is False
    with lock:
        assert _lock_held(lock) is True
    assert _lock_held(lock) is False


def test_record_recall_runs_outside_provider_lock(tmp_path, monkeypatch):
    """E3: record path must not hold the provider lock."""
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _call(p, "memory_add", {"kind": "decision", "tags": ["project:alpha"],
                                "text": "检索召回 tiered_search 四层漏斗 预算 carry_over"})
        seen: list[bool] = []
        orig = p._obs.record_recall

        def spy(event):
            seen.append(_lock_held(p._lock))
            return orig(event)

        p._obs.record_recall = spy
        p.prefetch("检索召回 tiered_search 预算", session_id="s1")
        assert seen == [False]
    finally:
        p.shutdown()


def test_cli_health_and_maintenance_json(tmp_path, capsys):
    from core.obs import cli

    obs_db = tmp_path / "obs.db"
    store = ObsStore(obs_db)
    _seed_store(store, _replay_fixture_events(BASE))
    store.close()
    rc = cli.main(["--obs-db", str(obs_db), "--now", "2026-12-25T10:00:00+00:00",
                   "--include-origin", "replay", "--json", "health"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["events"] == 36 and payload["kind"] == "health"

    rc = cli.main(["--obs-db", str(obs_db), "--now", "2026-12-25T10:00:00+00:00", "maintenance"])
    assert rc == 0
    assert "rolled" in capsys.readouterr().out

    rc = cli.main(["--obs-db", str(obs_db), "--now", "2026-12-25T10:00:00+00:00",
                   "advice", "--window", "24h"])
    assert rc == 0
    assert "insufficient_window" in capsys.readouterr().out


def test_cron_script_runs_obs_maintenance(tmp_path, monkeypatch):
    """batch4 contract 3 §3.1: the cron script is a thin client (no obs/db write
    path of its own); obs maintenance now runs inside the service process."""
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parent.parent / "plugin" / "ledger" / "cron" / "ledger_archive.py"
    spec = importlib.util.spec_from_file_location("ledger_archive_obs_probe", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    assert not hasattr(mod, "_obs_maintenance")  # moved to the service process
    text = script.read_text(encoding="utf-8")
    assert "ObsStore" not in text and "LedgerStore(" not in text and "sqlite3" not in text

    from service import server as srv

    obs_db = tmp_path / "ledger_obs.db"
    store = ObsStore(obs_db)
    _seed_store(store, [_event(BASE - timedelta(days=1), injected=1)])
    store.close()
    monkeypatch.setenv("HERMES_MEMORY_OBS_DB", str(obs_db))
    note = srv._server_obs_maintenance()
    assert "obs maintenance ok" in note
    check = ObsStore(obs_db)
    try:
        assert check.daily_row(model.local_day(BASE - timedelta(days=1)))["events"] == 1
        assert check.get_meta("last_cleanup_at")
    finally:
        check.close()
    monkeypatch.setenv("HERMES_MEMORY_OBS_DB", str(tmp_path / "missing" / "none.db"))
    assert "obs" in srv._server_obs_maintenance()


def test_obs_df_never_blocks_initialize_on_large_store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    from adapter.provider import LedgerProvider
    from core.obs import api as obs_api

    monkeypatch.setattr(LedgerProvider, "OBS_DF_SYNC_ROWS", 0)
    orig = obs_api.build_df

    def slow_df(texts):
        import time as _t

        _t.sleep(1.0)
        return orig(texts)

    monkeypatch.setattr(obs_api, "build_df", slow_df)
    import time as _t

    p = LedgerProvider()
    try:
        t0 = _t.perf_counter()
        p.initialize("s1", hermes_home=str(tmp_path), cwd="C:/work/alpha")
        dt = _t.perf_counter() - t0
        assert dt < 0.7, f"initialize must not wait for df build (took {dt:.3f}s)"
        assert p._obs_df_thread is not None and p._obs_df_thread.name == "ledger-obs-df"
        end = _t.time() + 5
        while not p._obs_df and _t.time() < end:
            _t.sleep(0.02)
    finally:
        p.shutdown()


def test_obs_df_build_waits_for_index_prewarm(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "seq.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    from core.obs import api as obs_api
    from core.store import LedgerStore

    # seed enough rows so prewarm is real work
    seed = LedgerStore(tmp_path / "seq.db", force_branch="bigram")
    for i in range(150):
        seed.add(kind="fact", tags=["project:alpha"], text=f"部署 脚本 日志 超时 预热门控 第 {i} 条")
    seed.close()
    monkeypatch.setattr(LedgerProvider, "OBS_DF_SYNC_ROWS", 0)
    orig = obs_api.build_df_from_store
    seen = {"df_started": False}

    def spy_df(store, **kw):
        # must be called only after ledger-index-prewarm finished
        st = getattr(p, "_store", None)
        assert st is not None and st.wait_warm(timeout=0) is True, "df started before prewarm finished"
        seen["df_started"] = True
        return orig(store, **kw)

    monkeypatch.setattr(obs_api, "build_df_from_store", spy_df)
    p = _init(LedgerProvider())
    try:
        end = __import__("time").time() + 10
        while not seen["df_started"] and __import__("time").time() < end:
            __import__("time").sleep(0.02)
        assert seen["df_started"]
        assert p._obs_df is not None
    finally:
        p.shutdown()


def test_immediate_prefetch_after_initialize_is_not_degraded(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "imm.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    from core.store import LedgerStore

    seed = LedgerStore(tmp_path / "imm.db", force_branch="bigram")
    for i in range(120):
        seed.add(kind="fact", tags=["project:alpha"], text=f"部署 脚本 日志 超时报警 连接池 参数 第 {i} 条 gateway timeout")
    seed.close()
    p = _init(LedgerProvider())
    try:
        out = p.prefetch("部署 脚本 日志 超时报警 连接池", session_id="s1")
        assert isinstance(out, str) and out.strip(), "immediate prefetch after initialize must not degrade to empty"
        lr = p._last_recall or {}
        assert not lr.get("deadline_hit")
        tiers = lr.get("tiers") or []
        assert len(tiers) == 4, "all four tiers must execute (no zero-trace degradation)"
        assert any(int(t.get("candidates", 0)) > 0 for t in tiers), tiers
    finally:
        p.shutdown()



def test_df_from_store_equals_full_build_df_with_branch(tmp_path):
    from core.obs import api as obs_api
    from core.store import LedgerStore

    st = LedgerStore(tmp_path / "dfeq.db", force_branch="bigram")
    try:
        for i in range(25):
            st.add(kind="fact", tags=["project:alpha"],
                   text=f"部署 脚本 日志 超时报警 gateway timeout 第 {i} 条 Gateway")
        a = obs_api.build_df_from_store(st, branch="bigram")
        b = obs_api.build_df((m.text for m in st.live_rows()), branch="bigram")
        assert a == b, "reused-tokens df must equal full build_df key-by-key"
        assert st.branch == "bigram"
        assert obs_api._doc_tokens("部署 Gateway 部署", "bigram") == obs_api._doc_tokens("部署 Gateway 部署", "bigram")
    finally:
        st.close()
