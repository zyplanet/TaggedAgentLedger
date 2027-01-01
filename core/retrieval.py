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

import re
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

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

from core import _backend  # noqa: E402  (scoring backend: Rust kernel or Python)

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

# C-QN: single-character CLOSED-CLASS noise of the jieba query branch (R2).
# jieba emitted these as standalone query tokens with very high df (是 22%,
# 把 19.7%, 你 14.5%, 它 12.5% ...), filling the candidate slate so session
# dedupe emptied injections. 19 single characters, verbatim; closed classes
# only (pronouns / copula / coverbs). NEVER add polarity negations
# (不 没 无 别 未), conjunctions with signal (和 及 或) or content/measure
# characters (会 用 问 先 做 有 上 下 内 外 多 少 高 低 各 本 该 每 等 一 个) --
# a filtered real signal word loses the hit outright. The len==1 guard means
# two-character words (把握, 你们, 问题 ...) are never touched.
JIEBA_SINGLE_NOISE: frozenset[str] = frozenset(
    "为 从 他 以 们 你 其 她 它 对 我 把 是 给 被 让 跟 这 那".split()
)

# R1: a token made only of \W (or underscore) characters is pure punctuation /
# symbols -- structural test, not a punctuation blacklist (，。？… 、（） etc.).
_JIEBA_SYMBOL_ONLY = re.compile(r"^[\W_]+$")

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


def filter_jieba_query_noise(tokens: Sequence[str]) -> list[str]:
    """C-QN R1 + R2: drop pure-symbol tokens and the 19 closed-class singles.

    Order/dups are preserved; never adds tokens and never empties on purpose
    (the never-empty guarantee is R3 in ``_jieba_query_zh``). Index side,
    bigram branch and scoring parameters are not involved.
    """
    return [
        t
        for t in tokens
        if not _JIEBA_SYMBOL_ONLY.match(t)
        and not (len(t) == 1 and t in JIEBA_SINGLE_NOISE)
    ]


def _jieba_query_zh(text: str) -> list[str]:
    """Query tokenizer of the jieba branch: B4A query tokens -> R1/R2 -> ZH stopwords.

    R3: if a non-empty raw token list is filtered down to nothing, fall back to
    the longest non-symbol raw token (first on ties); if every raw token is
    symbol-only, take the longest raw token (first on ties). Empty input stays
    empty. ``filter_zh_stopwords`` keeps its own fallback and
    ``LEDGER_ZH_STOPWORDS`` switch semantics (R1/R2 run regardless of it).
    """
    raw = list(b4a_tok.query_tokens(text))
    out = filter_zh_stopwords(filter_jieba_query_noise(raw))
    if out or not raw:
        return out
    non_symbol = [t for t in raw if not _JIEBA_SYMBOL_ONLY.match(t)]
    if non_symbol:
        return [max(non_symbol, key=len)]
    return [max(raw, key=len)]


def load_jieba():
    """Import jieba, preferring the vendored 0.42.1 copy (vendor/ is sys.path[0]).

    A ``jieba`` module already loaded from somewhere else (site-packages) is
    never used silently — the two copies would tokenize differently. Returns
    ``None`` when jieba is not importable at all (the caller falls back to
    bigram with a fixed warning).
    """
    import logging

    def _quiet(mod):
        try:
            mod.setLogLevel(logging.ERROR)
        except Exception:  # noqa: BLE001 - setLogLevel is optional for callers
            pass
        return mod

    mod = b4a_tok.load_jieba()
    if mod is None:
        return None
    origin = str(getattr(mod, "__file__", "") or "")
    expected = (_VENDOR / "jieba").resolve()
    inside = False
    if origin:
        try:
            inside = Path(origin).resolve().is_relative_to(expected)
        except Exception:  # noqa: BLE001 - exotic origin: treat as foreign
            inside = False
    if not inside:
        raise ImportError(
            f"foreign 'jieba' module already loaded from {origin!r}; "
            f"expected the vendored 0.42.1 copy under {expected}"
        )
    return _quiet(mod)


def tokenizer_available() -> bool:
    return b4a_tok.load_jieba() is not None


TOKENIZER_BRANCH_ENV = "LEDGER_TOKENIZER_BRANCH"

#: Fixed warning when LEDGER_TOKENIZER_BRANCH asks for jieba but the vendored
#: (or site-packages) jieba cannot be imported.
JIEBA_UNAVAILABLE_WARNING = (
    f"{TOKENIZER_BRANCH_ENV}=jieba requested but jieba is not importable; using bigram"
)


def parse_tokenizer_branch(raw: str | None) -> tuple[str, str | None]:
    """Pure: ``LEDGER_TOKENIZER_BRANCH`` text -> ``(branch, warning | None)``.

    Contract C1: unset/empty -> ``bigram``; ``bigram``/``jieba``
    (strip + lower, case-insensitive) -> that branch; anything else ->
    ``bigram`` + a fixed warning. Does NOT read the environment (same shape as
    ``parse_zh_stopwords``), so every caller shares one source of truth.
    """
    text = ("" if raw is None else str(raw)).strip().lower()
    if not text or text == "bigram":
        return "bigram", None
    if text == "jieba":
        return "jieba", None
    return "bigram", f"invalid {TOKENIZER_BRANCH_ENV} {raw!r}; using bigram"


def resolve_tokenizer_branch(raw: str | None) -> tuple[str, str | None]:
    """``parse_tokenizer_branch`` + availability: jieba must be importable.

    ``jieba`` requested but ``load_jieba() is None`` -> ``bigram`` + the fixed
    unavailability warning. Never auto-selects jieba: the default branch is
    bigram even on an interpreter that has jieba installed (contract C1).
    """
    branch, warning = parse_tokenizer_branch(raw)
    if branch == "jieba" and b4a_tok.load_jieba() is None:
        return "bigram", JIEBA_UNAVAILABLE_WARNING
    return branch, warning


def env_tokenizer_branch() -> str:
    """Effective branch from the environment (default ``bigram``)."""
    import os

    branch, _warning = resolve_tokenizer_branch(os.environ.get(TOKENIZER_BRANCH_ENV, ""))
    return branch


def tokenizers(force: str | None = None) -> TokenizerPair:
    """Return ``(index_fn, query_fn)`` for the active tokenizer branch.

    ``force`` is a test hook (``"jieba"`` | ``"bigram"``): it bypasses the env
    and the availability check (vendor behaviour: force jieba without jieba
    silently degrades to bigram). Without it the branch is
    ``resolve_tokenizer_branch(LEDGER_TOKENIZER_BRANCH)`` -- default ``bigram``,
    never auto-detected from what the interpreter can import.
    """
    branch = force if force in ("jieba", "bigram") else env_tokenizer_branch()
    if branch == "jieba":
        return b4a_tok.both_tokens, _jieba_query_zh
    return b4a_tok.tokenize, _bigram_query_zh


def tokenizer_branch(force: str | None = None) -> str:
    """``"jieba"`` or ``"bigram"`` — recorded in stats so a benchmark run says
    which tokeniser produced its numbers. Explicit force wins; otherwise the
    env-resolved branch (default bigram)."""
    if force in ("jieba", "bigram"):
        return force
    return env_tokenizer_branch()


def _deletion_signatures(term: str) -> tuple[str, ...]:
    """The term plus every single-deletion string (candidate index keys).

    Two terms within one edit share at least one signature: a substitution or
    adjacent transposition deletes the differing/swapped position to a common
    string, and a one-character insertion/deletion makes the shorter term the
    longer one's own signature (hence the term itself is included).
    """
    out = [term]
    for i in range(len(term)):
        out.append(term[:i] + term[i + 1 :])
    return tuple(dict.fromkeys(out))


def _expand_indexed(index: Any, terms: list[str]) -> list[str]:
    """Reference ``BM25._expand`` with an indexed candidate lookup.

    Walks a deletion-signature candidate index built from ``index._df``
    instead of the whole ``_fuzzy_candidates()`` vocabulary (issue #3 entry
    gate). The selected word per unknown is identical to the vendored scan:
    candidates are visited in ``_df`` insertion order and the first word with
    the strictly largest df wins; the six-letter query threshold, the
    ASCII-alphabetic guard and ``_within_one_edit`` are the reference's.

    Unknown words are visited in first-appearance order (the reference
    iterates a ``set``, whose order depends on ``PYTHONHASHSEED``); the word
    chosen per unknown is identical.
    """
    if not index.fuzzy:
        return terms
    out = list(terms)
    df = index._df
    cached = getattr(index, "_ledger_fuzzy", None)
    for term in dict.fromkeys(terms):
        if term in df or len(term) < 6 or not term.isascii() or not term.isalpha():
            continue
        if cached is None:
            cached = _ledger_fuzzy_index(index)
        sigs, rank = cached
        n = len(term)
        cands: set[str] = set()
        for sig in _deletion_signatures(term):
            bucket = sigs.get(sig)
            if bucket:
                cands.update(bucket)
        best: str | None = None
        best_df = -1
        for candidate in sorted(cands, key=rank.__getitem__):
            count = df[candidate]
            if count <= best_df or abs(len(candidate) - n) > 1:
                continue
            if b4a_tok._within_one_edit(term, candidate):
                best = candidate
                best_df = count
        if best is not None and best not in out:
            out.append(best)
    return out


def _ledger_fuzzy_index(index: Any):
    """Lazy (signature buckets, ``_df``-order rank) for ``_expand_indexed``."""
    sigs: dict[str, list[str]] = {}
    rank: dict[str, int] = {}
    for pos, term in enumerate(index._df):
        if len(term) < 5 or not term.isascii() or not term.isalpha():
            continue
        rank[term] = pos
        for sig in _deletion_signatures(term):
            bucket = sigs.get(sig)
            if bucket is None:
                sigs[sig] = [term]
            else:
                bucket.append(term)
    cached = (sigs, rank)
    index._ledger_fuzzy = cached
    return cached


def _idf_of_python(index: Any, term: str) -> float:
    """Reference ``BM25._idf_of`` from the Python tables (0.0 when df == 0)."""
    n = float(index._n)
    df = index._df.get(term) or 0
    if not df or n < 1:
        return 0.0
    import math

    return math.log(1.0 + (n - df + 0.5) / (df + 0.5))


def _index_config() -> dict[str, Any]:
    return {
        "k1": BM25_K1,
        "b": BM25_B,
        "fuzzy": True,
        "phrase_bonus": PHRASE_BONUS,
        "proximity_bonus": PROXIMITY_BONUS,
        "proximity_window": PROXIMITY_WINDOW,
        "proximity_min_terms": PROXIMITY_MIN_TERMS,
        "proximity_min_doc_tokens": PROXIMITY_MIN_DOC_TOKENS,
    }


class _LedgerBM25(b4a_tok.BM25):
    """Vendored BM25 with the ledger-side ``_expand`` acceleration.

    Used for every index when the Rust kernel is unavailable (fallback path)
    and as the Python side of a scored view. ``_expand`` walks a
    deletion-signature candidate index instead of the whole vocabulary;
    everything else is the vendored implementation, untouched.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._ledger_fuzzy = None  # lazy (signature buckets, df-order rank)
        self._rs_kernel = None  # always None here: Python scores this index
        self._rs_view = False

    def index_tokens(self, items) -> None:
        super().index_tokens(items)
        self._ledger_fuzzy = None

    def add_document(self, doc_id: str, tokens: list[str]) -> bool:
        ok = super().add_document(doc_id, tokens)
        if ok:
            self._ledger_fuzzy = None
        return ok

    def set_document(self, doc_id: str, tokens: list[str]) -> bool:
        ok = super().set_document(doc_id, tokens)
        if ok:
            self._ledger_fuzzy = None
        return ok

    def search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        hits, _impl = _backend.backend().search(self, query, top_k)
        return hits

    def _python_search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        """Vendored Python scoring (never recurses into the backend)."""
        return b4a_tok.BM25.search(self, query, top_k)

    def _expand(self, terms: list[str]) -> list[str]:
        return _expand_indexed(self, terms)

    # -- table hooks shared with the Rust index adapter ----------------------
    def doc_ids(self) -> list[str]:
        return list(self._ids)

    def total_len(self) -> int:
        return int(sum(self._lens))

    def df_counter(self):
        from collections import Counter

        return Counter(self._df)

    def doc_term_counts(self, doc_id: str):
        pos = self._order.get(doc_id)
        if pos is None:
            return None
        return self._docs[pos]

    def doc_len(self, doc_id: str):
        pos = self._order.get(doc_id)
        if pos is None:
            return None
        return int(self._lens[pos])


def _as_tokens(tokens: "str | Sequence[str]") -> Sequence[str]:
    """Token sequence for the Python-side consumers of an index entry.

    Contract A7 addendum: ``build_index`` accepts either the persisted
    ``memories.tokens`` string or an already split token sequence. Rust scores
    a string entry without a join (the kernel splits on runs of Python
    whitespace, exactly ``str.split()``); the lazy Python tables and the
    vendored fallback split it here on first use.
    """
    return tokens.split() if type(tokens) is str else tokens


class RustIndex:
    """Rust-backed index exposed through the vendor BM25 surface core uses.

    Built by :func:`build_index` when the kernel is available. The Rust kernel
    owns postings, pair postings, sequences, lengths and df, and scores every
    query. The Python-only tables that a few callers still read (``_docs``,
    ``_df``, ``_lens``, ``_order``, ``_ids``, ``_seqs``, ``_postings``,
    ``_pair_postings``, ``_n``, ``_avgdl``) are materialized from the retained
    tokens on first access and cached, so a full build never pays for them.

    ``_python_search`` builds the vendored Python index on demand: it is the
    fallback used when a Rust call raises (core/_backend.py) and must return
    exactly the same hits.
    """

    _LAZY_NAMES = frozenset({
        "_ids", "_order", "_n", "_lens", "_avgdl", "_df", "_docs", "_seqs",
        "_postings", "_pair_postings", "_idf", "_fuzzy_vocab", "_stats_stale",
        "_ledger_fuzzy",
    })

    def __init__(self, kernel: Any, prepared: list[tuple[str, list[str]]], *,
                 index_fn: Callable[[str], list[str]],
                 query_fn: Callable[[str], list[str]],
                 config: dict[str, Any]) -> None:
        self._rs_kernel = kernel
        self._rs_view = False
        self._prepared = prepared
        self._pos = {doc_id: pos for pos, (doc_id, _toks) in enumerate(prepared)}
        self.index_fn = index_fn
        self.query_fn = query_fn
        self.normalize = b4a_tok.stem_term
        for key, value in config.items():
            setattr(self, key, value)
        self._lazy_store: dict[str, Any] = {}
        self._py_fallback = None

    # -- lazy vendor tables --------------------------------------------------
    def __getattr__(self, name: str) -> Any:
        if name in RustIndex._LAZY_NAMES:
            return self._materialize(name)
        raise AttributeError(name)

    def _materialize(self, name: str) -> Any:
        store = self.__dict__.get("_lazy_store")
        if store is not None and name in store:
            return store[name]
        kernel = self._rs_kernel
        if name == "_ids":
            value = [doc_id for doc_id, _toks in self._prepared]
        elif name == "_order":
            value = {doc_id: pos for pos, (doc_id, _t) in enumerate(self._prepared)}
        elif name == "_n":
            value = len(self._prepared)
        elif name == "_lens":
            value = kernel.lens_list()
        elif name == "_avgdl":
            n = len(self._prepared)
            value = (kernel.total_len() / n) if n else 0.0
        elif name == "_df":
            from collections import Counter

            value = Counter(dict(kernel.df_items()))
        elif name == "_docs":
            norm = self.normalize
            from collections import Counter

            value = [
                Counter(norm(t) for t in _as_tokens(toks)) for _doc, toks in self._prepared
            ]
        elif name == "_seqs":
            norm = self.normalize
            value = [[norm(t) for t in _as_tokens(toks)] for _doc, toks in self._prepared]
        elif name == "_postings":
            value = {}
            for pos, counts in enumerate(self._docs):
                for term, tf in counts.items():
                    value.setdefault(term, []).append((pos, tf))
        elif name == "_pair_postings":
            value = {}
            for pos, seq in enumerate(self._seqs):
                pairs = dict.fromkeys(
                    f"{a} {b}"
                    for a, b in zip(seq, seq[1:])
                    if b4a_tok._phrasable(a) and b4a_tok._phrasable(b)
                )
                for pair in pairs:
                    value.setdefault(pair, []).append(pos)
        elif name == "_idf":
            value = {}
        elif name == "_fuzzy_vocab":
            value = None
        elif name == "_stats_stale":
            value = False
        elif name == "_ledger_fuzzy":
            value = None
        else:  # pragma: no cover - guarded by _LAZY_NAMES
            raise AttributeError(name)
        self.__dict__.setdefault("_lazy_store", {})[name] = value
        setattr(self, name, value)
        return value

    def _invalidate_tables(self) -> None:
        self._lazy_store = {}
        self._py_fallback = None
        for name in ("_ids", "_order", "_n", "_lens", "_avgdl", "_df", "_docs",
                     "_seqs", "_postings", "_pair_postings", "_ledger_fuzzy"):
            self.__dict__.pop(name, None)

    # -- vendor BM25 surface -------------------------------------------------
    def __len__(self) -> int:
        return len(self._prepared)

    def search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        hits, _impl = _backend.backend().search(self, query, top_k)
        return hits

    def add_document(self, doc_id: str, tokens: "str | Sequence[str]") -> bool:
        if not self._rs_kernel.add_document(str(doc_id), _backend.token_blob(tokens)):
            return False
        key = str(doc_id)
        self._pos[key] = len(self._prepared)
        self._prepared.append((key, tokens if type(tokens) is str else list(tokens)))
        self._invalidate_tables()
        return True

    def set_document(self, doc_id: str, tokens: "str | Sequence[str]") -> bool:
        if not self._rs_kernel.set_document(str(doc_id), _backend.token_blob(tokens)):
            return False
        key = str(doc_id)
        pos = self._pos.get(key)
        if pos is not None:
            self._prepared[pos] = (key, tokens if type(tokens) is str else list(tokens))
        self._invalidate_tables()
        return True

    def _expand(self, terms: list[str]) -> list[str]:
        kernel = self._rs_kernel
        if kernel is not None:
            return kernel.expand_terms(list(terms))
        return _expand_indexed(self, terms)

    def _idf_of(self, term: str) -> float:
        kernel = self._rs_kernel
        if kernel is not None:
            return float(kernel.idf_of(term))
        return _idf_of_python(self, term)

    # -- table hooks shared with the vendor object ---------------------------
    def doc_ids(self) -> list[str]:
        kernel = self._rs_kernel
        if kernel is not None:
            return kernel.doc_ids()
        return [doc_id for doc_id, _toks in self._prepared]

    def total_len(self) -> int:
        kernel = self._rs_kernel
        if kernel is not None:
            return int(kernel.total_len())
        return sum(len(_as_tokens(toks)) for _doc, toks in self._prepared)

    def df_counter(self):
        from collections import Counter

        kernel = self._rs_kernel
        if kernel is not None:
            return Counter(dict(kernel.df_items()))
        return Counter(self._df)

    def doc_term_counts(self, doc_id: str):
        kernel = self._rs_kernel
        if kernel is not None:
            items = kernel.doc_term_counts(str(doc_id))
            return None if items is None else dict(items)
        pos = self._pos.get(str(doc_id))
        if pos is None:
            return None
        counters = self._docs
        return counters[pos]

    def doc_len(self, doc_id: str):
        kernel = self._rs_kernel
        if kernel is not None:
            value = kernel.doc_len(str(doc_id))
            return None if value is None else int(value)
        pos = self._pos.get(str(doc_id))
        if pos is None:
            return None
        return len(_as_tokens(self._prepared[pos][1]))

    # -- python fallback -----------------------------------------------------
    def _python_index(self) -> _LedgerBM25:
        idx = self.__dict__.get("_py_fallback")
        if idx is None:
            idx = _build_python_index(
                [(doc_id, _as_tokens(toks)) for doc_id, toks in self._prepared],
                self.index_fn,
                self.query_fn,
            )
            self.__dict__["_py_fallback"] = idx
        return idx

    def _python_search(self, query: str, top_k: int = 10) -> list[tuple[str, float]]:
        return self._python_index()._python_search(query, top_k)


def _build_python_index(
    prepared: list[tuple[str, Sequence[str]]],
    index_fn: Callable[[str], list[str]],
    query_fn: Callable[[str], list[str]],
) -> _LedgerBM25:
    """Vendored Python BM25 with the ledger ``_expand`` acceleration."""
    index = _LedgerBM25(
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
    # A str entry (raw `memories.tokens` string) is split here: the vendored
    # BM25 only ever sees token lists.
    index.index_tokens([(doc_id, _as_tokens(toks)) for doc_id, toks in prepared])
    return index


def build_index(
    items: Iterable[tuple[str, Sequence[str]]],
    *,
    force_branch: str | None = None,
) -> Any:
    """Build a scoring index (same signature for both backends).

    Rust path: the kernel builds the index directly from the persisted raw
    tokens (batch6 §7.2 — tokenisation stays in Python) and the returned
    ``RustIndex`` keeps the vendor surface; ~150-250 ms for a 5000-row corpus
    instead of the seconds the Python tables take. Python path (kernel absent
    or build failed): the vendored BM25 subclass, unchanged semantics.
    """
    index_fn, query_fn = tokenizers(force_branch)
    # Token sequences are treated as immutable (the store replaces lists rather
    # than mutating them), so an existing list is reused instead of copied:
    # copying the 1.9M-token corpus cost more than the Rust build itself.
    # Contract A7 addendum: `tokens` is either the persisted `memories.tokens`
    # string (the kernel splits it on Python whitespace, no join on this side)
    # or an already split token sequence (whitespace tokens rejected by
    # `token_blob`). Both entries build the same index.
    prepared: list[tuple[str, Any]] = []
    for doc_id, tokens in items:
        key = doc_id if type(doc_id) is str else str(doc_id)
        if type(tokens) is str or type(tokens) is list:
            prepared.append((key, tokens))
        else:
            prepared.append((key, list(tokens)))
    config = _index_config()
    kernel = _backend.backend().build_kernel(prepared, config)
    if kernel is not None:
        return RustIndex(kernel, prepared, index_fn=index_fn, query_fn=query_fn, config=config)
    return _build_python_index(prepared, index_fn, query_fn)


def search_traced(
    index: Any, query: str, *, top_k: int = 10
) -> tuple[list[tuple[str, float]], str]:
    """Score ``query`` through the backend, returning ``(hits, impl)``.

    ``impl`` is the frozen value written to ``recall_event.impl``; objects the
    backend does not know (a plain vendored BM25 built by a test) score in
    Python and report ``python``. A composite index (``CombinedIndex``) has its
    own ``search_traced`` that scores base + overlay layers through the same
    backend and aggregates the per-part ``impl``.
    """
    own = getattr(index, "search_traced", None)
    if own is not None:
        return own(query, top_k=top_k)
    # An instance-level ``search`` override is an explicit hook (tests and
    # callers swap it to observe or delay scoring): respect it instead of
    # bypassing it through the backend. The backend did not score, so the
    # event records ``python``.
    override = getattr(index, "__dict__", {}).get("search")
    if override is not None:
        return override(query, top_k=top_k), _backend.IMPL_PYTHON
    return _backend.backend().search(index, query, top_k)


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


def _doc_term_counts(index: Any, doc_id: str):
    """Per-document term counts via the index table hook (Python or Rust)."""
    hook = getattr(index, "doc_term_counts", None)
    if hook is not None:
        return hook(doc_id)
    pos = index._order.get(doc_id)
    if pos is None:
        return None
    return index._docs[pos]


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
    if q_terms is None:
        q_terms = expanded_query_terms(index, query)
    if not q_terms:
        return 0.0, ()
    counts = _doc_term_counts(index, doc_id)
    if counts is None:
        return 0.0, tuple(q_terms)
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
    "search_traced",
    "expanded_query_terms",
    "filter_zh_stopwords",
    "parse_zh_stopwords",
    "parse_tokenizer_branch",
    "resolve_tokenizer_branch",
    "JIEBA_UNAVAILABLE_WARNING",
    "load_jieba",
    "tokenizer_available",
    "tokenizer_branch",
    "tokenizers",
    "zh_stopwords_enabled",
]
