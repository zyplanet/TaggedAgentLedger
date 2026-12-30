"""batch6 contract 3 / issue #1: hot-store external-write detection (c1) + template short-circuit (c2).

Acceptance points follow issues/batch6_t6_issue1.md §2.2 (commit 1) and §3.6 (commit 2).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest

from core import retrieval
from core.models import Evidence, TieredResult, TierTrace
from core.obs import model as obs_model
from core.obs import report as obs_report
from core.obs import rollup as obs_rollup
from core.obs.model import build_event
from core.obs.store import ObsStore
from core.query_clean import (
    ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES,
    match_template_prefix,
    parse_template_prefixes,
)
from core.store import LedgerStore
from core.taxonomy import content_hash

TAGS = "project:p1 profile:dev"
SC_NOW = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)


def _toks(text: str) -> str:
    fn, _q = retrieval.tokenizers("bigram")
    return " ".join(fn(text))


def _search_event(dt, *, query="检索 召回", injected=1, dur=5.0, search=2.0, cold=False):
    evs = [
        Evidence(memory_id=f"mem_{i}", matched_memory_id=f"mem_{i}", score=1.0,
                 content=f"text {i}", kind="fact", tags=(), version=1, coverage=0.6,
                 missing_terms=(), tier="project")
        for i in range(injected)
    ]
    result = TieredResult(
        query=query, evidence=evs,
        tiers=[TierTrace("project", 2, 2, 4, len(evs), len(evs), 0, 0,
                         [e.memory_id for e in evs], 0.1)],
        duration_ms=search,
    )
    return build_event(dt, "s1", query, evs, result,
                       {"duration_ms": dur, "search_ms": search, "source": "search"},
                       cold_start=cold)


def _sc_event(dt, prefix: str, *, query=None):
    q = query if query is not None else f'{prefix} probe'
    return build_event(dt, "s1", q, [], None, {"duration_ms": 0.2}, matched_prefix=prefix)


def _mk_db(path, *, n: int) -> None:
    s = LedgerStore(path, force_branch="bigram")
    try:
        for i in range(n):
            s.add(kind="fact", tags=["project:p1", "profile:dev"],
                  text=f"基线 语料 第{i}条 base{i}")
    finally:
        s.close()


def _hot(path) -> LedgerStore:
    s = LedgerStore(path, force_branch="bigram")
    s.start_prewarm()
    assert s.wait_warm(60)
    r = s.tiered_search("基线 语料", session_id="s1", project="p1", profile="dev")
    assert r.phase["sync"] == "clean" and r.phase["dirty"] == "none"
    return s


def _ext(path) -> sqlite3.Connection:
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    return c


def _ext_insert(c: sqlite3.Connection, mid: str, text: str) -> None:
    # mimic what LedgerStore.add writes from another connection/process:
    # tokens + token_branch are populated for the active branch (bigram)
    c.execute(
        "INSERT INTO memories (id, kind, text, tags, profile, project, source, known_from,"
        " weight, access_count, content_hash, version, tokens, token_branch, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, "fact", text, TAGS, "dev", "p1", "tool", "2026-12-29T00:00:00+00:00",
         0.5, 0, content_hash(text), 1, _toks(text), "bigram",
         "2026-12-29T00:00:00+00:00"),
    )
    c.commit()


def _search(s: LedgerStore, q: str):
    return s.tiered_search(q, session_id="s1", project="p1", profile="dev")


# -- §2.2 commit 1: hot-store external write detection ------------------------


def test_hot_store_sees_external_insert_update_delete_overlay(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=140)  # > SMALL_STATE_REBUILD_ROWS=128 -> overlay path
    s = _hot(db)
    try:
        c = _ext(db)
        _ext_insert(c, "extrow0001", "外部 写入 探针 zqxinsertone")
        c.close()
        r = _search(s, "zqxinsertone")
        assert any(ev.memory_id == "extrow0001" for ev in r.evidence)
        assert r.phase["sync"] == "incremental"
        assert r.phase["dirty"] == "external"
        assert r.build_ms > 0

        # a second search is clean again (no repeated publish)
        r0 = _search(s, "zqxinsertone")
        assert r0.phase["sync"] == "clean" and r0.phase["dirty"] == "none"

        # UPDATE from another connection is visible too (a content change bumps
        # version: text/content_hash alone are not part of the meta snapshot)
        c = _ext(db)
        new_text = "外部 改写 探针 zqxupdatetwo"
        c.execute("UPDATE memories SET text = ?, content_hash = ?, tokens = ?,"
                  " token_branch = 'bigram', version = version + 1 WHERE id = ?",
                  (new_text, content_hash(new_text), _toks(new_text), "extrow0001"))
        c.commit()
        c.close()
        r2 = _search(s, "zqxupdatetwo")
        assert any(ev.memory_id == "extrow0001" and "zqxupdatetwo" in ev.content
                   for ev in r2.evidence)
        assert r2.phase["dirty"] == "external"
        assert r2.phase["sync"] == "incremental"

        # DELETE disappears (overlay removed_ids shadow)
        c = _ext(db)
        c.execute("DELETE FROM memories WHERE id = ?", ("extrow0001",))
        c.commit()
        c.close()
        r3 = _search(s, "zqxupdatetwo")
        assert not any(ev.memory_id == "extrow0001" for ev in r3.evidence)
        assert r3.phase["dirty"] == "external"
        assert r3.phase["sync"] == "incremental"
    finally:
        s.close()


def test_small_store_external_write_is_full_label(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=12)
    s = _hot(db)
    try:
        c = _ext(db)
        _ext_insert(c, "small0001", "小库 外部 写入 zqxsmallone")
        c.close()
        r = _search(s, "zqxsmallone")
        assert any(ev.memory_id == "small0001" for ev in r.evidence)
        assert r.phase["sync"] == "full" and r.phase["dirty"] == "external"
        assert r.build_ms > 0

        c = _ext(db)
        c.execute("DELETE FROM memories WHERE id = ?", ("small0001",))
        c.commit()
        c.close()
        r2 = _search(s, "zqxsmallone")
        assert not any(ev.memory_id == "small0001" for ev in r2.evidence)
        assert r2.phase["sync"] == "full" and r2.phase["dirty"] == "external"
    finally:
        s.close()


def test_ledger_or_tokens_only_external_write_stays_clean(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=140)
    s = _hot(db)
    try:
        entry = s._entry
        epoch0 = entry.epoch
        layers0 = len(entry.current.layers)
        c = _ext(db)
        # injection_ledger write + tokens-only UPDATE: the meta snapshot
        # (kind, tags, token_branch, superseded_by, version) does not change
        c.execute(
            "INSERT INTO injection_ledger (session_id, memory_id, injected_at, content_version)"
            " VALUES ('s9', 'm9', '2026-12-29T00:00:00+00:00', 1)"
        )
        c.execute("UPDATE memories SET tokens = 'x y' WHERE rowid = 1")
        c.commit()
        c.close()
        r = _search(s, "基线 语料")
        assert r.phase["sync"] == "clean" and r.phase["dirty"] == "none"
        assert entry.epoch == epoch0
        assert len(entry.current.layers) == layers0  # no overlay layer created
    finally:
        s.close()


def test_adopt_still_works_and_epoch_does_not_grow(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=140)
    a = _hot(db)
    b = LedgerStore(db, force_branch="bigram")
    try:
        r = _search(b, "基线 语料")
        # same process, no external write: B adopts A's published state
        # (adopt label: sync=full/incremental, dirty=local|external, <=0.05 ms)
        assert r.phase["sync"] in ("full", "incremental", "clean")
        assert r.phase["dirty"] in ("local", "external", "none")
        assert r.build_ms < 50.0  # adopt adds <=0.05 ms, never a rebuild
        assert len(r.evidence) > 0
        epoch0 = b._entry.epoch
        r2 = _search(b, "基线 语料")
        assert r2.phase["sync"] == "clean" and r2.phase["dirty"] == "none"
        assert b._entry.epoch == epoch0
    finally:
        b.close()
        a.close()


# -- §3.6 commit 2: template / notification prefix short-circuit --------------


def test_match_template_prefix_matrix():
    assert match_template_prefix('[discussion: "x"] ledger 预算') == "[discussion:"
    assert match_template_prefix("[internal notification, not user input] hi") == "[internal notification"
    assert match_template_prefix("[important: background process proc_1 completed normally]") == "[important:"
    assert match_template_prefix("[important:background process proc_1 done") == "[important:"
    assert match_template_prefix("[async delegation batch complete — deleg_1]") == "[async delegation batch complete"
    assert match_template_prefix("@url:`https://example.com` user text") == "@url:"
    for bad in (
        "[global] index-url = https://pypi.org/simple",
        "[important: 记得明天带伞]",
        "[member-quoted important: 用户原文]",
        "[member-quoted important: background process proc_1]",
        "[importantx: whatever]",
        " [discussion: leading space]",
        "[Discussion: WrongCase]",
        "prefix [discussion: not at index 0]",
        "",
        None,
        "[async delegation complete — deleg_ea3bc17e]",
        "[async delegation batch complet]",
    ):
        assert match_template_prefix(bad) is None, bad
    # env entries are tried first, literal startswith only
    assert match_template_prefix("[important: cron run 1",
                                 extra=("[important: cron ", "[important:")) == "[important: cron "
    assert match_template_prefix("[important: background process x",
                                 extra=("[important: cron ",)) == "[important:"
    # two-space head is NOT a word boundary hit: "background process " must
    # start right after one optional space
    assert match_template_prefix("[important:  background process x") is None


def test_parse_template_prefixes_matrix():
    assert parse_template_prefixes(None) == ((), None)
    assert parse_template_prefixes("") == ((), None)
    assert parse_template_prefixes("   ") == ((), None)

    # invalid entries are skipped with the frozen warning text (first warning only)
    entries, warn = parse_template_prefixes("a;[im;ok-prefix-1")
    assert entries == ("ok-prefix-1",)
    assert warn == "invalid LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES entry 'a'; ignored"
    entries, warn = parse_template_prefixes("[")
    assert entries == () and warn == (
        "invalid LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES entry '['; ignored"
    )
    entries, warn = parse_template_prefixes("[ ;[[;ok-pref-2")
    assert entries == ("ok-pref-2",) and warn is not None

    # separators: ; and newline (comma is NOT a separator)
    entries, _ = parse_template_prefixes("p-one;p-two\np-three")
    assert entries == ("p-one", "p-two", "p-three")
    entries, _ = parse_template_prefixes("a,b,c,d")
    assert entries == ("a,b,c,d",)
    # duplicates keep the first
    entries, _ = parse_template_prefixes("dup-prefix;dup-prefix")
    assert entries == ("dup-prefix",)
    # length bounds 4..64
    entries, warn = parse_template_prefixes("abc")
    assert entries == () and warn is not None
    entries, _ = parse_template_prefixes("abcd")
    assert entries == ("abcd",)
    entries, warn = parse_template_prefixes("x" * 64)
    assert entries == ("x" * 64,) and warn is None
    entries, warn = parse_template_prefixes("x" * 65)
    assert entries == () and warn is not None
    # control characters inside are rejected
    entries, warn = parse_template_prefixes("ab\tcd;ef\x00gh")
    assert entries == () and warn is not None
    # 17 valid entries keep 16 with a warning; order preserved
    entries, warn = parse_template_prefixes("\n".join(f"prefix-{i:02d}" for i in range(17)))
    assert len(entries) == 16 and entries[0] == "prefix-00" and entries[-1] == "prefix-15"
    assert warn is not None


def _provider():
    pytest.importorskip("agent.memory_provider")
    from adapter.provider import LedgerProvider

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


def _obs_last_row(sidecar):
    conn = _ext(sidecar)
    try:
        return conn.execute(
            "SELECT * FROM recall_event ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()


def test_provider_shortcircuit_prefetch_path_and_obs_row(tmp_path, monkeypatch):
    sidecar = tmp_path / "ledger_obs.db"
    p = _provider()
    try:
        p._store.add(kind="fact", tags=["project:alpha", "profile:dev"],
                     text="ledger 预算 召回 索引 探针")
        calls = {"search": 0, "query_terms": 0, "claim": 0}
        orig_run = p._run_search

        def spy_run(*a, **k):
            calls["search"] += 1
            return orig_run(*a, **k)

        monkeypatch.setattr(p, "_run_search", spy_run)

        def boom(*a, **k):
            calls["claim"] += 1
            raise AssertionError("claim_injections must not run on a short-circuit")

        monkeypatch.setattr(p._store, "claim_injections", boom)
        orig_qt = obs_model._query_terms

        def spy_qt(q):
            calls["query_terms"] += 1
            return orig_qt(q)

        monkeypatch.setattr(obs_model, "_query_terms", spy_qt)

        raw = '[discussion: "x"] ledger 预算'
        out = p.prefetch(raw, session_id="s1")
        assert out == ""
        assert calls == {"search": 0, "query_terms": 0, "claim": 0}
        assert p._last_recall["count"] == 0 and p._last_recall["injected_ids"] == []
        assert p._prefetch_cache == {}
        n_claims = p._store.conn.execute("SELECT COUNT(*) FROM injection_ledger").fetchone()[0]
        assert n_claims == 0

        row = _obs_last_row(sidecar)
        assert row["session_id"] == "s1"
        assert row["outcome"] == "empty"
        assert row["count"] == 0 and row["candidates"] == 0 and row["skipped_ledger"] == 0
        assert row["query_terms"] == 0
        assert row["search_ms"] == 0 and row["build_ms"] == 0
        assert row["deadline_hit"] == 0 and row["warm_ready"] == 1 and row["cold_start"] == 0
        assert row["search_source"] == "search"
        assert row["query_used_trim"] == "" and row["query_used_len"] == 0
        assert row["query_used_flags"] == ""
        assert row["phase_json"] == "" and row["tiers_json"] == "[]" and row["items_json"] == "[]"
        assert row["matched_prefix"] == "[discussion:"
        assert row["query_trim"].startswith("[discussion:")
        assert row["query_len"] == len(raw)
        assert 0.0 <= row["duration_ms"] < 50.0
        assert row["injected"] is None and row["delivered_at"] is None

        # negative cases still search and record matched_prefix == ""
        for q in ("[important: 记得明天带伞]", "[member-quoted important: background process x]",
                  "[async delegation complete — deleg_ea3bc17e]", "[global] index-url"):
            p.prefetch(q, session_id="s1")
            row = _obs_last_row(sidecar)
            assert row["matched_prefix"] == ""
            assert calls["search"] >= 1
        before = calls["search"]
        p.prefetch("ledger 预算", session_id="s1")
        assert calls["search"] == before + 1
        row = _obs_last_row(sidecar)
        assert row["matched_prefix"] == "" and row["query_terms"] > 0
        # each short-circuit was one obs row; none of the calls hit the tokenizer
        # for a short-circuit itself (query_terms only counted for real searches)
        total_rows = _ext(sidecar).execute("SELECT COUNT(*) FROM recall_event").fetchone()[0]
        assert total_rows == 1 + 4 + 1
    finally:
        p.shutdown()


def test_queue_prefetch_shortcircuit_clears_cache_and_never_searches(tmp_path, monkeypatch):
    p = _provider()
    try:
        p._store.add(kind="fact", tags=["project:alpha", "profile:dev"],
                     text="队列 预热 探针 词")
        calls = {"n": 0}
        orig = p._run_search

        def spy(*a, **k):
            calls["n"] += 1
            return orig(*a, **k)

        monkeypatch.setattr(p, "_run_search", spy)
        p.queue_prefetch("队列 预热 探针 词", session_id="s1")
        assert calls["n"] == 1 and "s1" in p._prefetch_cache
        p.queue_prefetch('[discussion: "q"] 队列 预热 探针 词', session_id="s1")
        assert calls["n"] == 1  # no search: cache dropped instead of warmed/popped
        assert "s1" not in p._prefetch_cache
        # a whitelisted short-circuit prefetch after queue_prefetch also records
        # nothing from the cache and returns ""
        p.queue_prefetch("队列 预热 探针 词", session_id="s1")
        assert "s1" in p._prefetch_cache
        assert p.prefetch("@url:`https://x` 队列 预热 探针 词", session_id="s1") == ""
        # the non-short-circuit cached entry was not consumed by the sc path
        assert "s1" in p._prefetch_cache
    finally:
        p.shutdown()


def test_env_template_prefixes_and_config_warning(tmp_path, monkeypatch):
    from core.obs import report as rep

    monkeypatch.setenv(ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES, "a;ok-env-prefix")
    p = _provider()
    try:
        assert p._template_prefixes == ("ok-env-prefix",)
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        cw = stats["config_warning"] or ""
        assert "invalid LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES entry 'a'; ignored" in cw
        # an extra prefix matched via the env list
        p._store.add(kind="fact", tags=["project:alpha", "profile:dev"],
                     text="ok-env-prefix 任务 文本 探针")
        assert p.prefetch("ok-env-prefix 任务 文本", session_id="s1") == ""
        row = _obs_last_row(tmp_path / "ledger_obs.db")
        assert row["matched_prefix"] == "ok-env-prefix"
        # a clean env has no config_warning and no extras
        monkeypatch.delenv(ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES)
        p.shutdown()
        p = _provider()
        assert p._template_prefixes == ()
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert stats["config_warning"] is None
    finally:
        p.shutdown()


def test_obs_shortcircuit_migration_and_defaults(tmp_path):
    path = tmp_path / "ledger_obs.db"
    s = ObsStore(path, now=lambda: SC_NOW)
    eid = s.insert_event(_sc_event(SC_NOW, "[discussion:", query='[discussion: "x"] probe'))
    ev = s.raw_events_between("2026-12-29", "2026-12-29")
    # local day of SC_NOW is used by build_event; verify via the row
    conn = _ext(path)
    row = conn.execute("SELECT day, matched_prefix FROM recall_event WHERE id = ?",
                       (eid,)).fetchone()
    day = row["day"]
    assert row["matched_prefix"] == "[discussion:"
    assert s.raw_events_between(day, day)[0].matched_prefix == "[discussion:"
    s.close()

    # simulate an old sidecar without the additive columns
    conn.execute("ALTER TABLE recall_event DROP COLUMN matched_prefix")
    conn.commit()
    conn.close()
    s2 = ObsStore(path, now=lambda: SC_NOW)
    try:
        assert s2.check() == ""
        assert s2.read_only is False
        evs = s2.raw_events_between(day, day)
        assert len(evs) == 1 and evs[0].matched_prefix == ""
        # rewrite of an old row defaults to ''
        assert s2.insert_event(_search_event(SC_NOW + timedelta(seconds=1))) > eid
    finally:
        s2.close()
    s3 = ObsStore(path, now=lambda: SC_NOW)
    try:
        assert s3.check() == ""
        assert len(s3.raw_events_between(day, day)) == 2
    finally:
        s3.close()


def test_shortcircuit_rollup_and_health_accounting(tmp_path):
    s = ObsStore(tmp_path / "ledger_obs.db", now=lambda: SC_NOW)
    try:
        for i, q in enumerate(['[discussion: "a"]', '[discussion: "b"]', "@url:`x`"]):
            s.insert_event(_sc_event(SC_NOW + timedelta(seconds=i),
                                     "[discussion:" if q.startswith("[discussion:") else "@url:",
                                     query=q))
        s.insert_event(_search_event(SC_NOW + timedelta(seconds=10), query="正常 查询 一",
                                     injected=1, dur=10.0, search=5.0))
        s.insert_event(_search_event(SC_NOW + timedelta(seconds=20), query="正常 查询 二",
                                     injected=0, dur=20.0, search=6.0))
        conn = _ext(tmp_path / "ledger_obs.db")
        day = conn.execute("SELECT day FROM recall_event LIMIT 1").fetchone()["day"]
        conn.close()

        # raw-window health (before rollup): exact population is the 2 real events
        h = obs_report.health(s, "24h", now=SC_NOW)
        assert h["events"] == 5 and h["ok_n"] == 1 and h["empty_n"] == 4
        assert h["shortcircuit"] == {"n": 3, "rate": 0.6,
                                     "prefixes": {"[discussion:": 2, "@url:": 1}}
        assert h["empty_n_effective"] == 1
        assert h["zero_hit_rate"] == 0.2  # denominator includes sc, numerator does not
        assert h["latency_ms"]["max"] == 20.0
        assert h["latency_ms"]["exact_n"] == 2
        assert h["latency_ms"]["p50_exact"] == round(
            obs_model.linear_quantile([10.0, 20.0], 0.5), 3)
        assert h["latency_ms"]["p50_est"] == 10.0  # durs 10,20 -> bucket estimate
        md = obs_report.render_health(h)
        assert "effective_empty=1" in md
        assert "shortcircuit   : n=3 rate=0.60" in md
        assert "excluded from latency/zero_hit/template/repeat/search_source/R3/R7" in md
        bq = obs_report.bad_queries(s, "24h", now=SC_NOW)
        assert bq["n"] == 2  # sc excluded from raw-detail denominators

        daily = obs_rollup.rollup_day(s, day, now=SC_NOW)
        assert daily["events"] == 5
        assert daily["ok_n"] == 1 and daily["empty_n"] == 4 and daily["error_n"] == 0
        assert daily["shortcircuit_n"] == 3
        assert daily["shortcircuit_prefix"] == {"[discussion:": 2, "@url:": 1}
        assert daily["zero_hit_rate"] == 0.2
        assert daily["dedup_empty_n"] == 0
        assert sum(daily["dur_hist"]) == 2
        assert daily["search_n"] == 2 and daily["cache_n"] == 0
        assert daily["repeat_query_n"] == 0
        assert daily["max_dur_ms"] == 20.0
        assert daily["injected_n"] == 1  # retrieval-side count; sc count=0
        # rolled basis now: exact appears as unknown (not faked from the bucket)
        h2 = obs_report.health(s, "24h", now=SC_NOW)
        assert h2["latency_ms"]["exact_n"] is None
        assert h2["latency_ms"]["exact_basis"] == "none"
        assert h2["shortcircuit"]["n"] == 3
        assert h2["empty_n_effective"] == 1
    finally:
        s.close()


def test_exact_quantile_excludes_shortcircuits(tmp_path):
    s = ObsStore(tmp_path / "ledger_obs.db", now=lambda: SC_NOW)
    try:
        for i, d in enumerate((10.0, 20.0, 30.0)):
            s.insert_event(_search_event(SC_NOW + timedelta(seconds=i), query=f"warm {i}",
                                         dur=d, search=d / 2))
        h0 = obs_report.health(s, "24h", now=SC_NOW)
        lat0 = h0["latency_ms"]
        assert lat0["exact_n"] == 3 and lat0["exact_basis"] == "raw"
        # insert 2 template short-circuits (tiny duration: must not drag exact)
        for i in range(2):
            s.insert_event(_sc_event(SC_NOW + timedelta(seconds=10 + i), "[discussion:",
                                     query=f'[discussion: "{i}"]'))
        h = obs_report.health(s, "24h", now=SC_NOW)
        lat = h["latency_ms"]
        assert h["events"] == 5 and h["shortcircuit"]["n"] == 2
        assert h["empty_n"] == 2 and h["empty_n_effective"] == 0
        assert lat["exact_n"] == 3  # sc does not change the exact population
        assert lat["p50_exact"] == lat0["p50_exact"]
        assert lat["p95_exact"] == lat0["p95_exact"]
        assert h["search_ms"]["p50_exact"] == h0["search_ms"]["p50_exact"]
        assert h["search_ms"]["p95_exact"] == h0["search_ms"]["p95_exact"]
        assert lat["p50_exact"] == round(obs_model.linear_quantile([10.0, 20.0, 30.0], 0.5), 3)
        md = obs_report.render_health(h)
        assert "excludes cold starts and template short-circuits" in md
    finally:
        s.close()


def test_advice_r2_r7_exclude_shortcircuits(tmp_path):
    s = ObsStore(tmp_path / "ledger_obs.db", now=lambda: SC_NOW)
    try:
        # 40 template short-circuits with long, multiline-looking bodies: with
        # the exclusion they must not trip any advice rule / sample.
        for i in range(40):
            s.insert_event(_sc_event(SC_NOW + timedelta(seconds=i), "[discussion:",
                                     query='[discussion: "' + ("x" * 700) + f' {i}"]'))
        adv = obs_report.advice(s, "24h", now=SC_NOW)
        assert adv["items"] == []
        assert "discussion:" not in json.dumps(adv, ensure_ascii=False)
        h = obs_report.health(s, "24h", now=SC_NOW)
        assert h["shortcircuit"]["n"] == 40
        assert h["zero_hit_rate"] == 0.0  # sc are not zero hits
        assert h["latency_ms"]["max"] == 0.2 or h["latency_ms"]["max"] is None
    finally:
        s.close()
