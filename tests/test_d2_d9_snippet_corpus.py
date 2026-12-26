"""D2 200-char hit-density snippet window + D9 corpus_missing semantics."""

from __future__ import annotations

import json

import pytest

from adapter.provider import LedgerProvider, MAX_ITEM_CHARS, hit_window
from core.store import LedgerStore


@pytest.fixture
def store(tmp_path):
    s = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    yield s
    s.close()


def _provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    p.initialize("s1", hermes_home="C:/scratch/profiles/dev", platform="cli",
                 agent_context="primary", agent_workspace="hermes", cwd="C:/work/alpha")
    return p


# -- D2 ----------------------------------------------------------------------


def test_snippet_window_is_200_chars_and_keeps_original_case():
    body = "前缀填充 " * 60 + "TPOT 延迟上限 30ms 在这里" + " 后缀填充" * 60
    out = hit_window(body, "tpot 延迟上限")
    assert len(out.replace("…", "")) == MAX_ITEM_CHARS == 200
    assert "TPOT 延迟上限" in out  # original uppercase preserved
    assert out.startswith("…") and out.endswith("…")


def test_snippet_prefers_dense_hit_region_over_head_and_tail():
    head = "开头也有 TPOT。" + "填充" * 100
    tail = "结尾 " + "TPOT 延迟上限 " * 6
    text = head + tail
    out = hit_window(text, "TPOT 延迟上限")
    assert out.count("TPOT 延迟上限") >= 3, out[:80]
    assert len(out.replace("…", "")) <= 200


def test_snippet_falls_back_to_head_when_no_query_term_matches():
    text = "x" * 500
    out = hit_window(text, "完全无关的查询")
    assert out == "x" * 200 + "…"


def test_snippet_leaves_short_text_alone():
    assert hit_window("短文本 TPOT", "tpot") == "短文本 TPOT"
    assert hit_window("", "q") == ""


def test_prefetch_snippet_does_not_touch_stored_text_or_tokens(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    long_text = ("无关前缀 " * 60) + "TPOT 延迟上限 30ms " + ("无关后缀 " * 60)
    mem = st.add(kind="fact", tags=["project:alpha"], text=long_text)
    tokens_before = st.conn.execute("SELECT tokens FROM memories WHERE id = ?", (mem.id,)).fetchone()["tokens"]

    text = p.prefetch("TPOT 延迟上限", session_id="s1")
    line = next(ln for ln in text.splitlines() if "TPOT 延迟上限 30ms" in ln)
    assert len(line) <= 200 + 40  # "- [project] (fact) " prefix + snippet + ellipses
    assert "无关前缀" not in line or len(line) < 300
    # stored row and its tokens are untouched
    row = st.conn.execute("SELECT text, tokens FROM memories WHERE id = ?", (mem.id,)).fetchone()
    assert row["text"] == long_text
    assert row["tokens"] == tokens_before
    p.shutdown()


def test_on_pre_compress_carry_uses_the_same_snippet_window(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    long_text = "压缩前要记住的口径 " + ("细节 " * 300)
    mem = st.add(kind="fact", tags=["project:alpha"], text=long_text)
    p.prefetch("压缩前要记住的口径", session_id="s1")
    p.anchor_carrier([mem.id], "car-1")
    carry = p.on_pre_compress([{"role": "user", "content": "别的", "_row_id": 9}])
    # C2: carry text only (no re-injection); carrier_line is the rendered line
    # truncated to 200 chars plus the `(ledger:<id> v<ver>)` suffix.
    assert carry.startswith("## ledger carry (pre-compression)")
    assert "压缩前要记住的口径" in carry
    item_lines = [ln for ln in carry.splitlines() if ln.startswith("- ")]
    assert item_lines
    prefix = item_lines[0].rsplit(" (ledger:", 1)[0]
    assert len(prefix) <= 200 and item_lines[0].endswith(f"(ledger:{mem.id} v1)")
    p.shutdown()


# -- D9 ----------------------------------------------------------------------


def test_corpus_missing_is_store_wide_df_zero(store):
    store.add(kind="fact", tags=["project:p"], text="Redis 缓存淘汰策略 allkeys-lru")
    store.add(kind="fact", tags=["project:p"], text="TPOT 延迟上限 30ms")
    missing = store.corpus_missing("redis 缓存 zzzznotthere")
    assert "zzzznotthere" in missing
    assert "redis" not in missing and "缓存" not in missing
    res = store.tiered_search("redis 缓存 zzzznotthere", session_id="s1", project="p", profile="dev")
    assert "zzzznotthere" in res.corpus_missing
    assert not res.corpus_missing or all(t != "redis" for t in res.corpus_missing)


def test_injected_tail_lists_only_corpus_level_missing(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["project:alpha"], text="TPOT 延迟上限 30ms 基准")
    st.add(kind="fact", tags=["project:alpha"], text="Redis 缓存淘汰策略 allkeys-lru")
    # 缓存 exists in the corpus but not in the TPOT row -> per-hit missing, NOT corpus missing
    text = p.prefetch("TPOT 延迟上限 缓存 zzzznotthere", session_id="s1")
    tail = [ln for ln in text.splitlines() if ln.startswith("corpus missing terms:")]
    assert tail, text
    joined = tail[0]
    assert "zzzznotthere" in joined
    assert "缓存" not in joined
    stats = json.loads(p.handle_tool_call("memory_stats", {}))
    per_hit_missing = [t for it in stats["last_recall"]["items"] for t in it["missing_terms"]]
    assert "缓存" in per_hit_missing, "per-hit missing stays a diagnostic in last_recall.items"
    p.shutdown()
