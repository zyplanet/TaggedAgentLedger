"""warm_ready additive column + invariant + raw_turn 8000-char truncation."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.models import TieredResult  # noqa: F401
from core.obs.model import ROW_COLUMNS, build_event
from core.store import LedgerStore

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def test_warm_ready_build_event_and_invariant():
    assert "warm_ready" in ROW_COLUMNS
    ev = build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, deadline_hit=True, warm_ready=False)
    assert ev.deadline_hit == 1 and ev.warm_ready == 0
    ok = build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, deadline_hit=False)
    assert ok.deadline_hit == 0 and ok.warm_ready == 1
    with pytest.raises(AssertionError):
        build_event(NOW, "s", "q", [], None, {"duration_ms": 1.0}, deadline_hit=False, warm_ready=False)


def test_tiered_search_warm_ready_flags(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "wr.db", force_branch="bigram")
    try:
        st.add(kind="fact", tags=["project:alpha"], text="部署 脚本 日志 超时报警")
        st.start_prewarm(scopes=[])
        assert st.wait_warm(timeout=10)
        ok = st.tiered_search("部署 脚本 日志", session_id="s1", project="alpha", profile="dev")
        assert ok.deadline_hit is False and ok.warm_ready is True
        monkeypatch.setattr(st, "prepare", lambda *a, **k: False)
        deg = st.tiered_search("部署 脚本 日志", session_id="s1", project="alpha", profile="dev")
        assert deg.deadline_hit is True and deg.warm_ready is False
    finally:
        st.close()


def test_raw_turn_truncated_to_8000_head_tail(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "rt.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path))
    from adapter.provider import LedgerProvider

    p = LedgerProvider()
    try:
        p.initialize("s1", hermes_home=str(tmp_path), platform="cli", agent_context="primary",
                     agent_workspace="hermes", cwd="C:/work/alpha", resumed=False, message_count=0)
        user = "甲" * 5000
        assistant = "乙" * 5000
        p.sync_turn(user, assistant, session_id="s1")
        rows = [m for m in p._store.live_rows() if m.kind == "raw_turn"]
        assert rows
        text = rows[-1].text
        assert len(text) == 8000
        assert text[4000] == "\n"
        assert text.startswith("甲") and text.endswith("乙")
    finally:
        p.shutdown()
