"""BM25 retrieval over vendored Brain4Agent tokeniser/ranker.

What is vendored and what is ours
---------------------------------
``vendor/brain4agent/tokenize.py`` and ``simhash.py`` are byte-identical copies
of the Brain4Agent snapshot (Apache-2.0, see NOTICE and vendor/brain4agent/
LICENSE). They are not edited: tokeniser split, BM25, phrase bonus, proximity
bonus and stemming all behave exactly as upstream.

Everything else in this module is ours: tokeniser selection (jieba words when
the interpreter can import jieba, CJK bigrams otherwise), the scoped index
cache, and the diagnostic coverage/missing-term fields on each hit.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent.parent / "vendor"
if str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

# A pre-loaded foreign ``brain4agent`` module would make every import below
# silently use someone else's tokenizer. Refuse loudly instead (same guard the
# plugin applies to its generic top-level names).
_loaded_vendor = sys.modules.get("brain4agent")
if _loaded_vendor is not None:
    _origin = getattr(_loaded_vendor, "__file__", None) or getattr(_loaded_vendor, "__path__", None)
    if _origin is not None and str(_VENDOR.resolve()) not in str(_origin):
        raise ImportError(
            f"foreign 'brain4agent' module already loaded from {_origin!r}; "
            f"expected the vendored copy under {_VENDOR}"
        )

from brain4agent import tokenize as b4a_tok  # noqa: E402

# Scoring constants carried over from the B4A store's own defaults. They are the
# base scorer's behaviour, not part of the facade hygiene layer: do not tune
# them from ``_score_hygiene``.
BM25_K1 = 1.5
BM25_B = 0.75
PHRASE_BONUS = 0.3
PROXIMITY_BONUS = 1.5
PROXIMITY_WINDOW = 40
PROXIMITY_MIN_TERMS = 5
PROXIMITY_MIN_DOC_TOKENS = 0

TokenizerPair = tuple[Callable[[str], list[str]], Callable[[str], list[str]]]

_CACHED_PAIR: TokenizerPair | None = None

# D5: English closed-class function words filtered on the QUERY side of the
# bigram branch (the jieba branch already drops B4A's EN_STOPWORDS). Only closed
# classes go in: articles, be/auxiliaries, personal pronouns, demonstrative /
# interrogative words, the purest conjunctions and prepositions. Engineering
# real words are deliberately NOT in this table -- a missed function word is
# recall noise, a filtered real query word loses the hit outright:
#   in on off out up down no not per via all any some so just too more most
#   only very own same each few other both, and any technical noun/parameter
#   name (set get add top key log new old use run test id map net max min ...).
EN_FUNCTION_WORDS: frozenset[str] = frozenset({
    "the", "a", "an",
    "is", "are", "was", "were", "be", "been", "being",
    "has", "have", "had", "do", "does", "did",
    "will", "would", "should", "could", "can",
    "i", "you", "he", "she", "it", "we", "they",
    "me", "him", "her", "us", "them",
    "my", "your", "his", "its", "our", "their",
    "this", "that", "these", "those",
    "which", "who", "what", "when", "where", "why", "how",
    "and", "or", "but", "if", "than", "then",
    "of", "to", "for", "from", "by", "with", "as",
})

EN_STOPWORDS_ENV = "LEDGER_EN_STOPWORDS"


def en_stopwords_enabled() -> bool:
    """``LEDGER_EN_STOPWORDS`` (default on; ``0`` restores the raw bigram query)."""
    import os

    return os.environ.get(EN_STOPWORDS_ENV, "1").strip() != "0"


def _bigram_query(text: str) -> list[str]:
    """Query tokenizer for the bigram branch: B4A ``tokenize`` minus function words.

    Input is lowercased by the tokenizer, so ``The``/``AND`` match the lowercase
    set. The index side keeps every token.
    """
    tokens = b4a_tok.tokenize(text)
    if not en_stopwords_enabled():
        return tokens
    return [t for t in tokens if t not in EN_FUNCTION_WORDS]


# ZH closed-class stopwords, QUERY side only (same rationale as the EN table:
# a missed function word is noise, a filtered engineering word loses the hit).
# Closed classes only: structural particles, modal particles, common
# conjunctions, and single-character preposition/conjunction/adverb forms.
# Engineering real words (功能/特点/状态/记忆/删除/检索/索引/预算/cache/...) are
# never in this table -- see tests/test_tal_batch5.py for the property test.
# Question words stay in b4a_tok.INTERROGATIVES and are not duplicated here.
ZH_STOPWORDS: frozenset[str] = frozenset({
    # structural / aspect particles (4)
    "的", "地", "得", "了",
    # modal particles (9)
    "吗", "呢", "吧", "啊", "呀", "哦", "嘛", "啦", "呗",
    # conjunctions (14)
    "以及", "或者", "但是", "不过", "因为", "所以", "如果", "虽然", "而且",
    "并且", "于是", "然后", "那么", "即使",
    # single-character preposition / conjunction / adverb (19)
    "及", "或", "之", "于", "在", "和", "与", "而", "且", "并", "就", "都",
    "也", "还", "又", "再", "才", "很", "太",
})

ENV_ZH_STOPWORDS = "LEDGER_ZH_STOPWORDS"
_ZH_ON = frozenset({"1", "true", "yes", "on"})
_ZH_OFF = frozenset({"0", "false", "no", "off"})


def parse_zh_stopwords(raw: str | None) -> tuple[bool, str | None]:
    """Parse ``LEDGER_ZH_STOPWORDS`` -> (enabled, warning); default on."""
    text = (raw or "").strip().lower()
    if not text:
        return True, None
    if text in _ZH_ON:
        return True, None
    if text in _ZH_OFF:
        return False, None
    return True, f"invalid {ENV_ZH_STOPWORDS} {raw!r}; using default on"


def zh_stopwords_enabled() -> bool:
    """``LEDGER_ZH_STOPWORDS`` (default on; invalid -> on). Read per call."""
    import os

    enabled, _warning = parse_zh_stopwords(os.environ.get(ENV_ZH_STOPWORDS, ""))
    return enabled


def filter_zh_stopwords(tokens: Sequence[str]) -> list[str]:
    """Drop ZH closed-class stopwords from query tokens (order/dups kept).

    Empty input stays empty (never invents a token). If filtering would empty a
    non-empty query, keep the longest filtered token (first on ties) so the
    query never becomes blank.
    """
    tokens = list(tokens)
    if not zh_stopwords_enabled():
        return tokens
    kept = [t for t in tokens if t not in ZH_STOPWORDS]
    if kept or not tokens:
        return kept
    return [max(tokens, key=len)]


def _zh_wrap(query_fn: Callable[[str], list[str]]) -> Callable[[str], list[str]]:
    """Wrap a query tokenizer with the ZH query-side filter (index side untouched)."""

    def _query(text: str) -> list[str]:
        return filter_zh_stopwords(query_fn(text))

    return _query


_bigram_query_zh = _zh_wrap(_bigram_query)
_jieba_query_zh = _zh_wrap(b4a_tok.query_tokens)


def tokenizer_available() -> bool:
    return b4a_tok.load_jieba() is not None


TOKENIZER_BRANCH_ENV = "LEDGER_TOKENIZER_BRANCH"


def env_tokenizer_branch() -> str | None:
    """Explicit branch from ``LEDGER_TOKENIZER_BRANCH`` (bigram|jieba) or None."""
    import os

    raw = (os.environ.get(TOKENIZER_BRANCH_ENV) or "").strip().lower()
    return raw if raw in ("jieba", "bigram") else None


def tokenizers(force: str | None = None) -> TokenizerPair:
    """Return (index_fn, query_fn).

    ``force`` is a test hook: ``"jieba"`` or ``"bigram"``. Without it an
    explicit ``LEDGER_TOKENIZER_BRANCH`` env value wins (service processes pin
    the branch instead of inheriting whatever the interpreter can import);
    otherwise the choice is what the interpreter can import, cached for the
    process.
    """
    global _CACHED_PAIR
    force = force or env_tokenizer_branch()
    if force == "bigram":
        return b4a_tok.tokenize, _bigram_query_zh
    if force == "jieba":
        return b4a_tok.both_tokens, _jieba_query_zh
    if _CACHED_PAIR is None:
        if b4a_tok.load_jieba() is None:
            _CACHED_PAIR = (b4a_tok.tokenize, _bigram_query_zh)
        else:
            _CACHED_PAIR = (b4a_tok.both_tokens, _jieba_query_zh)
    return _CACHED_PAIR


def tokenizer_branch(force: str | None = None) -> str:
    """``"jieba"`` or ``"bigram"`` — recorded in stats so a benchmark run says
    which tokeniser produced its numbers. Explicit force / env wins."""
    force = force or env_tokenizer_branch()
    if force in ("jieba", "bigram"):
        return force
    return "jieba" if tokenizer_available() else "bigram"


def build_index(
    items: Iterable[tuple[str, Sequence[str]]],
    *,
    force_branch: str | None = None,
) -> b4a_tok.BM25:
    index_fn, query_fn = tokenizers(force_branch)
    index = b4a_tok.BM25(
        k1=BM25_K1,
        b=BM25_B,
        index_fn=index_fn,
        query_fn=query_fn,
        fuzzy=True,
        normalize=b4a_tok.stem_term,
        phrase_bonus=PHRASE_BONUS,
        proximity_bonus=PROXIMITY_BONUS,
        proximity_window=PROXIMITY_WINDOW,
        proximity_min_terms=PROXIMITY_MIN_TERMS,
        proximity_min_doc_tokens=PROXIMITY_MIN_DOC_TOKENS,
    )
    index.index_tokens([(doc_id, list(tokens)) for doc_id, tokens in items])
    return index


def _unseen_weight(index: b4a_tok.BM25) -> float:
    """Weight of a query term the corpus has never contained (ruling 32 / R1).

    B4A's ``_idf_of`` returns 0.0 for df == 0, which would drop such a term out
    of the coverage denominator: a row matching 1 of 4 query words while the
    layer never contained the other 3 scored coverage 1.0 with missing_terms
    non-empty. Unseen terms are weighted like the rarest possible term,
    ``idf(df=1) = log(1 + (N - 0.5) / 1.5)`` (same formula and same ``N``).
    """
    n = float(index._n)
    if n < 1:
        return 0.0
    import math

    return math.log(1.0 + (n - 0.5) / 1.5)


def expanded_query_terms(index: b4a_tok.BM25, query: str) -> list[str]:
    """Normalised query terms as the scorer sees them: deduped, fuzzy-expanded (R2).

    The scorer calls ``index._expand`` on the unknown ASCII words, so coverage
    and missing-term diagnostics must be computed on the same vocabulary —
    otherwise a row that matched only through a corrected typo shows
    coverage 0.0 and is dropped by the D1 admission gate.
    """
    raw = [index.normalize(t) for t in index.query_fn(query or "")]
    deduped = list(dict.fromkeys(t for t in raw if t))
    if not deduped:
        return []
    return list(dict.fromkeys(index._expand(deduped)))


def coverage_fields(
    index: b4a_tok.BM25,
    doc_id: str,
    query: str,
    *,
    q_terms: Sequence[str] | None = None,
) -> tuple[float, tuple[str, ...]]:
    """Diagnostic idf-weighted coverage of the query by one document.

    Ruling 30/32: df==0 terms carry the rarest-term weight (so ``coverage ==
    1.0`` iff ``missing_terms == ()`` for a non-empty corpus), and terms are the
    scorer's expanded vocabulary (fuzzy hits count). Only reported, never scored
    by default.

    ``q_terms`` (keyword-only): the caller already computed
    ``expanded_query_terms(index, query)`` for this same ``index`` and reuses it
    across candidates — cost is O(candidates x query terms) otherwise, because
    every call re-tokenises and fuzzy-expands the whole query. Passing ``None``
    keeps the old per-call computation (bit-for-bit identical result).
    """
    pos = index._order.get(doc_id)
    if q_terms is None:
        q_terms = expanded_query_terms(index, query)
    if not q_terms:
        return 0.0, ()
    if pos is None:
        return 0.0, tuple(q_terms)
    counts = index._docs[pos]
    unseen = _unseen_weight(index)
    total = 0.0
    hit = 0.0
    missing: list[str] = []
    for term in q_terms:
        idf = index._idf_of(term)
        weight = idf if idf > 0.0 else unseen
        total += weight
        if counts.get(term, 0):
            hit += weight
        else:
            missing.append(term)
    coverage = (hit / total) if total > 0 else 0.0
    return coverage, tuple(missing)


__all__ = [
    "BM25_B",
    "BM25_K1",
    "PHRASE_BONUS",
    "PROXIMITY_BONUS",
    "PROXIMITY_MIN_TERMS",
    "PROXIMITY_MIN_DOC_TOKENS",
    "PROXIMITY_WINDOW",
    "b4a_tok",
    "EN_FUNCTION_WORDS",
    "EN_STOPWORDS_ENV",
    "ENV_ZH_STOPWORDS",
    "ZH_STOPWORDS",
    "build_index",
    "coverage_fields",
    "en_stopwords_enabled",
    "expanded_query_terms",
    "filter_zh_stopwords",
    "parse_zh_stopwords",
    "tokenizer_available",
    "tokenizer_branch",
    "tokenizers",
    "zh_stopwords_enabled",
]
