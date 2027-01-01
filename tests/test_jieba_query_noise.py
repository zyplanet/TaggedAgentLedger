"""C-QN (T-CQN, ruling 13): jieba query-side noise filter — R1/R2/R3.

Query side only. R1 drops symbol-only tokens, R2 drops the 19 closed-class
single characters in ``JIEBA_SINGLE_NOISE``; ``filter_zh_stopwords`` keeps its
existing semantics; R3 never empties a non-empty query. Index side
(``both_tokens``), the bigram branch and scoring parameters are untouched.
"""
from __future__ import annotations

import re

import pytest

from core import retrieval
from core.retrieval import b4a_tok

SYMBOL_ONLY = re.compile(r"^[\W_]+$")
JIEBA_SINGLE_NOISE_EXPECTED = frozenset(
    "为 从 他 以 们 你 其 她 它 对 我 把 是 给 被 让 跟 这 那".split()
)
# Full forbidden list from the contract §2 R2: polarity negations, conjunctions
# with signal, and content/measure characters must never join the noise set.
FORBIDDEN_IN_NOISE = frozenset(
    "不 没 无 别 未 和 及 或 会 用 问 先 做 有 上 下 内 外 多 少 高 低 各 本 该 每 等 一 个".split()
)


@pytest.fixture(autouse=True)
def _zh_stopwords_on(monkeypatch):
    monkeypatch.delenv(retrieval.ENV_ZH_STOPWORDS, raising=False)


def jq(text: str) -> list[str]:
    return retrieval._jieba_query_zh(text)


# ---- G1 ① pure-symbol filtering + content preserved -------------------------
def test_no_symbol_only_tokens_and_content_kept():
    out = jq("第一组有在训练吗？")
    assert out, "query must not become empty"
    assert not [t for t in out if SYMBOL_ONLY.match(t)], out
    assert "第一组" in out and "训练" in out, out
    assert "是" not in out, out


# ---- G1 ② closed-class single chars dropped; protected chars kept -----------
def test_closed_class_singles_dropped_and_protected_chars_kept():
    out = jq("那根因是什么呢？是我们造成的，还是爱马仕本来就这样？")
    for noise in ("是", "把", "你", "它"):
        assert noise not in out, (noise, out)
    assert not [t for t in out if SYMBOL_ONLY.match(t)], out
    assert "爱马仕" in out and "造成" in out, out

    protected = jq("你不做会先问有没有用它把 是不是 你 它")
    for ch in ("是", "把", "你", "它", "？"):
        assert ch not in protected, (ch, protected)
    for keep in ("不", "做", "会", "先", "问", "用", "是不是"):
        assert keep in protected, (keep, protected)

    mixed = jq("为什么会把这个问题留给你它，先做有不会的")
    for ch in ("是", "把", "你", "它"):
        assert ch not in mixed, (ch, mixed)
    for keep in ("有", "会", "做", "先"):
        assert keep in mixed, (keep, mixed)


# ---- G1 ③ R3: stopword-only query still yields exactly 1 non-symbol token ---
def test_stopword_only_query_keeps_exactly_one_non_symbol_token():
    out = jq("是的吗？")
    assert len(out) == 1, out
    assert not SYMBOL_ONLY.match(out[0]), out


# ---- G1 ④ R3: symbol-only query falls back to one token ---------------------
def test_symbol_only_query_falls_back_to_one_token():
    out = jq("？，。")
    assert len(out) == 1, out


# ---- G1 ⑤ entity fragments survive (jieba splits at / and -) ----------------
def test_entity_fragments_survive_symbol_filter():
    out = [t.lower() for t in jq("HTTP/1.1 超时")]
    assert "http" in out and "1.1" in out, out
    assert "/" not in jq("HTTP/1.1 超时")
    assert "超时" in out, out

    out2 = jq("Content-Type 请求头")
    low2 = [t.lower() for t in out2]
    assert "content" in low2 and "type" in low2, out2
    assert "-" not in out2
    assert "请求" in out2, out2


# ---- G1 ⑥ set guards --------------------------------------------------------
def test_noise_set_is_exactly_the_19_single_chars_and_disjoint_from_forbidden():
    noise = retrieval.JIEBA_SINGLE_NOISE
    assert isinstance(noise, frozenset)
    assert noise == JIEBA_SINGLE_NOISE_EXPECTED
    assert len(noise) == 19
    assert all(len(t) == 1 for t in noise), sorted(noise)
    assert not (noise & FORBIDDEN_IN_NOISE), sorted(noise & FORBIDDEN_IN_NOISE)


# ---- R1/R2 helper directly --------------------------------------------------
def test_filter_helper_drops_symbols_and_19_singles_but_not_longer_words():
    assert retrieval.filter_jieba_query_noise(["，", "？", "。", "…", "__", "_"]) == []
    assert retrieval.filter_jieba_query_noise(["是", "把", "你", "它", "我"]) == []
    # len > 1 is never dropped by R2 even if it contains a noise char
    kept = retrieval.filter_jieba_query_noise(["把握", "你们", "问题", "不", "有"])
    assert kept == ["把握", "你们", "问题", "不", "有"], kept


# ---- R3 with LEDGER_ZH_STOPWORDS=0: R1/R2 still apply, never returns empty ---
def test_zh_stopwords_off_keeps_r1_r2_and_r3(monkeypatch):
    monkeypatch.setenv(retrieval.ENV_ZH_STOPWORDS, "0")
    out = jq("那根因是什么呢？把问题查清楚，你们自己看看它到底怎么了")
    assert not [t for t in out if SYMBOL_ONLY.match(t)], out
    for ch in ("是", "把", "你", "它"):
        assert ch not in out, (ch, out)
    assert "问题" in out and "清楚" in out, out
    # ZH stopwords are NOT filtered when the switch is off
    assert "的" in jq("训练的") or "训练" in jq("训练的")
    sym_only = jq("？，。")
    assert len(sym_only) == 1, sym_only
    noise_only = jq("是你它把？")
    assert noise_only and not [t for t in noise_only if SYMBOL_ONLY.match(t)], noise_only


def test_empty_input_stays_empty():
    assert jq("") == []
    assert jq("   ") == []


# ---- G1 ⑦ golden sentinels: bigram query + index tokens unchanged -----------
GOLDEN_BIGRAM_QUERY = {
    "契约 测试 上线 验收 gate 预算": ["契约", "测试", "上线", "验收", "gate", "预算"],
    "那根因是什么呢？是我们造成的，还是爱马仕本来就这样？": [
        "那根", "根因", "因是", "是什", "什么", "么呢", "们造", "造成", "成的",
        "还是", "是爱", "爱马", "马仕", "仕本", "本来", "来就", "这样",
    ],
    "第一组的训练是不是全全关掉了": [
        "第一", "一组", "组的", "的训", "训练", "练是", "是不", "不是", "是全",
        "全全", "全关", "关掉", "掉了",
    ],
    "训练 日志 归档 索引 状态": ["训练", "日志", "归档", "索引", "状态"],
    "HTTP/1.1 超时 Content-Type 请求头": [
        "http", "1", "1", "超时", "content", "type", "请求", "求头",
    ],
}

GOLDEN_BOTH_TOKENS = {
    "契约 测试 部署 上线 gate 冻结 快照": [
        "契约", "测试", "部署", "上线", "gate", "冻结", "快照",
        "契约", "测试", "部署", "上线", "gate", "冻结", "快照",
    ],
    "那根因是什么呢？是我们造成的": [
        "那根", "根因", "因是", "是什", "什么", "么呢", "们造", "造成", "成的",
        "那根", "因是", "什么", "呢", "？", "是", "我们", "造成", "的",
    ],
    "HTTP/1.1 超时 Content-Type 请求头": [
        "http", "1", "1", "超时", "content", "type", "请求", "求头",
        "http", "/", "1.1", "超时", "content", "-", "type", "请求", "头",
    ],
}


def test_bigram_query_golden_byte_identical():
    for text, expected in GOLDEN_BIGRAM_QUERY.items():
        assert retrieval._bigram_query_zh(text) == expected, text


def test_both_tokens_golden_byte_identical():
    for text, expected in GOLDEN_BOTH_TOKENS.items():
        assert b4a_tok.both_tokens(text) == expected, text
