"""Self-contained golden fixture corpus for TAL issue #4 (batch7).

No external files, no randomness: every document is a literal or a
deterministic padding of one.  Both tokenizer branches (bigram + jieba) run
over the *same* corpus; tokenisation stays in Python (issue #3 §语义定义), so
the Rust kernel only ever sees token lists.

Design notes (each group exists to make one semantic path observable):

* ``ph-*``  — ASCII adjacent word pairs: phrase bonus on/off.
* ``pr-*``  — 5 distinct ASCII query terms (alpha..echo) at controlled
  distances inside / outside the 40-token window and around the
  3-window = 120-token document floor (``pr-119`` vs ``pr-120``).
* ``tie-pr-*`` — two byte-identical 120-token documents, ids inserted in
  non-lexicographic order: tie-break by insertion order **after** the
  proximity boost.
* ``fz-*`` — fuzzy expansion: ``gateway`` (df 2) beats ``gatewar`` (df 1)
  for the typo ``gatewaz``; ``gateway timeout`` is adjacent so a wrong
  "expand before pairs" implementation would invent a phrase.
* ``tie-*`` — two byte-identical short documents: plain BM25 tie-break.
* ``zh-*``  — CJK bigram / jieba word branch coverage.
* ``lat-1`` — Latin diacritic folding (item 7 of issue #4).
* ``mix-1`` — mixed CJK + ASCII.
"""

from __future__ import annotations

FILLER = "filler"


def pad_to(tokens: str, total: int) -> str:
    """``tokens`` followed by the filler word repeated up to ``total`` tokens."""
    words = tokens.split()
    if len(words) > total:
        raise ValueError(f"{tokens!r} already has {len(words)} > {total} tokens")
    return " ".join(words + [FILLER] * (total - len(words)))


def spread(tokens: str, gap: int, total: int) -> str:
    """Query terms separated by ``gap`` filler tokens (deterministic layout)."""
    words = tokens.split()
    out: list[str] = []
    for i, w in enumerate(words):
        out.append(w)
        if i + 1 < len(words):
            out.extend([FILLER] * gap)
    if len(out) < total:
        out.extend([FILLER] * (total - len(out)))
    return " ".join(out)


# Insertion order matters: ties are broken by insertion order, and several ids
# are deliberately NOT in lexicographic order.
DOCS: list[tuple[str, str]] = [
    # ---- phrase path (ASCII adjacency) -----------------------------------
    ("ph-b", "pottery class schedule for beginners in autumn"),
    ("ph-a", "class of pottery is not scheduled this term"),
    # ---- proximity: 5 distinct ASCII terms alpha..echo --------------------
    ("pr-tight", pad_to("alpha bravo charlie delta echo", 120)),
    ("pr-near", spread("alpha bravo charlie delta echo", gap=9, total=120)),
    ("pr-far", spread("alpha bravo charlie delta echo", gap=45, total=185)),
    ("pr-119", pad_to("alpha bravo charlie delta echo", 119)),
    ("pr-120", pad_to("alpha bravo charlie delta echo", 120)),
    # proximity tie: byte-identical 120-token docs, ids inserted b then a
    ("tie-pr-b", pad_to("ember frost glacier harbor ivory", 120)),
    ("tie-pr-a", pad_to("ember frost glacier harbor ivory", 120)),
    # ---- fuzzy expansion --------------------------------------------------
    ("fz-1", "gateway timeout in the control pipe"),
    ("fz-2", "gateway retry backoff policy"),
    ("fz-3", "gatewar ledger note"),
    ("fz-4", "router config for the cluster link"),
    ("fz-big", pad_to("alpha bravo charlie delta gateway", 120)),
    # ---- plain BM25 tie: byte-identical short docs, ids b then a ---------
    ("tie-b", "lorem ipsum dolor"),
    ("tie-a", "lorem ipsum dolor"),
    # ---- CJK --------------------------------------------------------------
    ("zh-1", "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警"),
    ("zh-2", "连接池参数太小会导致服务超时，需要调整连接池大小和缓存预热策略"),
    ("zh-3", "晚餐吃了番茄炒蛋，今天的天气不错"),
    # ---- mixed CJK + ASCII ------------------------------------------------
    ("mix-1", "ledger prefetch 超时 时 control-pipe 掉线 gateway 日志 timeout"),
    # ---- Latin diacritics -------------------------------------------------
    ("lat-1", "café naïve résumé vấn đề"),
]

# query name -> query text.  At most ONE unknown expandable ASCII term per
# query: ``_expand`` iterates ``set(terms)`` (hash-seed dependent order) and
# appends corrections, so a multi-unknown query can reorder float summation in
# the last bit across processes.  That limitation is asserted separately in
# test_b7_semantics.py::test_expand_multi_unknown_set_order_is_nondeterministic.
QUERIES: dict[str, str] = {
    "phrase_exact": "pottery class",
    "phrase_control": "gateway timeout",
    "phrase_typo_neighbor": "gatewaz timeout",
    "prox_exact": "alpha bravo charlie delta echo",
    "prox_near": "alpha bravo charlie delta echo",
    "prox_five_control": "alpha bravo charlie delta gateway",
    "prox_fuzzy_gate": "alpha bravo charlie delta gatewaz",
    "prox_tie": "ember frost glacier harbor ivory",
    "fuzzy_df_competition": "gatewaz",
    "fuzzy_short_threshold": "route",
    "fuzzy_transposition": "routre",
    "tie_short": "lorem ipsum",
    "zh_timeout": "服务超时报警",
    "zh_pool": "连接池参数 缓存预热策略",
    "zh_food": "番茄炒蛋",
    "zh_unknown": "量子纠缠调度器",
    "mixed": "ledger prefetch 超时 掉线",
    "latin": "cafe naive resume van de",
    "punct_only": "？？？……！！！",
    "empty": "",
}

# top_k used for the truncation-boundary layer (issue #4 claim 3).  Cases whose
# boundary is a tie group must carry an explicit annotation in golden_v1.json.
BOUNDARY_TOP_K: dict[str, int] = {
    "phrase_exact": 1,
    "phrase_control": 1,
    "phrase_typo_neighbor": 1,
    "prox_exact": 5,
    "prox_near": 2,
    "prox_five_control": 2,
    "prox_fuzzy_gate": 2,
    "prox_tie": 1,
    "fuzzy_df_competition": 1,
    "fuzzy_short_threshold": 1,
    "fuzzy_transposition": 1,
    "tie_short": 1,
    "zh_timeout": 1,
    "zh_pool": 1,
    "zh_food": 1,
    "zh_unknown": 1,
    "mixed": 1,
    "latin": 1,
    "punct_only": 1,
    "empty": 1,
}

# Path-coverage contract: the golden test asserts these queries actually
# exercise the named path (so the corpus cannot silently stop covering it).
COVERAGE: dict[str, tuple[str, ...]] = {
    "phrase": ("phrase_exact", "phrase_control"),
    "no_phrase_after_expand": ("phrase_typo_neighbor",),
    "proximity": ("prox_exact", "prox_near", "prox_five_control", "prox_tie"),
    "fuzzy": ("fuzzy_df_competition", "fuzzy_transposition", "prox_fuzzy_gate"),
    "tie": ("tie_short", "prox_tie"),
    "cjk": ("zh_timeout", "zh_pool", "zh_food"),
    "empty_result": ("punct_only", "empty", "zh_unknown", "fuzzy_short_threshold"),
}
