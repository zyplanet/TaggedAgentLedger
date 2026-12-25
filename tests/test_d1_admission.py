"""D1 coverage admission, D7 tier/author attribution, D10 budget limit fix."""

from __future__ import annotations

import json

import pytest

from adapter.provider import LedgerProvider, parse_min_coverage
from core.store import LedgerStore


@pytest.fixture
def store(tmp_path):
    s = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    yield s
    s.close()


def _seed_corpus(store: LedgerStore):
    """Enough rows that coverage takes a spread of values."""
    for i in range(6):
        store.add(kind="fact", tags=["project:alpha"], text=f"TPOT 延迟上限 30ms 口径 {i}")
    for i in range(6):
        store.add(kind="fact", tags=["project:alpha"], text=f"Redis 缓存淘汰策略 条目 {i}")
    return store


# -- D1 ---------------------------------------------------------------------


def test_parse_min_coverage():
    # ruling 32: admission OFF by default; env still enables it
    assert parse_min_coverage(None) == (0.0, None)
    assert parse_min_coverage("") == (0.0, None)
    assert parse_min_coverage("0") == (0.0, None)
    assert parse_min_coverage("0.2") == (0.2, None)
    for bad in ("abc", "-1", "nan", "inf", "-inf", True):
        value, warning = parse_min_coverage(bad)
        assert value == 0.0 and warning and "LEDGER_MIN_COVERAGE" in warning, bad


def test_tiered_search_admission_keeps_budget_and_rolls_over(store):
    _seed_corpus(store)
    q = "TPOT 延迟上限 Redis 缓存"
    open_result = store.tiered_search(q, session_id="s1", project="alpha", profile="dev",
                                      budgets=(2, 3, 2, 3), min_coverage=0.0)
    assert open_result.evidence, "corpus must produce hits without admission"
    worst = min(ev.coverage for ev in open_result.evidence)
    assert worst >= 0.0

    # boundary: threshold == coverage keeps, coverage + 1e-9 drops
    kept_at = store.tiered_search(q, session_id="s1", project="alpha", profile="dev",
                                  budgets=(2, 3, 2, 3), min_coverage=worst)
    assert open_result.evidence[0].memory_id in [e.memory_id for e in kept_at.evidence]

    dropped_all = store.tiered_search(q, session_id="s1", project="alpha", profile="dev",
                                      budgets=(2, 3, 2, 3), min_coverage=0.99)
    assert dropped_all.evidence == []
    traces = {t.tier: t for t in dropped_all.tiers}
    # filtered inside the tier -> budget untouched, rolls over to the next tier
    assert traces["session"].kept == 0 and traces["session"].effective_budget == 2
    assert traces["project"].effective_budget == 5
    assert traces["project"].kept == 0 and traces["project"].dropped_low_coverage > 0
    assert traces["profile"].effective_budget == 7
    assert traces["global"].effective_budget == 10


def test_session_tier_low_coverage_does_not_eat_its_budget(store):
    """Session scope has one rare-term doc + many common-term docs; low-coverage session
    hits are dropped inside the tier and its 2-slot budget rolls over to project."""
    store.add(kind="raw_turn", tags=["session:s1"], text="TPOT 独有词")
    lows = [store.add(kind="raw_turn", tags=["session:s1"], text=f"通用词 填充 {i}") for i in range(12)]
    for i in range(8):
        store.add(kind="fact", tags=["project:alpha"], text=f"TPOT 独有词 通用词 条目 {i}")

    q = "TPOT 独有词 通用词"
    res = store.tiered_search(q, session_id="s1", project="alpha", profile="dev",
                              budgets=(2, 3, 2, 3), min_coverage=0.05)
    tiers = {t.tier: t for t in res.tiers}
    low_ids = {low.id for low in lows}
    # the session tier kept only the high-coverage row; the 12 common-term rows were
    # dropped inside the tier (not counted against the session budget)
    assert not (low_ids & set(tiers["session"].matched_ids))
    assert tiers["session"].kept == 1 and tiers["session"].dropped_low_coverage == 7
    # unspent slot rolled over: project = 3 + 1 = 4
    assert tiers["project"].effective_budget == 4 and tiers["project"].kept == 4


def test_single_scope_search_is_not_filtered(store):
    _seed_corpus(store)
    res = store.search("TPOT 延迟上限 Redis 缓存", limit=10)
    assert res.evidence
    assert all(ev.tier == "" for ev in res.evidence)
    assert any(ev.coverage < 0.5 for ev in res.evidence), "single scope returns low-coverage rows too"


def test_provider_prefetch_admission_writes_no_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("LEDGER_MIN_COVERAGE", "1.01")  # above the max coverage 1.0
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                 agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha")
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms")
    assert p.prefetch("TPOT 延迟上限", session_id="s1") == ""
    assert st.ledger_rows("s1") == []
    assert p.recall_status().count == 0
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert stats["min_coverage"] == 1.01 and stats["config_warning"] is None
    p.shutdown()

    # LEDGER_MIN_COVERAGE=0 restores the old behaviour (no admission)
    monkeypatch.setenv("LEDGER_MIN_COVERAGE", "0")
    p2 = LedgerProvider()
    p2.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                  agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha")
    text = p2.prefetch("TPOT 延迟上限", session_id="s1")
    assert "TPOT 延迟上限" in text
    assert len(p2._store.ledger_rows("s1")) == 1
    p2.shutdown()


def test_provider_reports_bad_min_coverage_warning(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("LEDGER_MIN_COVERAGE", "abc")
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli", agent_context="primary")
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert stats["min_coverage"] == 0.0
    assert "invalid LEDGER_MIN_COVERAGE" in stats["config_warning"]
    p.shutdown()


# -- D7 ---------------------------------------------------------------------


def test_evidence_tier_is_written_by_core_only(store):
    store.add(kind="fact", tags=["session:s1"], text="会话层的 TPOT 延迟上限 30ms")
    store.add(kind="fact", tags=["project:alpha"], text="项目层的 TPOT 延迟上限 40ms")
    res = store.tiered_search("TPOT 延迟上限", session_id="s1", project="alpha", profile="dev")
    assert [ev.tier for ev in res.evidence] == ["session", "project"]
    single = store.search("TPOT 延迟上限", limit=5)
    assert all(ev.tier == "" for ev in single.evidence)


def test_format_labels_author_only_for_other_profiles_at_project_or_global(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                 agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha")
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["project:alpha", "profile:other"], text="别人项目的 TPOT 延迟上限 50ms")
    st.add(kind="fact", tags=["project:alpha", "profile:dev"], text="自己项目的 TPOT 延迟上限 60ms")
    st.add(kind="fact", tags=["session:s1", "profile:other"], text="会话层别人的 TPOT 延迟上限 70ms")
    st.add(kind="fact", tags=["topic:misc", "profile:other"], text="全局层别人的 TPOT 延迟上限 80ms")
    text = p.prefetch("TPOT 延迟上限", session_id="s1")
    lines = [ln for ln in text.splitlines() if ln.startswith("- [")]
    by_text = {ln.split(") ")[-1].split("m")[0]: ln for ln in lines}
    project_other = next(ln for ln in lines if "别人项目的" in ln)
    project_self = next(ln for ln in lines if "自己项目的" in ln)
    session_other = next(ln for ln in lines if "会话层别人的" in ln)
    assert "[作者:other]" in project_other and project_other.startswith("- [project] (fact)")
    assert "[作者:" not in project_self
    assert "[作者:" not in session_other  # session tier is one's own scope
    global_other = [ln for ln in lines if "全局层别人的" in ln]
    assert global_other and "[作者:other]" in global_other[0]
    # last_recall items carry tier from core
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    assert all(it["tier"] in ("session", "project", "profile", "global") for it in stats["last_recall"]["items"])
    p.shutdown()


# -- D10 --------------------------------------------------------------------


def test_budget_larger_than_per_tier_limit_is_not_truncated(store):
    for i in range(12):
        store.add(kind="fact", tags=["project:alpha"], text=f"TPOT 延迟上限 条目 {i} 30ms")
    res = store.tiered_search("TPOT 延迟上限", session_id="s1", project="alpha", profile="dev",
                              budgets=(0, 10, 0, 0), per_tier_limit=8, final_limit=10)
    assert len(res.evidence) == 10
    tiers = {t.tier: t for t in res.tiers}
    assert tiers["project"].effective_budget == 10 and tiers["project"].kept == 10


def test_empty_tier_carry_over_fills_final_limit(store):
    for i in range(12):
        store.add(kind="fact", tags=["topic:x"], text=f"TPOT 延迟上限 全局条目 {i}")
    res = store.tiered_search("TPOT 延迟上限", session_id=None, project=None, profile=None,
                              budgets=(2, 3, 2, 3), per_tier_limit=8, final_limit=10)
    assert len(res.evidence) == 10
    tiers = {t.tier: t for t in res.tiers}
    assert tiers["global"].effective_budget == 10 and tiers["global"].kept == 10
