"""Issue #4 claim 2 — the seven BM25 semantic fine points, one UT group each.

Every assertion here is written against the vendored B4A scorer (the Python
reference) and encodes *behaviour*, not implementation shape, so it stays valid
after the Rust kernel lands: the Rust side must keep the same behaviour and the
golden suite (test_b7_golden.py + test_b7_cross_impl.py) holds it to it.

Mapping to the issue checklist (issue-4.md 主张二):

  item 1  tie-break ``(-score, insertion order)``, proximity included
  item 2  ``_phrasable`` ASCII-only (phrase + proximity never fire on CJK)
  item 3  proximity double gate: min_terms=5 AND doc length >= 3 windows
  item 4  fuzzy expand: after pair extraction, before proximity distinct
  item 5  ``_touch_stats`` lazy refresh (batch writes pay one stats pass)
  item 6  ``_expand``: six-letter floor, df-max wins, ``_within_one_edit``
  item 7  Latin fold table single source (no second hand-maintained copy)
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

import pytest

GOLDEN_DIR = Path(__file__).resolve().parent
ROOT = GOLDEN_DIR.parents[1]
for _p in (str(GOLDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import b7_support as S  # noqa: E402


def _b4a():
    from core import retrieval  # noqa: F401  (inserts vendor/ on sys.path)

    from brain4agent import tokenize as b4a_tok

    return b4a_tok


def _pad(tokens: list[str], total: int) -> list[str]:
    assert len(tokens) <= total
    return list(tokens) + ["filler"] * (total - len(tokens))


def _scores(index, query: str) -> dict[str, float]:
    return {doc_id: score for doc_id, score in index.search(query, top_k=max(1, len(index)))}


# --------------------------------------------------------------------------
# item 1 — tie-break (-score, insertion order), plain and after proximity
# --------------------------------------------------------------------------


def test_item1_tie_break_is_insertion_order_not_id():
    items = [
        ("z-doc", ["lorem", "ipsum", "dolor"]),
        ("a-doc", ["lorem", "ipsum", "dolor"]),
        ("m-doc", ["lorem", "ipsum", "dolor"]),
    ]
    with S.pinned_env():
        idx = S.make_index(items, "bigram")
        full = idx.search("lorem ipsum", top_k=10)
    ids = [d for d, _ in full]
    assert ids == ["z-doc", "a-doc", "m-doc"], f"tie order is not insertion order: {ids}"
    scores = {s for _, s in full}
    assert len(scores) == 1 and full[0][1] > 0.0, "fixture docs should tie at a positive score"
    assert [d for d, _ in idx.search("lorem ipsum", top_k=1)] == ["z-doc"]
    assert [d for d, _ in idx.search("lorem ipsum", top_k=2)] == ["z-doc", "a-doc"]


def test_item1_tie_break_after_proximity_boost_keeps_insertion_order():
    terms = ["ember", "frost", "glacier", "harbor", "ivory"]
    doc = _pad(terms, 120)
    items = [("z-prox", doc), ("a-prox", doc)]
    query = " ".join(terms)
    with S.pinned_env():
        on = S.make_index(items, "bigram")
        off = S.make_index(items, "bigram", proximity_bonus=0.0)
        full_on = on.search(query, top_k=10)
        full_off = off.search(query, top_k=10)
    assert [d for d, _ in full_on] == ["z-prox", "a-prox"], (
        f"proximity tie order is not insertion order: {full_on}"
    )
    assert full_on[0][1] == full_on[1][1]
    base = dict(full_off)["z-prox"]
    assert base > 0.0
    # proximity actually boosted: prox = 1.0 -> base * (1 + alpha * 1.0)
    alpha = 1.5
    expected = base * (1.0 + alpha * (1.0))
    assert full_on[0][1].hex() == expected.hex(), (
        f"proximity boost mismatch: got {full_on[0][1]!r}, expected {expected!r}"
    )


# --------------------------------------------------------------------------
# item 2 — _phrasable is ASCII-only; phrase/proximity never fire on CJK
# --------------------------------------------------------------------------


def test_item2_phrasable_ascii_only():
    b4a_tok = _b4a()
    p = b4a_tok._phrasable
    assert p("ab") is True
    assert p("pottery") is True
    assert p("a") is False, "single character must not be phrasable"
    assert p("服务") is False and p("超时") is False, "CJK bigrams are not phrasable"
    assert p("ab1") is False, "digits are not ASCII letters"
    assert p("café") is False, "accented latin is not ASCII"
    assert p("") is False


def test_item2_chinese_corpus_gets_no_phrase_or_proximity_bonus():
    # CJK bigram tokens; doc padded past the proximity length floor (120 tokens)
    # so only the ASCII-only rule can be the reason no bonus applies.
    terms = ["服务", "务超", "超时", "时报", "报警"]
    doc = (terms * 24)[:120]
    assert len(doc) == 120
    items = [("zh-doc", doc)]
    query = "服务超时报警"
    with S.pinned_env():
        on = S.make_index(items, "bigram")
        phrase_off = S.make_index(items, "bigram", phrase_bonus=0.0)
        prox_off = S.make_index(items, "bigram", proximity_bonus=0.0)
        s_on = _scores(on, query)
        s_ph = _scores(phrase_off, query)
        s_px = _scores(prox_off, query)
        assert "zh-doc" in s_on and s_on["zh-doc"] > 0.0
        assert s_on == s_ph, "phrase bonus fired on a non-ASCII query"
        assert s_on == s_px, "proximity bonus fired on a non-ASCII query"
        # and the pair index holds no CJK pairs at all
        assert not on._pair_postings, f"pair index must stay ASCII-only: {on._pair_postings}"


def test_item2_english_pair_is_indexed_and_boosted():
    items = [("en-doc", ["pottery", "class", "schedule"]), ("en-rev", ["class", "of", "pottery"])]
    with S.pinned_env():
        on = S.make_index(items, "bigram")
        off = S.make_index(items, "bigram", phrase_bonus=0.0)
        assert "pottery class" in on._pair_postings, on._pair_postings.keys()
        assert "class pottery" not in on._pair_postings, "pair index is ordered adjacency"
        s_on = _scores(on, "pottery class")
        s_off = _scores(off, "pottery class")
    assert s_on["en-doc"] > s_off["en-doc"], "phrase bonus did not apply to the adjacent doc"
    assert s_on["en-rev"] == s_off["en-rev"], "phrase bonus leaked onto the reversed doc"


# --------------------------------------------------------------------------
# item 3 — proximity double gate: min_terms=5 and doc length >= 3 windows
# --------------------------------------------------------------------------


def test_item3_proximity_min_terms_gate_is_five():
    from core import retrieval

    assert retrieval.PROXIMITY_MIN_TERMS == 5
    assert retrieval.PROXIMITY_WINDOW == 40
    four = ["alpha", "bravo", "charlie", "delta"]
    doc = _pad(four, 120)
    items = [("d", doc)]
    with S.pinned_env():
        on = S.make_index(items)
        off = S.make_index(items, proximity_bonus=0.0)
        q4 = " ".join(four)
        assert _scores(on, q4) == _scores(off, q4), "proximity fired with only 4 distinct terms"
        # control: same doc, a 5th term present -> boost applies
        doc5 = _pad(four + ["echo"], 120)
        on5 = S.make_index([("d", doc5)])
        off5 = S.make_index([("d", doc5)], proximity_bonus=0.0)
        q5 = " ".join(four + ["echo"])
        assert _scores(on5, q5)["d"] > _scores(off5, q5)["d"], "proximity did not fire at 5 terms"
        # the threshold is the knob value, not a hard-coded 5
        on3 = S.make_index(items, proximity_min_terms=3)
        off3 = S.make_index(items, proximity_bonus=0.0)
        assert _scores(on3, q4)["d"] > _scores(off3, q4)["d"], (
            "proximity_min_terms knob is not the gate"
        )


def test_item3_proximity_doc_length_floor_is_three_windows():
    from core import retrieval

    assert retrieval.PROXIMITY_MIN_DOC_TOKENS == 0, "0 means 'three windows'"
    terms = ["alpha", "bravo", "charlie", "delta", "echo"]
    query = " ".join(terms)
    with S.pinned_env():
        for length, expect_boost in ((119, False), (120, True)):
            doc = _pad(terms, length)
            items = [("d", doc)]
            on = S.make_index(items)
            off = S.make_index(items, proximity_bonus=0.0)
            assert on._lens[0] == length
            s_on, s_off = _scores(on, query)["d"], _scores(off, query)["d"]
            if expect_boost:
                expected = s_off * (1.0 + 1.5 * 1.0)
                assert s_on.hex() == expected.hex(), (
                    f"len={length}: expected proximity boost, got {s_on!r} vs base {s_off!r}"
                )
            else:
                assert s_on == s_off, (
                    f"len={length}: doc shorter than 3 windows must be skipped "
                    f"(got {s_on!r} vs {s_off!r})"
                )
        # knob override: proximity_min_doc_tokens bypasses the 3-window floor
        short = _pad(terms, 10)
        on_short = S.make_index([("d", short)], proximity_min_doc_tokens=10)
        off_short = S.make_index([("d", short)], proximity_bonus=0.0)
        assert _scores(on_short, query)["d"] > _scores(off_short, query)["d"]


# --------------------------------------------------------------------------
# item 4 — fuzzy expand: after pair extraction, before proximity distinct
# --------------------------------------------------------------------------


def test_item4_expansion_happens_after_pair_extraction():
    items = [("d1", ["gateway", "timeout", "control", "pipe"])]
    with S.pinned_env():
        on = S.make_index(items)
        off_phrase = S.make_index(items, phrase_bonus=0.0)
        on_scores = _scores(on, "gatewaz timeout")
        off_scores = _scores(off_phrase, "gatewaz timeout")
        # expansion happened: the doc is reached through the corrected term
        assert "d1" in on_scores, "fuzzy expansion did not match the doc at all"
        assert S.expanded_added(on, "gatewaz timeout") == ["gateway"]
        # ...but it earned no phrase bonus: pairs were taken before expansion
        assert on_scores == off_scores, (
            f"phrase bonus applied across a fuzzy correction: {on_scores} vs {off_scores}"
        )
        # control: the exact query does earn the phrase bonus
        exact_on = _scores(on, "gateway timeout")
        exact_off = _scores(off_phrase, "gateway timeout")
        assert exact_on["d1"] > exact_off["d1"]


def test_item4_expansion_happens_after_proximity_distinct():
    """Proximity's distinct set is taken from the query BEFORE expansion.

    Query: 4 exact ASCII terms + 1 typo that expands to a 5th corpus word.
    Pre-expansion distinct = 5 (the typo counts as an ASCII word); the doc holds
    4 of them -> prox = 4/5 = 0.8.  If distinct were computed after expansion it
    would be 6 and prox would be 5/6, which is a different multiply factor.
    """
    terms = ["alpha", "bravo", "charlie", "delta", "gateway"]
    doc = _pad(terms, 120)
    items = [("d-long", doc)]
    query = "alpha bravo charlie delta gatewaz"
    with S.pinned_env():
        on = S.make_index(items)
        off = S.make_index(items, proximity_bonus=0.0)
        base = _scores(off, query)["d-long"]
        boosted = _scores(on, query)["d-long"]
        assert boosted > base, "proximity did not fire for the 4-exact + 1-typo query"
        expected_pre = base * (1.0 + 1.5 * (4 / 5))
        wrong_post = base * (1.0 + 1.5 * (5 / 6))
        assert expected_pre.hex() != wrong_post.hex(), "test cannot discriminate the two orders"
        assert boosted.hex() == expected_pre.hex(), (
            "proximity distinct was computed after expansion: "
            f"got {boosted!r} (= {boosted / base:.6f}x), expected {expected_pre!r}"
        )
        # control: 5 exact terms -> prox = 1.0
        exact_query = "alpha bravo charlie delta gateway"
        base_exact = _scores(off, exact_query)["d-long"]
        boosted_exact = _scores(on, exact_query)["d-long"]
        assert boosted_exact.hex() == (base_exact * (1.0 + 1.5 * 1.0)).hex()


# --------------------------------------------------------------------------
# item 5 — _touch_stats lazy refresh
# --------------------------------------------------------------------------


def test_item5_touch_stats_refreshes_once_after_a_batch_of_writes():
    base_items = [("d0", ["alpha", "bravo"])]
    with S.pinned_env():
        idx = S.make_index(base_items)
        calls: list[int] = []
        refreshes: list[int] = []
        orig = idx._touch_stats

        def spy():
            calls.append(1)
            if idx._stats_stale:
                refreshes.append(1)
            return orig()

        idx._touch_stats = spy
        stale_avgdl = idx._avgdl
        added = [
            ("d1", ["alpha", "charlie"]),
            ("d2", ["bravo", "delta"]),
            ("d3", ["echo", "foxtrot"]),
        ]
        for doc_id, toks in added:
            assert idx.add_document(doc_id, toks) is True
        assert calls == [], "_touch_stats ran during writes (must be lazy)"
        assert idx._stats_stale is True
        assert idx._idf == {}, "_idf must be dropped while stats are stale"
        assert idx._avgdl == stale_avgdl, "_avgdl must stay stale until _touch_stats"
        assert idx.add_document("d1", ["alpha"]) is False, "duplicate add must be rejected"
        assert idx._n == len(base_items) + len(added)

        result = idx.search("alpha bravo")
        assert refreshes == [1], (
            f"expected exactly one real stats refresh on first search, got {refreshes} "
            f"(entry calls: {calls})"
        )
        assert idx._stats_stale is False
        assert result, "search returned nothing after incremental adds"
        # avgdl must be bit-identical to a fresh full build over the same rows
        fresh = S.make_index(base_items + added)
        assert idx._avgdl.hex() == fresh._avgdl.hex(), (
            f"lazy avgdl drifted: {idx._avgdl!r} vs fresh {fresh._avgdl!r}"
        )
        # idf is filled only for the terms the query named
        assert len(idx._idf) <= 2, f"_idf rebuilt wholesale: {len(idx._idf)} entries"
        assert len(idx._df) > len(idx._idf), "fixture too small to prove lazy idf"
        idx.search("charlie delta")
        assert refreshes == [1], "second search must not re-run the stats pass"
        # a new write re-arms the lazy refresh, and _idf_of flushes it too
        idx.add_document("d4", ["golf", "hotel"])
        assert idx._stats_stale is True
        idx._idf_of("alpha")
        assert refreshes == [1, 1] and idx._stats_stale is False


# --------------------------------------------------------------------------
# item 6 — _expand: six-letter floor, df-max wins, _within_one_edit
# --------------------------------------------------------------------------


def test_item6_within_one_edit_table():
    b4a_tok = _b4a()
    w = b4a_tok._within_one_edit
    assert w("abcdef", "abcdef") is True
    assert w("abcdef", "abcdeg") is True, "one substitution"
    assert w("abcdef", "abcde") is True, "one deletion"
    assert w("abcdef", "abcdefg") is True, "one insertion"
    assert w("typescript", "typsecript") is True, "adjacent transposition"
    assert w("abcdef", "abcedf") is True, "adjacent transposition (abcedf)"
    assert w("abcdef", "abcfde") is False, "non-adjacent permutation is 2+ edits"
    assert w("abcdef", "abcxyz") is False, "three substitutions"
    assert w("abcdef", "abcd") is False, "length differs by 2"
    assert w("ab", "cd") is False


def test_item6_six_letter_floor():
    b4a_tok = _b4a()
    assert b4a_tok._within_one_edit("route", "router") is True  # 5 vs 6, one deletion
    with S.pinned_env():
        idx = S.make_index([("d1", ["router", "config"])])
        assert idx._expand(["route"]) == ["route"], "5-letter unknown word must not expand"
        assert idx._expand(["router"]) == ["router"], "known terms are untouched"
        assert idx._expand(["routre"]) == ["routre", "router"], (
            "6-letter transposition must expand"
        )
        assert idx._expand(["量子纠缠"]) == ["量子纠缠"], "non-ASCII terms are never expanded"
        # fuzzy off -> identity
        off = S.make_index([("d1", ["router"])], fuzzy=False)
        assert off._expand(["routre"]) == ["routre"]


def test_item6_df_max_wins_and_equal_df_tie_is_corpus_order():
    with S.pinned_env():
        # gateway df=2 (d1,d2) vs gatewar df=1 (d3) -> gateway wins
        a = S.make_index(
            [("d1", ["gateway"]), ("d2", ["gateway"]), ("d3", ["gatewar"])]
        )
        assert a._expand(["gatewaz"]) == ["gatewaz", "gateway"]
        # flip df -> gatewar wins, even though gateway was seen first
        b = S.make_index(
            [("d1", ["gateway"]), ("d2", ["gateway"]), ("d3", ["gatewar"]), ("d4", ["gatewar"]), ("d5", ["gatewar"])]
        )
        assert b._expand(["gatewaz"]) == ["gatewaz", "gatewar"]
        # equal df: first seen in corpus insertion order wins (not alphabetical)
        c = S.make_index([("d1", ["gatewar"]), ("d2", ["gateway"])])
        assert c._expand(["gatewaz"]) == ["gatewaz", "gatewar"]
        d = S.make_index([("d1", ["gateway"]), ("d2", ["gatewar"])])
        assert d._expand(["gatewaz"]) == ["gatewaz", "gateway"]
        # the scoring path uses the same winner: gatewar-only doc not reachable
        # when gateway wins
        e = S.make_index(
            [("d1", ["gateway", "timeout"]), ("d2", ["gateway"]), ("d3", ["gatewar"])]
        )
        hits = {doc_id for doc_id, _ in e.search("gatewaz", top_k=10)}
        assert hits == {"d1", "d2"}, f"wrong expansion winner leaked into results: {hits}"
        # appending only: order of existing terms preserved, no duplicate append
        assert e._expand(["alpha", "gatewaz"]) == ["alpha", "gatewaz", "gateway"]
        assert e._expand(["gateway", "gatewaz"]) == ["gateway", "gatewaz"]


# --------------------------------------------------------------------------
# item 7 — Latin fold table: one source, generated from Python, never two
# --------------------------------------------------------------------------


def _expected_latin_table() -> dict[int, str]:
    """Independent recomputation from unicodedata (does not read B4A's table)."""
    table: dict[int, str] = {}
    for lo, hi in ((0x00C0, 0x0250), (0x1E00, 0x1F00)):
        for cp in range(lo, hi):
            base = unicodedata.normalize("NFD", chr(cp))
            if len(base) > 1 and all(unicodedata.combining(c) for c in base[1:]):
                table[cp] = base[0]
    return table


def test_item7_latin_fold_table_matches_unicodedata_recomputation():
    b4a_tok = _b4a()
    expected = _expected_latin_table()
    assert len(expected) > 400, f"unexpectedly small fold table: {len(expected)}"
    assert b4a_tok._LATIN_FOLD == expected, (
        "vendor _LATIN_FOLD differs from an independent unicodedata recomputation"
    )
    assert b4a_tok._LATIN_RANGES == ((0x00C0, 0x0250), (0x1E00, 0x1F00))
    # folding is wired into the tokenizer.  Note the documented boundary:
    # U+0111 'đ' has no NFD decomposition, so only the combining-marked vowels
    # fold ('vấn đề' -> 'van đe'; 'ơ'/'đ' are not in the table).
    assert b4a_tok._fold("vấn đề") == "van đe"
    assert b4a_tok._fold("Tôi cần hệ thống") == "Toi can he thong"  # _fold keeps case; tokenize lowercases
    assert b4a_tok.tokenize("Café naïve vấn đề") == ["cafe", "naive", "van", "e"]
    assert b4a_tok.tokenize("Tôi cần hệ thống") == ["toi", "can", "he", "thong"]


def test_item7_latin_fold_table_is_not_duplicated_in_another_implementation():
    """The table may be hardcoded elsewhere only if generated from Python and
    identical; a hand-maintained second copy (or any copy in the Rust kernel,
    which does not tokenize) fails."""
    b4a_tok = _b4a()
    expected = _expected_latin_table()
    skip_dirs = {".git", "__pycache__", ".pytest_cache"}
    duplicates: list[str] = []
    checked_artifacts: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file() or any(part in skip_dirs for part in path.parts):
            continue
        rel_parts = path.relative_to(ROOT).parts
        if rel_parts[0] in {"tests", "docs", "reports", "issues"}:
            continue  # the test suite / documentation may name the symbol
        if path.suffix not in {".py", ".rs", ".json", ".txt", ".rs.in"}:
            continue
        if path == Path(b4a_tok.__file__):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = path.relative_to(ROOT).as_posix()
        if path.suffix == ".py":
            if "_latin_fold_table" in text or "_LATIN_FOLD" in text:
                duplicates.append(rel)
        elif path.suffix == ".rs":
            if re.search(r"latin[_-]?fold|LATIN_FOLD|0x00C0|0x1E00", text, re.IGNORECASE):
                duplicates.append(rel)
        elif path.suffix in {".json", ".txt"} and "fold" in path.name.lower():
            # generated artifact: must be byte-for-byte the Python table
            payload = json.loads(text)
            got = {int(k, 0) if isinstance(k, str) else int(k): str(v) for k, v in payload.items()}
            assert got == expected, f"{rel}: generated fold table drifted from Python's"
            checked_artifacts.append(rel)
    assert not duplicates, (
        "second Latin fold table found in "
        f"{duplicates}; issue #4 item 7 requires one generated source (fold lives in the "
        "Python tokenizer, the Rust kernel gets tokens, not text)"
    )
    assert all(p.startswith(("native/", "vendor/")) for p in checked_artifacts) or not checked_artifacts
