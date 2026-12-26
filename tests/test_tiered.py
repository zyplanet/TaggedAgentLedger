"""Four-tier search: per-tier gold, budget carry-over, cross-tier dedupe, order."""

import pytest

from core.store import LedgerStore


def test_each_tier_returns_its_own_gold(store):
    s = store.add(kind="fact", tags=["session:s1"], text="本轮刚说过 TPOT 预算是 30ms")
    p = store.add(kind="fact", tags=["project:alpha"], text="项目 alpha 的 TPOT 预算是 40ms")
    pr = store.add(kind="fact", tags=["profile:dev"], text="profile 级 TPOT 预算备忘 50ms")
    g = store.add(kind="fact", tags=["topic:other"], text="全局 TPOT 预算经验 60ms")

    res = store.tiered_search(
        "TPOT 预算", session_id="s1", project="alpha", profile="dev", final_limit=10
    )
    assert [e.memory_id for e in res.evidence] == [s.id, p.id, pr.id, g.id]
    assert [t.tier for t in res.tiers] == ["session", "project", "profile", "global"]
    assert [t.kept for t in res.tiers] == [1, 1, 1, 1]
    assert [t.matched_ids for t in res.tiers] == [[s.id], [p.id], [pr.id], [g.id]]


def test_budget_carry_over_from_empty_tier(store):
    # no session rows at all -> session budget (2) rolls into project (3) => 5
    rows = [
        store.add(kind="fact", tags=["project:alpha"], text=f"项目 alpha 预算 第 {i} 条 延迟")
        for i in range(7)
    ]
    res = store.tiered_search(
        "项目 alpha 预算 延迟",
        session_id="empty",
        project="alpha",
        profile="dev",
        budgets=(2, 3, 2, 3),
        per_tier_limit=8,
        final_limit=10,
    )
    assert [t.effective_budget for t in res.tiers] == [2, 5, 2, 5]
    traces = {t.tier: t for t in res.tiers}
    assert traces["session"].kept == 0 and traces["session"].searched == 0
    assert traces["project"].kept == 5
    # profile tier is empty too, so its 2 also rolls into global (3 + 2)
    assert traces["profile"].kept == 0 and traces["global"].effective_budget == 5
    assert res.evidence[:5] == [e for e in res.evidence if any(e.memory_id == r.id for r in rows)][:5]


def test_budget_does_not_carry_over_when_disabled(store):
    for i in range(6):
        store.add(kind="fact", tags=["project:alpha"], text=f"项目 alpha 预算 第 {i} 条 延迟")
    res = store.tiered_search(
        "项目 alpha 预算 延迟",
        session_id="empty",
        project="alpha",
        profile="dev",
        budgets=(2, 3, 2, 3),
        per_tier_limit=8,
        final_limit=10,
        carry_over=False,
    )
    traces = {t.tier: t for t in res.tiers}
    assert traces["project"].effective_budget == 3 and traces["project"].kept == 3


def test_cross_tier_dedupe_by_matched_id(store):
    shared = store.add(
        kind="fact",
        tags=["session:s1", "project:alpha", "topic:x"],
        text="共享记忆 TPOT 预算 30ms",
    )
    only_project = store.add(kind="fact", tags=["project:alpha"], text="项目级 TPOT 预算 40ms")
    res = store.tiered_search(
        "TPOT 预算", session_id="s1", project="alpha", profile="dev", budgets=(2, 3, 2, 3)
    )
    ids = [e.memory_id for e in res.evidence]
    assert ids.count(shared.id) == 1
    assert ids[0] == shared.id
    assert only_project.id in ids
    assert res.tiers[1].dropped_duplicate == 1


def test_final_limit_guard_rejects_overflow_and_default_config_fills_to_cap(store):
    for i in range(4):
        store.add(kind="fact", tags=["session:s1"], text=f"会话层 TPOT 预算 {i}")
    for i in range(4):
        store.add(kind="fact", tags=["project:alpha"], text=f"项目层 TPOT 预算 {i}")
    for i in range(4):
        store.add(kind="fact", tags=["profile:dev"], text=f"档案层 TPOT 预算 {i}")
    for i in range(4):
        store.add(kind="fact", tags=["topic:g"], text=f"全局层 TPOT 预算 {i}")
    # Appendix A: a reachable budget sum above final_limit is refused, and the
    # message carries both numbers (old contract: silent truncation).
    with pytest.raises(ValueError) as ei:
        store.tiered_search(
            "TPOT 预算", session_id="s1", project="alpha", profile="dev",
            budgets=(2, 3, 2, 3), final_limit=4,
        )
    assert "10" in str(ei.value) and "4" in str(ei.value)
    # Default config (2,3,2,3) sums to 10 == final_limit: allowed, and with
    # enough data the funnel fills exactly to the cap (never truncated).
    res = store.tiered_search(
        "TPOT 预算", session_id="s1", project="alpha", profile="dev",
        budgets=(2, 3, 2, 3), final_limit=10,
    )
    assert sum(t.kept for t in res.tiers) == len(res.evidence) == 10
    session_ids = {e.memory_id for e in store.search("TPOT 预算", tags=["session:s1"], limit=10).evidence}
    assert [e.memory_id in session_ids for e in res.evidence[:2]] == [True, True]  # tier order first
    # carry_over=True: an inactive tier still passes its budget on, so the cap
    # is sum(budgets) (here 6+3+2+3=14 > final_limit=10 -> refused).
    with pytest.raises(ValueError) as ei2:
        store.tiered_search("TPOT 预算", session_id="s1", budgets=(6, 3, 2, 3), final_limit=10)
    assert "14" in str(ei2.value) and "10" in str(ei2.value)
    # carry_over=False: only active tiers' base budgets count — session 6 + global 3 = 9
    # (the inactive project/profile bases 3+2 are ignored), so final_limit=9 is legal.
    res2 = store.tiered_search(
        "TPOT 预算", session_id="s1", budgets=(6, 3, 2, 3), final_limit=9, carry_over=False,
    )
    assert len(res2.evidence) == sum(t.kept for t in res2.tiers) == 7  # 4 session + 3 global


def test_kind_filter_applies_in_every_tier(store):
    keep = store.add(kind="decision", tags=["session:s1"], text="决策 TPOT 预算 30ms")
    store.add(kind="raw_turn", tags=["session:s1"], text="闲聊 TPOT 预算 30ms")
    res = store.tiered_search(
        "TPOT 预算", session_id="s1", project="alpha", profile="dev", kind="decision"
    )
    assert [e.memory_id for e in res.evidence] == [keep.id]
    assert all(e.kind == "decision" for e in res.evidence)


def test_missing_scope_values_do_not_crash_and_budget_spills(db_path):
    s = LedgerStore(db_path, force_branch="bigram")
    try:
        g = s.add(kind="fact", tags=["topic:g"], text="只有全局层有 TPOT 预算")
        res = s.tiered_search("TPOT 预算", budgets=(2, 3, 2, 3), per_tier_limit=8, final_limit=10)
        traces = [t.effective_budget for t in res.tiers]
        assert traces == [2, 5, 7, 10]
        assert [e.memory_id for e in res.evidence] == [g.id]
        assert res.tiers[3].kept == 1
    finally:
        s.close()
