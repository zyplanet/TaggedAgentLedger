"""Unit tests for core.query_clean (P0-B prefetch query cleaning)."""

from __future__ import annotations

import pytest

from core.query_clean import (
    FLAG_CODE_BLOCK,
    FLAG_LAST_USER,
    FLAG_TRUNCATED,
    HEAD_CHARS,
    MAX_PREFETCH_QUERY_CHARS,
    TAIL_CHARS,
    clean_prefetch_query,
)

BASE = (
    "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警，"
    "需要你帮忙看一下是不是因为连接池参数的问题。另外顺便确认一下上次说的缓存预热策略，"
    "如果每次请求都要重新建立连接，延迟肯定下不来，麻烦给一个明确的排查顺序和验证方法。"
)

# The verifier's frozen golden queries (same strings as
# prefetch_fix_golden_dev8358955.json).
NOOP_QUERIES = {
    "zh30": BASE[:30],
    "zh200": (BASE * 3)[:200],
    "zh800": (BASE * 7)[:800],
    "mixed_typo": "ledger prefetch timout 每次都超时 control-pipe 掉线 websocket disconnect，为什么 tiered_search 这么慢？",
    "ascii_only": "gateway process event loop starvation due to GIL holding pure python bm25 scoring, prefetch timeout 8s",
    "punct_only": "？？？……！！！",
    "empty": "",
    "unseen_terms": "zzqqxx 不存在词条 量子纠缠调度器 xxyyzz",
}


@pytest.mark.parametrize("name", sorted(NOOP_QUERIES))
def test_golden_noop_queries_are_untouched(name):
    raw = NOOP_QUERIES[name]
    cleaned = clean_prefetch_query(raw)
    assert cleaned.text == raw
    assert cleaned.flags == ()
    assert cleaned.raw_len == len(raw)
    assert cleaned.used_len == len(raw)


@pytest.mark.parametrize("length", [2000, 8000])
def test_long_queries_truncate_to_budget(length):
    raw = (BASE * 100)[:length]
    cleaned = clean_prefetch_query(raw)
    assert cleaned.flags == (FLAG_TRUNCATED,)
    assert cleaned.used_len == len(cleaned.text) <= MAX_PREFETCH_QUERY_CHARS
    assert cleaned.raw_len == length
    head, tail = cleaned.text.split("\n", 1)
    assert len(head) <= HEAD_CHARS and len(tail) <= TAIL_CHARS


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   \n\t  ",
        BASE,
        (BASE * 100)[:8000],
        "User: 第一轮问题\nAssistant: 第一轮回答\nUser: 第二轮问题\nAssistant: 第二轮的冗长回答" * 20,
        "看这段代码：\n```python\nprint('hi')\n```\n为什么会报错？",
        "只有代码\n```\nfoo()\n```",
        "a\r\nb\rc\n\n\n\nd " + "x" * 1000,
        "User:\n  多行块式问题\nAssistant:\n回答",
    ],
    ids=[
        "empty",
        "blank",
        "base300",
        "base8000",
        "transcript",
        "code_block",
        "only_code",
        "crlf_long",
        "block_style_transcript",
    ],
)
def test_clean_is_idempotent(raw):
    once = clean_prefetch_query(raw)
    twice = clean_prefetch_query(once.text)
    assert twice.text == once.text
    assert twice.flags == ()


def test_whitespace_only_query_becomes_empty():
    c = clean_prefetch_query(" \n\t ")
    assert c.text == "" and c.used_len == 0 and c.flags == ()


def test_crlf_and_cr_normalised():
    c = clean_prefetch_query("第一行\r\n第二行\r第三行")
    assert c.text == "第一行\n第二行\n第三行"
    assert c.flags == ()


def test_last_user_block_from_transcript():
    raw = (
        "System: 你是助手\n"
        "User: 上一个问题，关于缓存\n"
        "Assistant: 上一个回答，很长很长\n"
        "#### 用户: 现在这个问题才是要检索的 TPOT 延迟上限\n"
        "Assistant: 这是回答正文\n"
    )
    c = clean_prefetch_query(raw)
    assert c.text == "现在这个问题才是要检索的 TPOT 延迟上限"
    assert c.flags == (FLAG_LAST_USER,)


def test_last_user_block_multiline_style():
    raw = (
        "System:\n你是助手\n"
        "User:\n上一个问题，关于缓存\n"
        "Assistant:\n上一个回答，很长\n"
        "User:\n现在这个问题才是要检索的 TPOT 延迟上限\n"
        "Assistant:\n这是回答正文\n"
    )
    c = clean_prefetch_query(raw)
    assert c.text == "现在这个问题才是要检索的 TPOT 延迟上限"
    assert c.flags == (FLAG_LAST_USER,)


def test_single_role_header_is_not_a_transcript():
    raw = "User: 请帮我看一下连接池超时的问题"
    c = clean_prefetch_query(raw)
    assert c.text == raw and c.flags == ()


def test_non_user_role_headers_do_not_trigger_last_user():
    raw = "System: 规则\nTool: 输出\nAssistant: 回答"
    c = clean_prefetch_query(raw)
    assert c.text == raw and c.flags == ()


def test_last_user_with_empty_block_keeps_text():
    raw = "User: 第一问\nAssistant: 回答\nUser:   \nAssistant: 后面的回答"
    c = clean_prefetch_query(raw)
    assert c.text == raw and c.flags == ()


def test_code_block_removed_with_flag():
    raw = "为什么这个脚本报错？\n```python\nimport os\nprint(os.getcwd())\n```\n日志里是超时报警"
    c = clean_prefetch_query(raw)
    assert c.text == "为什么这个脚本报错？\n日志里是超时报警"
    assert c.flags == (FLAG_CODE_BLOCK,)


def test_unclosed_fence_removes_to_eof():
    raw = "问题：为什么会超时？\n~~~\n没有闭合的代码\n还在代码里"
    c = clean_prefetch_query(raw)
    assert c.text == "问题：为什么会超时？"
    assert c.flags == (FLAG_CODE_BLOCK,)


def test_only_code_block_is_not_stripped_to_empty():
    raw = "```bash\npytest -q\n```"
    c = clean_prefetch_query(raw)
    assert c.text == raw
    assert c.flags == ()


def test_inline_backticks_untouched():
    raw = "为什么 `control-pipe` 会超时，`prefetch` 慢在哪？"
    c = clean_prefetch_query(raw)
    assert c.text == raw and c.flags == ()


def test_blank_line_runs_collapse_to_one():
    raw = "第一段\n\n\n\n第二段\n   \n\n第三段"
    c = clean_prefetch_query(raw)
    assert c.text == "第一段\n\n第二段\n\n第三段"
    assert c.flags == ()


def test_truncation_prefers_word_boundary():
    # spaces every 5 chars -> cut backs off to a space inside the 40-char window
    raw = " ".join(["wordx"] * 400)  # ~2400 chars
    c = clean_prefetch_query(raw)
    assert c.flags == (FLAG_TRUNCATED,)
    head, tail = c.text.split("\n", 1)
    assert len(head) <= HEAD_CHARS and len(tail) <= TAIL_CHARS
    assert head.endswith("wordx") and tail.startswith("wordx")


def test_truncation_hard_cuts_when_no_whitespace():
    raw = "汉" * 1000
    c = clean_prefetch_query(raw)
    assert c.flags == (FLAG_TRUNCATED,)
    head, tail = c.text.split("\n", 1)
    assert len(head) == HEAD_CHARS and len(tail) == TAIL_CHARS
    assert c.used_len == HEAD_CHARS + 1 + TAIL_CHARS == 800


def test_unclosed_fence_containing_user_header_is_not_a_role_header():
    # only one real role header outside the fence: the User: line inside the
    # unclosed fence must not turn this into a transcript
    raw = "User: 帮我看下这个报错的日志\n```\nunclosed fence starts\nUser: 假的角色头在围栏里"
    first = clean_prefetch_query(raw)
    assert "unclosed fence starts" not in first.text
    assert "假的角色头在围栏里" not in first.text
    assert first.text == "User: 帮我看下这个报错的日志"
    assert first.flags == (FLAG_CODE_BLOCK,)
    assert FLAG_LAST_USER not in first.flags
    assert clean_prefetch_query(first.text).text == first.text


def test_fence_containing_role_headers_is_stripped_before_last_user():
    raw = "Assistant: 好的，先贴一下日志\nUser: 帮我看下这个报错\n```\nunclosed fence starts\nUser: 假的"
    first = clean_prefetch_query(raw)
    assert "unclosed fence starts" not in first.text
    assert "假的" not in first.text
    assert first.text == "帮我看下这个报错"
    assert first.flags == (FLAG_LAST_USER, FLAG_CODE_BLOCK)


def test_fuzz_counterexample_from_verifier_is_idempotent():
    raw = (
        "Assistant: 好的，先贴一下日志\nUser: 帮我看下这个报错\nUser: 帮我看下这个报错\n"
        "```\nunclosed fence starts\nUser:   "
    )
    first = clean_prefetch_query(raw)
    second = clean_prefetch_query(first.text)
    assert second.text == first.text
    assert second.flags == ()
    assert first.text == "帮我看下这个报错"
    assert first.flags == (FLAG_LAST_USER, FLAG_CODE_BLOCK)
    assert first.used_len <= MAX_PREFETCH_QUERY_CHARS
    assert clean_prefetch_query(second.text).text == second.text


def test_truncation_seam_converges_to_fixed_point():
    # The head/tail seam introduces a newline in front of a mid-line "Tool:"
    # line; without convergence the next pass would see two role headers.
    raw = "a" * 500 + " Tool:" + "x" * 60 + "\nUser: q\n" + "b" * 325
    first = clean_prefetch_query(raw)
    assert first.flags == (FLAG_LAST_USER, FLAG_TRUNCATED)
    assert first.text == "q\n" + "b" * 325
    assert first.used_len == 327
    assert clean_prefetch_query(first.text).text == first.text


def test_outer_whitespace_strip_exposed_header_converges():
    # 4-space indented header is not a role header on pass 1 (regex allows up
    # to 3 leading spaces); outer strip exposes it, convergence resolves it.
    raw = "    User: 第一轮问题\n\n#### 用户: 第二轮问题"
    first = clean_prefetch_query(raw)
    assert first.text == "第二轮问题"
    assert first.flags == (FLAG_LAST_USER,)
    assert clean_prefetch_query(first.text).text == first.text


def test_truncation_seam_exposes_user_header_converges():
    # seam "\n" puts a mid-line "User:" at a line start; next pass sees
    # User: + Assistant: as a transcript and keeps the last user block
    prefix = "a" * 500 + " User:" + "y" * 60 + "\nAssistant: z\n"
    raw = prefix + "b" * (900 - len(prefix))
    first = clean_prefetch_query(raw)
    assert first.text == "y" * 60
    assert first.flags == (FLAG_LAST_USER, FLAG_TRUNCATED)
    assert first.used_len == 60 <= MAX_PREFETCH_QUERY_CHARS
    assert clean_prefetch_query(first.text).text == first.text
    assert clean_prefetch_query(first.text).flags == ()


def test_truncation_seam_exposes_fence_marker_converges():
    # seam "\n" puts a mid-line ``` opener at a line start; next pass strips
    # from there to EOF (unclosed fence)
    raw = "a" * 500 + " ```" + "y" * 60 + "\nAssistant: z\n" + "b" * 322
    assert len(raw) == 900
    first = clean_prefetch_query(raw)
    assert first.text == "a" * 400
    assert first.flags == (FLAG_CODE_BLOCK, FLAG_TRUNCATED)
    assert first.used_len == 400 <= MAX_PREFETCH_QUERY_CHARS
    assert clean_prefetch_query(first.text).text == first.text


def test_flag_order_is_frozen():
    raw = (
        "User: 旧问题\nAssistant: 回答\n"
        "User: 新问题\n```\ncode\n```\n" + "长" * 1200
    )
    c = clean_prefetch_query(raw)
    assert c.flags == (FLAG_LAST_USER, FLAG_CODE_BLOCK, FLAG_TRUNCATED)
    assert c.flags_csv == "last_user,code_block,truncated"
