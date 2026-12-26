"""obs v1 stage-1 tests: model, sidecar store, recorder, provider instrumentation.

Contracts covered (design obs_design_2026-12-25 §1/§3/§5):
- build_event is pure and bounded (C3);
- obs sidecar is WAL, separate from the main store, schema-versioned;
- ``HERMES_MEMORY_OBS=0`` is a no-op shell that creates no file (C4);
- obs failures are fail-open and counted (C1);
- prefetch output / ``last_recall`` / injected ids are identical with obs on/off (C2),
  ``last_recall`` gains no field, and TierTrace.duration_ms is diagnostic only.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone

import pytest

pytest.importorskip("agent.memory_provider")

from adapter.provider import LedgerProvider  # noqa: E402
from core.models import Evidence, TieredResult, TierTrace  # noqa: E402
from core.obs import model as obs_model  # noqa: E402
from core.obs.api import ObsRecorder  # noqa: E402
from core.obs.model import (  # noqa: E402
    RecallEvent,
    build_event,
    drop_reasons,
    hist_bucket,
    norm_query,
    query_hash,
    row_to_event,
    tier_projection,
)
from core.obs.store import ObsStore, resolve_obs_path  # noqa: E402
from core.store import LedgerStore  # noqa: E402

NOW = datetime(2026, 12, 25, 8, 20, 0, 123000, tzinfo=timezone.utc)


def _ev(mid: str, *, tier: str = "project", score: float = 1.0, cov: float = 0.5,
        missing: tuple[str, ...] = ("织团", "队搞")) -> Evidence:
    return Evidence(
        memory_id=mid, matched_memory_id=mid, score=score, content="x", kind="decision",
        tags=(), version=2, coverage=cov, missing_terms=missing, tier=tier,
    )


def _result(tiers: list[TierTrace] | None = None, evidence: list[Evidence] | None = None,
            duration_ms: float = 3.5) -> TieredResult:
    return TieredResult(
        query="q",
        evidence=evidence if evidence is not None else [_ev("mem_a"), _ev("mem_b")],
        tiers=tiers if tiers is not None else [
            TierTrace("session", 2, 2, 3, 1, 1, 0, 0, ["mem_a"], 0.2),
            TierTrace("project", 3, 5, 10, 6, 2, 1, 1, ["mem_b", "mem_c"], 1.1, 2),
        ],
        duration_ms=duration_ms,
    )


# -- model ------------------------------------------------------------------


def test_build_event_normalises_query_and_is_bounded():
    long_query = "  Hello   World \n" * 60
    result = _result(evidence=[_ev(f"mem_{i}", missing=("a", "b", "c", "d", "e", "f", "g"))
                               for i in range(45)])
    selected = result.evidence[:40]
    ev = build_event(
        NOW, "s1", long_query, selected, result,
        {"duration_ms": 12.3456, "search_ms": 3.5, "source": "cache"},
        "",
        profile="dev", project="alpha",
    )
    assert ev.query_len == len(long_query)
    assert ev.query_trim == norm_query(long_query)[:200]
    assert len(ev.query_trim) == 200
    assert ev.query_hash == query_hash(norm_query(long_query))
    assert ev.count == 40 and len(ev.items) == 30
    assert all(len(it["missing"]) == 5 for it in ev.items)
    assert ev.ts.endswith("Z") and len(ev.ts) == 24
    assert ev.day == NOW.astimezone().strftime("%Y-%m-%d")
    assert ev.search_source == "cache"
    assert ev.duration_ms == 12.346 and ev.search_ms == 3.5
    assert ev.outcome == "ok"
    assert ev.skipped_ledger == 5  # admitted(45) - injected(40)
    assert ev.coverage_min == 0.5 and ev.coverage_max == 0.5


def test_build_event_outcome_tristate_and_error_trim():
    err = "ValueError: " + "x" * 400
    ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, err)
    assert ev.outcome == "error" and len(ev.error) == obs_model.MAX_ERROR_CHARS
    assert ev.count == 0 and ev.coverage_min is None and ev.items == []

    empty = build_event(NOW, "s", "q", [], _result(evidence=[_ev("mem_a")]), {"duration_ms": 1.0})
    assert empty.outcome == "empty" and empty.skipped_ledger == 1
    assert empty.coverage_min is None and empty.coverage_max is None


def test_tier_projection_derived_fields_and_caps():
    trace = TierTrace(
        tier="profile", budget=3, effective_budget=5, searched=10, candidates=6,
        kept=2, dropped_duplicate=1, dropped_low_coverage=1,
        matched_ids=[f"m{i}" for i in range(14)], duration_ms=0.1234,
        budget_cut=2,  # counted in the admit loop (C1), not derived
    )
    proj = tier_projection(trace)
    assert proj["carry_in"] == 2
    assert proj["budget_cut"] == 2
    assert len(proj["matched_ids"]) == 10 and proj["matched_total"] == 14
    assert proj["duration_ms"] == 0.123
    assert set(proj) >= {
        "tier", "budget", "effective_budget", "carry_in", "searched", "candidates", "kept",
        "dropped_duplicate", "dropped_low_coverage", "budget_cut", "duration_ms", "matched_ids",
    }


def test_tier_projection_budget_cut_never_negative():
    trace = TierTrace("global", 3, 3, 5, 2, 2, 0, 0, ["a", "b"])
    assert tier_projection(trace)["budget_cut"] == 0
    assert "matched_total" not in tier_projection(trace)


def test_drop_reasons_maps_to_frozen_enum():
    result = _result()
    event = build_event(NOW, "s", "q", result.evidence[:1], result, {"duration_ms": 1.0})
    reasons = drop_reasons(event)
    assert set(reasons) == set(obs_model.REASONS)
    assert reasons["already_injected"] == 1
    assert reasons["duplicate"] == 1 and reasons["low_coverage"] == 1
    assert reasons["budget"] == 2  # project tier: candidates 6 - kept 2 - dup 1 - low 1


def test_hist_buckets_are_fixed_edges():
    assert hist_bucket(0, "count") == 0 and hist_bucket(11, "count") == 5
    assert hist_bucket(0.0, "coverage") == 0 and hist_bucket(1.0, "coverage") == 9
    assert hist_bucket(0.5, "dur") == 0 and hist_bucket(3.0, "dur") == 2
    # E29-1: 15 dur buckets up to 20s; 5s == edge index 11, 25s is the open bucket
    assert hist_bucket(5000, "dur") == 11 and hist_bucket(6700, "dur") == 12
    # E30-1: 17 dur buckets up to 120s (16 edges)
    assert hist_bucket(25000, "dur") == 14 and len(obs_model.HISTS["dur"]) == 16
    assert hist_bucket(80000, "dur") == 15 and hist_bucket(200000, "dur") == 16


def test_event_row_roundtrip():
    result = _result()
    ev = build_event(NOW, "s1", "q", result.evidence, result, {"duration_ms": 2.0, "search_ms": 1.0})
    ev.error = "e" * 10
    store = ObsStore(":memory:")
    try:
        row_id = store.insert_event(ev)
        assert row_id == 1
        rows = store.events_for_day(ev.day)
        assert len(rows) == 1
        back = rows[0]
        assert back.query_hash == ev.query_hash and back.tiers == ev.tiers
        assert back.items == ev.items and back.search_source == "search"
        # :memory: cannot reopen; roundtrip via row mapping is checked above
    finally:
        store.close()


# -- sidecar store ----------------------------------------------------------


def test_obs_path_is_sidecar_next_to_main_store(db_path):
    assert resolve_obs_path(db_path) == db_path.with_name("ledger_obs.db")
    assert resolve_obs_path(db_path) != db_path


def test_schema_tables_wal_and_meta(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    try:
        store.set_meta("probe", "1")
        assert store.get_meta("probe") == "1"
        assert store.get_meta("schema_version") == str(obs_model.SCHEMA_VERSION)
        conn = store._conn
        assert conn is not None
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"recall_event", "observe_ref", "obs_daily", "obs_memory_day", "obs_meta"} <= tables
        cols = {r[1] for r in conn.execute("PRAGMA table_info(recall_event)").fetchall()}
        assert {"query_trim", "search_source", "tiers_json", "items_json", "origin"} <= cols
    finally:
        store.close()


def test_unknown_newer_schema_is_read_only(tmp_path):
    path = tmp_path / "obs.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE obs_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO obs_meta VALUES ('schema_version', '999')")
    conn.commit()
    conn.close()
    store = ObsStore(path)
    try:
        assert store.read_only is True
        with pytest.raises(sqlite3.OperationalError):
            store.insert_event(build_event(NOW, "s", "q", [], None, {"duration_ms": 0.0}))
    finally:
        store.close()


def test_insert_ref_and_origin_enum(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        rid = store.insert_ref(
            session_id="s1", memory_id="mem_a", signal="lexical_reuse", event_id=3, overlap_n=2
        )
        assert rid == 1
        assert store._conn is not None
        with pytest.raises(ValueError):
            store.insert_ref(session_id="s1", memory_id="mem_a", signal="bogus")
    finally:
        store.close()


def test_origin_filters_raw_counts(tmp_path):
    store = ObsStore(tmp_path / "obs.db")
    try:
        ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 0.0}, origin="replay")
        store.insert_event(ev)
        assert store.count_events() == 1
        assert store.count_events(origin="live") == 0
        assert store.count_events(origin="replay") == 1
    finally:
        store.close()


# -- recorder fail-open / switch off ----------------------------------------


def test_env_switch_off_creates_no_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_OBS", "0")
    path = tmp_path / "off.db"
    rec = ObsRecorder(path)
    assert rec.enabled is False
    ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 0.0})
    assert rec.record_recall(ev) is None
    assert rec.record_ref(session_id="s", memory_id="m", signal="searched_again") is None
    assert not path.exists()
    block = rec.stats_block({})
    assert block["enabled"] is False and block["degraded"] is False


def test_unwritable_path_is_fail_open_and_counted(tmp_path):
    # A directory where the file should be makes sqlite connect() fail.
    target = tmp_path / "not_a_db"
    target.mkdir()
    rec = ObsRecorder(target)
    ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 0.0})
    assert rec.record_recall(ev) is None
    assert rec.suppressed == 1 and rec.degraded is True
    assert "OperationalError" in rec.last_error or rec.last_error
    block = rec.stats_block({})
    assert block["degraded"] is True and block["suppressed_writes"] == 1


def test_write_failure_midlife_is_fail_open(tmp_path):
    """A write failing after the sidecar opened still counts suppressed, never raises."""
    path = tmp_path / "obs.db"
    rec = ObsRecorder(path)
    rec._store.all_events()  # force the connection open
    rec._store._conn.execute("DROP TABLE recall_event")
    ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 0.0})
    assert rec.record_recall(ev) is None
    assert rec.suppressed == 1 and rec.degraded is True


# -- provider integration ---------------------------------------------------


def _init(provider: LedgerProvider, **overrides):
    kwargs = {
        "hermes_home": "C:/scratch/profiles/dev",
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


def _call(provider: LedgerProvider, name: str, args: dict):
    return json.loads(provider.handle_tool_call(name, args))


def _seed(provider: LedgerProvider) -> None:
    _call(provider, "memory_add", {
        "kind": "decision", "tags": ["project:alpha"],
        "text": "决策：检索召回使用 tiered_search 四层漏斗，预算 12/12 并保留 carry_over",
    })
    _call(provider, "memory_add", {
        "kind": "fact", "tags": ["profile:dev"],
        "text": "偏好：所有持久化状态放 SQLite，测试必须隔离真实账本",
    })


def _all_events(obs: ObsStore) -> list[RecallEvent]:
    return obs.all_events()


def _masked(text: str) -> str:
    return re.sub(r"ref=[0-9a-f]+", "ref=X", text)


def _skeleton(last: dict) -> dict:
    """Replace per-run generated memory ids with stable positional labels."""
    ids: dict[str, str] = {}

    def norm(mid: str) -> str:
        return ids.setdefault(mid, f"mem#{len(ids)}")

    out = json.loads(json.dumps(last))
    out["injected_ids"] = [norm(m) for m in out["injected_ids"]]
    for it in out["items"]:
        it["memory_id"] = norm(it["memory_id"])
    for tier in out["tiers"]:
        tier["matched_ids"] = [norm(m) for m in tier["matched_ids"]]
    out.pop("at", None)
    return out


def _run_prefetch(tmp_dir, monkeypatch, obs_env: str):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_dir / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_dir))
    monkeypatch.setenv("HERMES_MEMORY_OBS", obs_env)
    p = _init(LedgerProvider())
    try:
        _seed(p)
        query = "检索召回 tiered_search 预算 12"
        text = p.prefetch(query, session_id="s1")
        stats = _call(p, "memory_stats", {})
    finally:
        p.shutdown()
    return text, stats


def test_prefetch_is_bit_exact_with_obs_on_and_off(tmp_path, monkeypatch):
    on_text, on_stats = _run_prefetch(tmp_path / "on", monkeypatch, "1")
    off_text, off_stats = _run_prefetch(tmp_path / "off", monkeypatch, "0")
    assert _masked(on_text) == _masked(off_text) != ""
    on_last = _skeleton(on_stats["last_recall"])
    off_last = _skeleton(off_stats["last_recall"])
    assert on_last == off_last
    assert "duration_ms" not in json.dumps(on_last)
    assert on_stats["last_recall"]["count"] == off_stats["last_recall"]["count"] >= 1
    # obs switch state is reported without touching last_recall
    assert on_stats["obs"]["enabled"] is True
    assert off_stats["obs"]["enabled"] is False
    # obs sidecar only exists for the "on" run
    assert (tmp_path / "on" / "ledger_obs.db").exists()
    assert not (tmp_path / "off" / "ledger_obs.db").exists()


def test_live_event_matches_last_recall_and_funnel(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _seed(p)
        query = "检索召回 tiered_search 预算 12"
        text = p.prefetch(query, session_id="s1")
        assert text
        last = _call(p, "memory_stats", {})["last_recall"]
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            rows = _all_events(obs)
        finally:
            obs.close()
        assert len(rows) == 1
        ev = rows[0]
        assert ev.origin == "live" and ev.outcome == "ok"
        assert ev.count == last["count"]
        assert ev.candidates == last["candidates"]
        assert ev.skipped_ledger == last["skipped_injected"]
        assert [it["id"] for it in ev.items] == last["injected_ids"]
        assert [t["tier"] for t in ev.tiers] == [t["tier"] for t in last["tiers"]]
        assert all("budget_cut" in t and "carry_in" in t for t in ev.tiers)
        assert ev.query_hash == query_hash(norm_query(query))
        assert ev.query_trim == norm_query(query)[:200]
        assert ev.duration_ms > 0 and ev.search_ms >= 0
        assert ev.search_source == "search"
        assert ev.session_id == "s1" and ev.profile == "dev" and ev.project == "alpha"
        obs.close()
    finally:
        p.shutdown()


def test_cache_path_keeps_measured_search_ms(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _seed(p)
        query = "检索召回 tiered_search 预算 12"
        p.queue_prefetch(query, session_id="s1")
        text = p.prefetch(query, session_id="s1")
        assert text
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            rows = _all_events(obs)
        finally:
            obs.close()
        assert len(rows) == 1
        assert rows[0].search_source == "cache"
        assert rows[0].search_ms >= 0
    finally:
        p.shutdown()


def test_blank_query_prefetch_writes_no_event(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _seed(p)
        assert p.prefetch("   ", session_id="s1") == ""
        # last_recall still reflects the call (unchanged legacy behaviour)
        last = _call(p, "memory_stats", {})["last_recall"]
        assert last is not None and last["count"] == 0
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            assert obs.count_events() == 0
        finally:
            obs.close()
    finally:
        p.shutdown()


def test_memory_stats_obs_block_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _seed(p)
        p.prefetch("检索召回 tiered_search", session_id="s1")
        obs = _call(p, "memory_stats", {})["obs"]
        assert obs["window"] == "24h" and obs["enabled"] is True
        assert obs["degraded"] is False and obs["suppressed_writes"] == 0
        assert obs["size_bytes"] > 0
        assert set(obs["anchor"]) == {"batches", "rows", "anchored_batches", "anchored_rows",
                                      "pending_rows"}
        assert obs["anchor"]["batches"] == 1
    finally:
        p.shutdown()


def test_obs_degrades_without_affecting_recall(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    # obs path is a directory -> sqlite cannot open it
    bad = tmp_path / "obs_is_a_dir"
    bad.mkdir()
    monkeypatch.setenv("HERMES_MEMORY_OBS_DB", str(bad))
    p = _init(LedgerProvider())
    try:
        _seed(p)
        query = "检索召回 tiered_search 预算 12"
        text = p.prefetch(query, session_id="s1")
        assert text  # recall unaffected
        stats = _call(p, "memory_stats", {})
        assert stats["last_recall"]["count"] >= 1
        assert stats["obs"]["degraded"] is True
        assert stats["obs"]["suppressed_writes"] >= 1
    finally:
        p.shutdown()


# -- layering (design §2) ---------------------------------------------------


def test_core_obs_has_no_adapter_host_or_network_imports():
    import ast
    from pathlib import Path

    obs_dir = Path(__file__).resolve().parent.parent / "core" / "obs"
    banned_roots = {"adapter", "agent", "hermes", "httpx", "requests", "urllib", "openai",
                    "anthropic", "aiohttp"}
    sqlite_modules = []
    for path in sorted(obs_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                root = name.split(".")[0]
                assert root not in banned_roots, f"{path.name} imports {name}"
                if root == "sqlite3":
                    sqlite_modules.append(path.name)
    # ObsStore is the single owner of the obs connection
    assert set(sqlite_modules) <= {"store.py"}, sqlite_modules


# -- concurrency (verifier repro: 4 threads x 15 prefetch on one provider) ---


def test_store_serialises_concurrent_inserts(tmp_path):
    import threading as _th

    store = ObsStore(tmp_path / "obs.db")
    errors: list[BaseException] = []

    def worker(k: int) -> None:
        try:
            for i in range(20):
                ev = build_event(
                    NOW, f"s{k}", f"query {k}-{i}", [], None,
                    {"duration_ms": 0.4, "search_ms": 0.2},
                )
                store.insert_event(ev)
        except BaseException as exc:  # pragma: no cover - failure path under test
            errors.append(exc)

    try:
        threads = [_th.Thread(target=worker, args=(k,)) for k in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(30)
        assert errors == [], errors
        assert store.count_events() == 8 * 20
    finally:
        store.close()


def test_prefetch_concurrent_writes_lose_no_events(tmp_path, monkeypatch):
    import threading as _th

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _seed(p)
        errors: list[BaseException] = []
        queries = [f"检索召回 tiered_search 预算 12 #{i}" for i in range(6)]

        def worker(k: int) -> None:
            try:
                for i in range(15):
                    p.prefetch(queries[(k + i) % len(queries)], session_id="s1")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [_th.Thread(target=worker, args=(k,)) for k in range(4)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(60)
        assert errors == [], errors
        stats = _call(p, "memory_stats", {})["obs"]
        assert stats["suppressed_writes"] == 0, stats
        assert stats["degraded"] is False
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            assert len(_all_events(obs)) == 60
        finally:
            obs.close()
    finally:
        p.shutdown()


def test_provider_event_uses_recorder_injected_clock(tmp_path, monkeypatch):
    """§5.2: the injected clock reaches recall_event.day, not only the recorder."""
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MEMORY_OBS", "1")
    p = _init(LedgerProvider())
    try:
        _seed(p)
        rec = ObsRecorder(tmp_path / "ledger_obs.db", now=lambda: NOW)
        assert rec.now() == NOW
        p._obs.close()
        p._obs = rec
        p.prefetch("检索召回 tiered_search 预算 12", session_id="s1")
        obs = ObsStore(tmp_path / "ledger_obs.db")
        try:
            events = _all_events(obs)
        finally:
            obs.close()
        assert len(events) == 1
        assert events[0].day == NOW.astimezone().strftime("%Y-%m-%d")
        assert events[0].ts == "2026-12-25T08:20:00.123Z"
    finally:
        p.shutdown()
