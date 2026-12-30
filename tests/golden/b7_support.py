"""Helpers for the batch7 golden suite (issue #4 + issue #3 boundaries).

Layers:

1. ``make_index`` / ``corpus_items`` — build the vendored B4A BM25 over the
   frozen corpus exactly like ``core.retrieval.build_index`` does, with the
   two bonus knobs overridable so a path (phrase / proximity) can be switched
   off to prove it was actually taken.
2. ``ranking_hex`` / ``boundary_report`` — serialise a full ranking bit-exactly
   (``float.hex``) and answer the layer-① precondition question "is there a
   candidate outside the top_k cut that ties the last inside score?".
3. ``compare_rankings`` — the two-layer comparator of issue #4 claim 3:

   * layer ①: if either side has a tie at the cut, the case **must** carry an
     explicit annotation in the frozen fixture; comparing silently is a
     failure.  The annotation must be truthful (it names the tied ids and the
     tie really exists).
   * layer ②: otherwise ids and exact float bits must match position by
     position.  Nothing is compared with ``all()`` over a possibly empty list:
     an empty expected ranking is only allowed when the fixture says the query
     is expected to be empty.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent
ROOT = GOLDEN_DIR.parents[1]
for _p in (str(GOLDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import corpus as C  # noqa: E402

# Environment knobs that change retrieval behaviour; the golden pins them so a
# shell that exports them cannot silently move the expected numbers.
_NEUTRAL_ENV = {
    "LEDGER_EN_STOPWORDS": "1",
    "LEDGER_ZH_STOPWORDS": "1",
    "LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES": "",
}
_CLEAR_ENV = ("LEDGER_TOKENIZER_BRANCH", "LEDGER_IMPL", "LEDGER_RUST_IMPL")


@contextlib.contextmanager
def pinned_env():
    """Pin the retrieval-affecting env to library defaults for the block."""
    saved = {k: os.environ.get(k) for k in (*_NEUTRAL_ENV, *_CLEAR_ENV)}
    try:
        for k, v in _NEUTRAL_ENV.items():
            os.environ[k] = v
        for k in _CLEAR_ENV:
            os.environ.pop(k, None)
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def corpus_items(branch: str) -> list[tuple[str, list[str]]]:
    """Tokenise the frozen corpus with the given branch (index side)."""
    from core import retrieval

    index_fn, _ = retrieval.tokenizers(branch)
    return [(doc_id, list(index_fn(text))) for doc_id, text in C.DOCS]


def make_index(
    items,
    branch: str = "bigram",
    *,
    phrase_bonus: float | None = None,
    proximity_bonus: float | None = None,
    proximity_window: int | None = None,
    proximity_min_terms: int | None = None,
    proximity_min_doc_tokens: int | None = None,
    fuzzy: bool = True,
):
    """B4A BM25 with ``core.retrieval``'s frozen parameters, knobs overridable."""
    from core import retrieval  # inserts vendor/ on sys.path

    from brain4agent import tokenize as b4a_tok

    index_fn, query_fn = retrieval.tokenizers(branch)
    index = b4a_tok.BM25(
        k1=retrieval.BM25_K1,
        b=retrieval.BM25_B,
        index_fn=index_fn,
        query_fn=query_fn,
        fuzzy=fuzzy,
        normalize=b4a_tok.stem_term,
        phrase_bonus=retrieval.PHRASE_BONUS if phrase_bonus is None else phrase_bonus,
        proximity_bonus=(
            retrieval.PROXIMITY_BONUS if proximity_bonus is None else proximity_bonus
        ),
        proximity_window=(
            retrieval.PROXIMITY_WINDOW if proximity_window is None else proximity_window
        ),
        proximity_min_terms=(
            retrieval.PROXIMITY_MIN_TERMS
            if proximity_min_terms is None
            else proximity_min_terms
        ),
        proximity_min_doc_tokens=(
            retrieval.PROXIMITY_MIN_DOC_TOKENS
            if proximity_min_doc_tokens is None
            else proximity_min_doc_tokens
        ),
    )
    index.index_tokens([(doc_id, list(tokens)) for doc_id, tokens in items])
    return index


def build_shipped_index(branch: str):
    """The production entry point (``core.retrieval.build_index``), forced branch."""
    from core import retrieval

    return retrieval.build_index(corpus_items(branch), force_branch=branch)


def ranking_hex(pairs) -> list[list[str]]:
    """[(doc_id, score)] -> [[doc_id, float.hex(score)]] (bit-exact)."""
    return [[str(doc_id), float(score).hex()] for doc_id, score in pairs]


def ranking_floats(frozen_pairs) -> list[tuple[str, float]]:
    return [(str(doc_id), float.fromhex(h)) for doc_id, h in frozen_pairs]


def expanded_added(index, query: str) -> list[str]:
    """Terms ``_expand`` appended for this query (normalised, dedup-preserving)."""
    raw = [index.normalize(t) for t in index.query_fn(query or "")]
    deduped = list(dict.fromkeys(t for t in raw if t))
    expanded = list(dict.fromkeys(index._expand(deduped)))
    return expanded[len(deduped) :]


def path_flags(branch: str, query: str) -> dict[str, object]:
    """Which scoring paths actually fired for ``query`` (measured, not assumed)."""
    from core import retrieval

    base = build_shipped_index(branch)
    full = base.search(query, top_k=max(1, len(base)))
    on_scores = {doc_id: score for doc_id, score in full}
    items = corpus_items(branch)
    flags: dict[str, object] = {
        "hits": len(full),
        "expanded": expanded_added(base, query),
    }
    for name, kwargs in (
        ("phrase", {"phrase_bonus": 0.0, "proximity_bonus": retrieval.PROXIMITY_BONUS}),
        ("proximity", {"phrase_bonus": retrieval.PHRASE_BONUS, "proximity_bonus": 0.0}),
    ):
        off = make_index(items, branch, **kwargs)
        off_scores = {doc_id: score for doc_id, score in off.search(query, top_k=max(1, len(off)))}
        keys = set(on_scores) | set(off_scores)
        flags[name] = any(on_scores.get(d) != off_scores.get(d) for d in keys)
    return flags


def boundary_report(full: list[tuple[str, float]], top_k: int) -> dict[str, object]:
    """Layer-① precondition on one full ranking.

    ``tied_outside`` lists ids ranked *after* the cut whose score is exactly
    equal (float equality) to the score of the last kept position.  A non-empty
    list means a positional comparison across the cut is not meaningful.
    """
    if top_k < 1:
        raise ValueError("top_k must be >= 1")
    if len(full) <= top_k:
        return {
            "top_k": int(top_k),
            "cut_reached": False,
            "boundary_score_hex": None,
            "tied_outside": [],
        }
    boundary = full[top_k - 1][1]
    tied = [doc_id for doc_id, score in full[top_k:] if score == boundary]
    return {
        "top_k": int(top_k),
        "cut_reached": True,
        "boundary_score_hex": float(boundary).hex(),
        "tied_outside": tied,
    }


class TieBoundaryViolation(AssertionError):
    """Raised when a case with a boundary tie lacks an explicit annotation."""


def compare_rankings(
    live: list[tuple[str, float]],
    frozen: list[list[str]],
    *,
    boundary_top_k: int,
    annotation: str | None,
    label: str,
    allow_ulp: bool = False,
    expect_empty: bool = False,
) -> str:
    """Compare a live ranking with the frozen golden under issue #4 claim 3.

    Returns ``"STRICT"`` (positional bit-exact compare), ``"ANNOTATED-TIE"``
    (boundary tie explicitly annotated; positions strictly before the tie group
    are still compared bit-exactly) or ``"EMPTY-EXPECTED"``.
    """
    expected = ranking_floats(frozen)
    if not expected:
        # 空集不许被 all() 当通过：只有 fixture 明说「该 query 预期空结果」才接受，
        # 且 live 也必须为空。
        if not expect_empty:
            raise AssertionError(f"{label}: frozen ranking empty but case not marked expect_empty")
        if live:
            raise AssertionError(f"{label}: expected empty ranking, got {len(live)} hits: {live[:3]}")
        return "EMPTY-EXPECTED"
    if not live:
        raise AssertionError(
            f"{label}: expected {len(expected)} hits from frozen golden, got 0 (empty result)"
        )
    if len(live) != len(expected):
        raise AssertionError(
            f"{label}: ranking length {len(live)} != frozen {len(expected)}; "
            f"live={[d for d, _ in live][:8]} frozen={[d for d, _ in expected][:8]}"
        )

    live_boundary = boundary_report(live, boundary_top_k)
    frozen_boundary = boundary_report(expected, boundary_top_k)
    tied_live = list(live_boundary["tied_outside"])
    tied_frozen = list(frozen_boundary["tied_outside"])

    if tied_live or tied_frozen:
        # Layer ①: a boundary tie must be annotated explicitly.  Silence is a
        # FAIL (no silent downgrade), and the annotation must be truthful.
        if not annotation:
            raise TieBoundaryViolation(
                f"{label}: tie at the top_k={boundary_top_k} cut "
                f"(live tied_outside={tied_live} frozen={tied_frozen}, "
                f"boundary_score={live_boundary['boundary_score_hex']}) "
                f"but the fixture carries no explicit annotation — refusing to compare"
            )
        missing = [d for d in tied_live if d not in annotation]
        if missing:
            raise TieBoundaryViolation(
                f"{label}: annotation does not name tied ids {missing}: {annotation!r}"
            )
        # The tie group itself is left un-compared (claim 3 forbids inventing a
        # tie-group containment rule); every position strictly above the tie
        # group is still compared bit-exactly.
        boundary_score = live_boundary["boundary_score_hex"]
        first_tie = boundary_top_k - 1
        if boundary_score:
            boundary_val = float.fromhex(boundary_score)
            for i, (_, score) in enumerate(live):
                if score == boundary_val:
                    first_tie = i
                    break
        strict_prefix = min(boundary_top_k - 1, first_tie)
        for i in range(strict_prefix):
            live_id, live_score = live[i]
            exp_id, exp_score = expected[i]
            if live_id != exp_id or live_score.hex() != exp_score.hex():
                raise AssertionError(
                    f"{label}: annotated-tie case prefix mismatch at rank {i}: "
                    f"live=({live_id},{live_score.hex()}) frozen=({exp_id},{exp_score.hex()})"
                )
        return "ANNOTATED-TIE"

    # Layer ②: no tie at the cut -> ids and float bits must match position by position.
    for i, ((live_id, live_score), (exp_id, exp_score)) in enumerate(zip(live, expected, strict=True)):
        if live_id != exp_id:
            raise AssertionError(
                f"{label}: rank {i} id mismatch: live={live_id} frozen={exp_id} "
                f"(live score {live_score.hex()}, frozen score {exp_score.hex()})"
            )
        if live_score.hex() == exp_score.hex():
            continue
        if allow_ulp:
            # tolerance branch only for the documented multi-expansion case
            import math

            if math.isclose(live_score, exp_score, rel_tol=1e-12, abs_tol=1e-15):
                continue
        raise AssertionError(
            f"{label}: rank {i} ({live_id}) score mismatch: "
            f"live={live_score.hex()} frozen={exp_score.hex()} "
            f"(live={live_score!r} frozen={exp_score!r})"
        )
    return "STRICT"
