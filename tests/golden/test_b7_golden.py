"""Batch7 golden test — issue #4 claim 1 (bit-exact golden) + claim 3 (tie layers).

The frozen artifact ``golden_v1.json`` is generated from the Python reference
(``gen_golden.py``) and committed; this file compares the live vendored scorer
against it on every query, for both tokenizer branches, with the two-layer
assertion rule of issue #4 claim 3.

Fail modes that are explicitly NOT allowed here:

* silent downgrade — a tie at the top_k cut without an annotation raises
  ``TieBoundaryViolation`` (the comparator refuses to compare);
* tautology — the expected values come from the frozen file, not from a
  recomputation inside the same call;
* empty ``all()`` — an empty expected ranking is only accepted for queries the
  fixture marks ``expect_empty``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

GOLDEN_DIR = Path(__file__).resolve().parent
ROOT = GOLDEN_DIR.parents[1]
for _p in (str(GOLDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import b7_support as S  # noqa: E402
import corpus as C  # noqa: E402
from gen_golden import GOLDEN_PATH, _corpus_sha  # noqa: E402


@pytest.fixture(scope="module")
def golden() -> dict:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def indexes():
    from brain4agent import tokenize as b4a_tok

    out = {}
    with S.pinned_env():
        out["bigram"] = S.build_shipped_index("bigram")
        if b4a_tok.load_jieba() is not None:
            out["jieba"] = S.build_shipped_index("jieba")
    return out


def _require_branch(indexes, branch):
    if branch not in indexes:
        pytest.fail(
            f"jieba branch golden requires an interpreter with jieba "
            f"(system python3, 0.42.1); forced bigram fallback would fake coverage. "
            f"Current interpreter: {sys.executable}"
        )
    return indexes[branch]


def test_golden_fixture_is_not_stale(golden):
    """Corpus edits without regenerating the frozen artifact must fail."""
    assert golden["schema"] == "b7-golden-v1"
    assert golden["corpus_sha"] == _corpus_sha(), (
        "tests/golden/corpus.py changed but golden_v1.json was not regenerated "
        "(run: python3 tests/golden/gen_golden.py)"
    )
    from core import retrieval

    params = golden["params"]
    assert params["phrase_bonus"] == retrieval.PHRASE_BONUS
    assert params["proximity_bonus"] == retrieval.PROXIMITY_BONUS
    assert params["proximity_window"] == retrieval.PROXIMITY_WINDOW
    assert params["proximity_min_terms"] == retrieval.PROXIMITY_MIN_TERMS
    assert params["proximity_min_doc_tokens"] == retrieval.PROXIMITY_MIN_DOC_TOKENS
    assert params["fuzzy"] is True
    assert set(golden["branches"]) == {"bigram", "jieba"}
    for branch in ("bigram", "jieba"):
        assert set(golden["branches"][branch]["queries"]) == set(C.QUERIES), (
            f"{branch}: golden query set drifted from corpus.QUERIES"
        )


@pytest.mark.parametrize("branch", ["bigram", "jieba"])
def test_live_python_matches_frozen_golden(golden, indexes, branch):
    index = _require_branch(indexes, branch)
    doc = golden["branches"][branch]
    statuses = {}
    with S.pinned_env():
        for name, case in doc["queries"].items():
            query = case["query"]
            assert query == C.QUERIES[name]
            live = index.search(query, top_k=max(1, len(index)))
            status = S.compare_rankings(
                live,
                case["ranking"],
                boundary_top_k=case["boundary_top_k"],
                annotation=case["annotation"],
                label=f"{branch}/{name}",
                expect_empty=case["expect_empty"],
            )
            statuses[name] = status
            # path flags must still be the same shape as the frozen ones
            flags = S.path_flags(branch, query)
            for key in ("phrase", "proximity", "expanded", "hits"):
                assert flags[key] == case["paths"][key], (
                    f"{branch}/{name}: path flag {key!r} changed "
                    f"live={flags[key]!r} frozen={case['paths'][key]!r}"
                )
    assert statuses, "no queries checked"
    # both boundary layers were exercised (this is the claim-3 evidence surface)
    assert "ANNOTATED-TIE" in statuses.values(), f"{branch}: no annotated boundary tie case"
    assert "STRICT" in statuses.values(), f"{branch}: no strict (tie-free) boundary case"


@pytest.mark.parametrize("branch", ["bigram", "jieba"])
def test_truncated_topk_is_a_prefix_of_the_full_ranking(indexes, branch):
    """top_k truncation must equal the first k entries of the full ranking."""
    index = _require_branch(indexes, branch)
    with S.pinned_env():
        for name, query in C.QUERIES.items():
            full = index.search(query, top_k=max(1, len(index)))
            k = C.BOUNDARY_TOP_K[name]
            cut = index.search(query, top_k=k)
            assert cut == full[:k], (
                f"{branch}/{name}: top_k={k} result is not a prefix of the full ranking: "
                f"cut={cut} full[:k]={full[:k]}"
            )


def test_coverage_contract(golden):
    for path, queries in C.COVERAGE.items():
        for branch in ("bigram", "jieba"):
            got = {q for b, q in golden["coverage"][path] if b == branch}
            missing = [q for q in queries if q not in got]
            assert not missing, f"golden coverage {path}/{branch} missing {missing}"


def test_boundary_layer_has_teeth(golden):
    """Positive controls: the comparator must FAIL on every mutation it guards."""
    case = golden["branches"]["bigram"]["queries"]["phrase_exact"]
    frozen = case["ranking"]
    live = S.ranking_floats(frozen)
    # baseline passes strictly
    assert (
        S.compare_rankings(
            live,
            frozen,
            boundary_top_k=case["boundary_top_k"],
            annotation=case["annotation"],
            label="control",
        )
        == "STRICT"
    )

    # 1) one ULP on a score must fail
    mutated = copy.deepcopy(frozen)
    doc_id, hexs = mutated[0]
    mutated[0] = [doc_id, (float.fromhex(hexs) + 1e-12).hex()]
    with pytest.raises(AssertionError):
        S.compare_rankings(
            live,
            mutated,
            boundary_top_k=case["boundary_top_k"],
            annotation=case["annotation"],
            label="control/ulp",
        )

    # 2) swapped ranks must fail
    swapped = copy.deepcopy(frozen)
    swapped[0], swapped[1] = swapped[1], swapped[0]
    with pytest.raises(AssertionError):
        S.compare_rankings(
            live,
            swapped,
            boundary_top_k=case["boundary_top_k"],
            annotation=case["annotation"],
            label="control/swap",
        )

    # 3) truncated ranking (missing hits) must fail
    with pytest.raises(AssertionError):
        S.compare_rankings(
            live[:-1],
            frozen,
            boundary_top_k=case["boundary_top_k"],
            annotation=case["annotation"],
            label="control/len",
        )

    # 4) empty expected without expect_empty must fail (no empty all())
    with pytest.raises(AssertionError):
        S.compare_rankings([], [], boundary_top_k=1, annotation=None, label="control/empty")

    # 5) empty live against non-empty expected must fail
    with pytest.raises(AssertionError):
        S.compare_rankings([], frozen, boundary_top_k=case["boundary_top_k"],
                           annotation=case["annotation"], label="control/empty-live")

    # 6) non-empty live against expect_empty must fail
    with pytest.raises(AssertionError):
        S.compare_rankings(live, [], boundary_top_k=1, annotation=None,
                           label="control/empty-live-2", expect_empty=True)


def test_boundary_tie_requires_explicit_annotation(golden):
    """A tie at the cut with no annotation must refuse to compare (claim 3)."""
    annotated_case = golden["branches"]["bigram"]["queries"]["tie_short"]
    assert annotated_case["annotation"], "fixture must carry an annotated tie case"
    tied = annotated_case["boundary"]["tied_outside"]
    assert tied == ["tie-a"], f"unexpected fixture tie group: {tied}"

    # truthful annotation -> ANNOTATED-TIE (not a silent STRICT pass)
    live = S.ranking_floats(annotated_case["ranking"])
    assert (
        S.compare_rankings(
            live,
            annotated_case["ranking"],
            boundary_top_k=annotated_case["boundary_top_k"],
            annotation=annotated_case["annotation"],
            label="annotated",
        )
        == "ANNOTATED-TIE"
    )

    # missing annotation -> hard failure
    with pytest.raises(S.TieBoundaryViolation):
        S.compare_rankings(
            live,
            annotated_case["ranking"],
            boundary_top_k=annotated_case["boundary_top_k"],
            annotation=None,
            label="annotated/no-annotation",
        )

    # an annotation that does not name the tied id is not truthful -> failure
    with pytest.raises(S.TieBoundaryViolation):
        S.compare_rankings(
            live,
            annotated_case["ranking"],
            boundary_top_k=annotated_case["boundary_top_k"],
            annotation="explicit: some other tie",
            label="annotated/bad-annotation",
        )


def test_annotated_tie_prefix_is_still_compared(golden):
    """In an annotated-tie case the positions strictly above the tie must match."""
    case = golden["branches"]["bigram"]["queries"]["prox_tie"]
    assert case["annotation"]
    frozen = case["ranking"]
    live = S.ranking_floats(frozen)
    assert S.compare_rankings(
        live, frozen, boundary_top_k=case["boundary_top_k"],
        annotation=case["annotation"], label="prefix-ok",
    ) == "ANNOTATED-TIE"
    # corrupt the score *before* the tie group (none here: tie is at rank 0) —
    # use tie_short's sibling fixture where a strictly better doc exists.
    other = golden["branches"]["bigram"]["queries"]["prox_five_control"]
    assert other["annotation"]
    live2 = S.ranking_floats(other["ranking"])
    bad = list(live2)
    bad[0] = (bad[0][0], bad[0][1] + 1e-9)
    with pytest.raises(AssertionError):
        S.compare_rankings(
            bad, other["ranking"], boundary_top_k=other["boundary_top_k"],
            annotation=other["annotation"], label="prefix-bad",
        )
