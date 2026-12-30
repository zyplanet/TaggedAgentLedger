"""Cross-implementation golden (issue #4 claim 1 + issue #3): Python vs Rust.

RED until ``feat/b7-rust-kernel`` lands the crate artifact
(``vendor/ledger_core_rs/ledger_core_rs.abi3.pyd``), ``core/_backend.py`` and
the ``impl`` plumbing.  The tests fail loudly (never skip): a missing kernel
must not look like a pass.

Interface points used here (to be pinned by the batch7 contract addendum):

* ``core._backend`` module: process-wide probe with ``reset_backend()`` and an
  ``artifact_candidates()`` seam so one process can build the Python arm and
  the Rust arm over the same corpus;
* ``core.retrieval.build_index(items, force_branch=...)`` keeps its signature
  and returns an index whose ``search(query, top_k)`` matches the vendor BM25
  surface (frozen §7.2);
* ``retrieval.search_traced(index, query, top_k=...) -> (hits, impl)`` (or an
  equivalent probe) names the implementation that scored;
* ``SearchResult.impl`` / ``TieredResult.impl`` carry the frozen value domain.
"""

from __future__ import annotations

import importlib
import json
import math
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
from gen_golden import GOLDEN_PATH  # noqa: E402


def _backend_mod():
    try:
        return importlib.import_module("core._backend")
    except ModuleNotFoundError:
        return None


def _require_backend():
    bm = _backend_mod()
    if bm is None:
        pytest.fail(
            "RUST BACKEND NOT DELIVERED (RED): core/_backend.py is missing; "
            "cross-impl golden cannot run until feat/b7-rust-kernel lands"
        )
    return bm


def _artifact_present() -> bool:
    vend = ROOT / "vendor" / "ledger_core_rs"
    if not vend.is_dir():
        return False
    return bool(list(vend.glob("ledger_core_rs*.pyd")) or list(vend.glob("ledger_core_rs*.so")))


def _require_rust_artifact():
    if not _artifact_present():
        pytest.fail(
            "RUST KERNEL NOT DELIVERED (RED): vendor/ledger_core_rs/ledger_core_rs*.pyd "
            "missing; build with tools/build_rust.py (feat/b7-rust-kernel)"
        )


def _reset_backend(bm):
    fn = getattr(bm, "reset_backend", None)
    if fn is not None:
        return fn()
    return None


def _probe_impl(index) -> str:
    from core import retrieval

    fn = getattr(retrieval, "search_traced", None)
    if fn is None:
        return ""
    _hits, impl = fn(index, "alpha", top_k=1)
    return str(impl)


def _pairwise_equal(a, b) -> tuple[bool, str]:
    if len(a) != len(b):
        return False, f"len {len(a)} != {len(b)}"
    for i, ((ida, sa), (idb, sb)) in enumerate(zip(a, b, strict=True)):
        if ida != idb or float(sa).hex() != float(sb).hex():
            return False, f"rank {i}: ({ida},{float(sa).hex()}) != ({idb},{float(sb).hex()})"
    return True, ""


def _require_branch(branch: str):
    if branch == "jieba":
        from core import retrieval  # noqa: F401

        from brain4agent import tokenize as b4a_tok

        if b4a_tok.load_jieba() is None:
            pytest.fail(
                f"jieba branch requires an interpreter with jieba (system python3); "
                f"current: {sys.executable}"
            )


def test_rust_kernel_artifact_and_probe_ready():
    bm = _require_backend()
    _require_rust_artifact()
    backend = _reset_backend(bm)
    if backend is None:
        backend = bm.backend()
    assert backend.probe() is True, (
        f"probe failed: reason={getattr(backend, 'reason', '?')!r} "
        f"last_error={getattr(backend, 'last_error', '?')!r}"
    )
    assert getattr(backend, "reason", "") == ""


@pytest.mark.parametrize("branch", ["bigram", "jieba"])
def test_python_and_rust_golden_bit_exact(branch, golden):
    bm = _require_backend()
    _require_rust_artifact()
    _require_branch(branch)

    with S.pinned_env():
        # ---- Python arm: artifact probe disabled for this block ------------
        with pytest.MonkeyPatch.context() as mp:
            assert hasattr(bm, "artifact_candidates"), (
                "core._backend has no artifact_candidates() seam; the cross-impl "
                "test needs a deterministic way to force the Python arm"
            )
            mp.setattr(bm, "artifact_candidates", lambda: [])
            _reset_backend(bm)
            idx_py = S.build_shipped_index(branch)
            assert _probe_impl(idx_py) != "rust", "Python arm unexpectedly used Rust"
            py_hits = {
                name: idx_py.search(query, top_k=max(1, len(idx_py)))
                for name, query in C.QUERIES.items()
            }

        # ---- Rust arm: fresh probe sees the artifact ------------------------
        _reset_backend(bm)
        idx_rs = S.build_shipped_index(branch)
        assert _probe_impl(idx_rs) == "rust", (
            "core.retrieval.build_index did not select the Rust kernel after a "
            "successful probe"
        )

        case_map = golden["branches"][branch]["queries"]
        checked = 0
        for name, query in C.QUERIES.items():
            rs = idx_rs.search(query, top_k=max(1, len(idx_rs)))
            ok, why = _pairwise_equal(rs, py_hits[name])
            assert ok, f"{branch}/{name}: python vs rust diverge: {why}"
            # Rust must also match the frozen golden (same process, same data)
            case = case_map[name]
            S.compare_rankings(
                rs,
                case["ranking"],
                boundary_top_k=case["boundary_top_k"],
                annotation=case["annotation"],
                label=f"rust/{branch}/{name}",
                expect_empty=case["expect_empty"],
            )
            # top_k truncation is a prefix of the Rust full ranking
            k = C.BOUNDARY_TOP_K[name]
            cut = idx_rs.search(query, top_k=k)
            assert cut == rs[:k], f"rust/{branch}/{name}: top_k={k} is not a ranking prefix"
            checked += 1
        assert checked == len(C.QUERIES)


def test_store_search_and_tiered_impl_reports_rust(tmp_path):
    bm = _require_backend()
    _require_rust_artifact()
    _reset_backend(bm)
    from core.store import LedgerStore

    db = tmp_path / "cross_impl.db"
    store = LedgerStore(db, force_branch="bigram")
    try:
        for doc_id_text in (
            "gateway timeout in the control pipe",
            "pottery class schedule for beginners",
            "ledger prefetch 超时 掉线",
        ):
            store.add(kind="fact", tags=["project:b7x"], text=doc_id_text)
        res = store.search("gateway timeout", limit=5)
        assert res.evidence, "store.search returned nothing"
        assert res.impl == "rust", f"SearchResult.impl={res.impl!r}, expected 'rust'"
        tiered = store.tiered_search(
            "gateway timeout", session_id="b7x", project="b7x", profile="b7x"
        )
        assert tiered.impl == "rust", f"TieredResult.impl={tiered.impl!r}, expected 'rust'"
    finally:
        store.close()


MULTI_DOCS = [
    ("m1", ["gateway", "timeout", "alpha"]),
    ("m2", ["gateway", "beta"]),
    ("m3", ["gatewar", "gamma"]),
    ("m4", ["router", "alpha"]),
    ("m5", ["router", "delta"]),
    ("m6", ["routem", "epsilon"]),
]


def test_multi_unknown_expand_first_appearance_order_and_parity():
    """Contract §A2: two implementations both expand in first-appearance order.

    The golden corpus keeps <=1 unknown word per query (bit-exact); this is the
    separate multi-unknown case: per-unknown winner identical, expansion set
    identical, ranking id order identical, scores equal within rtol 1e-12
    (never bit-exact: the appended order / summation order is a float detail).
    """
    bm = _require_backend()
    _require_rust_artifact()
    from core import retrieval

    with S.pinned_env():
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(bm, "artifact_candidates", lambda: [])
            _reset_backend(bm)
            idx_py = retrieval.build_index(MULTI_DOCS, force_branch="bigram")
            assert _probe_impl(idx_py) != "rust"
        _reset_backend(bm)
        idx_rs = retrieval.build_index(MULTI_DOCS, force_branch="bigram")
        assert _probe_impl(idx_rs) == "rust"

        # two unknown 6+ letter ASCII words: gatewaz -> gateway (df 2 > gatewar 1),
        # routex -> router (df 2 > routem 1)
        terms = ["alpha", "gatewaz", "routex"]
        expected = ["alpha", "gatewaz", "routex", "gateway", "router"]
        py_exp = idx_py._expand(list(terms))
        rs_exp = idx_rs._expand(list(terms))
        assert py_exp == expected, f"python arm expansion not first-appearance order: {py_exp}"
        assert rs_exp == expected, f"rust arm expansion not first-appearance order: {rs_exp}"

        # per-unknown selected word identical on both arms and equal to the
        # single-unknown expansion (reference = _LedgerBM25._expand)
        for unknown, winner in (("gatewaz", "gateway"), ("routex", "router")):
            py_one = idx_py._expand([unknown])
            rs_one = idx_rs._expand([unknown])
            assert py_one == rs_one == [unknown, winner], (unknown, py_one, rs_one)

        # reversed query order -> reversed expansion append order (both arms)
        rev = ["routex", "gatewaz"]
        assert idx_py._expand(list(rev)) == ["routex", "gatewaz", "router", "gateway"]
        assert idx_rs._expand(list(rev)) == ["routex", "gatewaz", "router", "gateway"]

        # expansion set identical
        assert set(py_exp) == set(rs_exp)

        # ranking parity: id order identical, scores within rtol 1e-12 (not bit-exact)
        query = "alpha gatewaz routex"
        py_hits = idx_py.search(query, top_k=len(MULTI_DOCS))
        rs_hits = idx_rs.search(query, top_k=len(MULTI_DOCS))
        assert [d for d, _ in py_hits] == [d for d, _ in rs_hits], (
            f"multi-unknown ranking id order differs: py={py_hits} rs={rs_hits}"
        )
        assert py_hits, "multi-unknown query returned nothing"
        for (d_py, s_py), (d_rs, s_rs) in zip(py_hits, rs_hits, strict=True):
            assert math.isclose(s_py, s_rs, rel_tol=1e-12, abs_tol=1e-15), (
                f"{d_py}: scores differ beyond rtol 1e-12: py={s_py!r} rs={s_rs!r}"
            )


@pytest.mark.parametrize("branch", ["bigram", "jieba"])
def test_list_and_str_token_entries_are_equivalent(branch, tmp_path):
    """Contract §A7 addendum: build_index accepts (doc_id, tokens: str|Sequence).

    ``str`` = the persisted ``memories.tokens`` string (split on ASCII
    whitespace); ``list`` = already-split tokens (with A1 whitespace rejection).
    Both entries must build the same df and the same ranking on both backends.
    """
    bm = _require_backend()
    _require_rust_artifact()
    _require_branch(branch)
    from core import retrieval

    items_list = S.corpus_items(branch)
    items_str = [(doc_id, " ".join(toks)) for doc_id, toks in items_list]
    # A7 addendum: the str entry splits on the full ASCII whitespace set
    # (space, \t, \n, \r, \v, \f) == str.split(); DB is an externally
    # writable surface, so mixed separators must not fork the two entries.
    seps = [" ", "\t", "\n", "\r", "\v", "\f"]
    items_ws = []
    for idx, (doc_id, toks) in enumerate(items_list):
        text = ""
        for j, tok in enumerate(toks):
            text += (seps[(idx + j) % len(seps)] if j else "") + tok
        items_ws.append((doc_id, text))

    with S.pinned_env():
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(bm, "artifact_candidates", lambda: [])
            _reset_backend(bm)
            py_list = retrieval.build_index(items_list, force_branch=branch)
            py_str = retrieval.build_index(items_str, force_branch=branch)
            py_ws = retrieval.build_index(items_ws, force_branch=branch)
            assert _probe_impl(py_list) != "rust"
            df_py_list = dict(py_list._df)
            df_py_str = dict(py_str._df)
            assert df_py_str == df_py_list, (
                "python arm: str entry built a different df than list entry "
                f"({len(df_py_str)} vs {len(df_py_list)} terms)"
            )
            assert dict(py_ws._df) == df_py_list, (
                "python arm: mixed-whitespace str entry differs from list entry"
            )
            for name, query in C.QUERIES.items():
                a = py_list.search(query, top_k=max(1, len(py_list)))
                b = py_str.search(query, top_k=max(1, len(py_str)))
                ok, why = _pairwise_equal(a, b)
                assert ok, f"python arm str vs list mismatch on {name}: {why}"
                c = py_ws.search(query, top_k=max(1, len(py_ws)))
                ok2, why2 = _pairwise_equal(a, c)
                assert ok2, f"python arm mixed-ws str vs list mismatch on {name}: {why2}"

        _reset_backend(bm)
        rs_list = retrieval.build_index(items_list, force_branch=branch)
        rs_str = retrieval.build_index(items_str, force_branch=branch)
        rs_ws = retrieval.build_index(items_ws, force_branch=branch)
        assert _probe_impl(rs_list) == "rust" and _probe_impl(rs_str) == "rust"
        assert _probe_impl(rs_ws) == "rust"
        assert dict(rs_str._df) == dict(rs_list._df), (
            "rust arm: str entry df differs from list entry "
            f"({len(dict(rs_str._df))} vs {len(dict(rs_list._df))} terms)"
        )
        assert dict(rs_ws._df) == dict(rs_list._df), (
            "rust arm: mixed-whitespace str entry differs from list entry"
        )
        for name, query in C.QUERIES.items():
            a = rs_list.search(query, top_k=max(1, len(rs_list)))
            b = rs_str.search(query, top_k=max(1, len(rs_str)))
            ok, why = _pairwise_equal(a, b)
            assert ok, f"rust arm str vs list mismatch on {name}: {why}"
            c = rs_ws.search(query, top_k=max(1, len(rs_ws)))
            ok2, why2 = _pairwise_equal(a, c)
            assert ok2, f"rust arm mixed-ws str vs list mismatch on {name}: {why2}"
        # Whitespace token contract (designer ruling dev@29f7992, A1/A4 split):
        #   (1) _backend.token_blob itself raises ValueError for a whitespace token;
        #   (2) build_index never raises to callers: build_kernel catches it inside
        #       the single core/_backend.py boundary -> consecutive_errors +1,
        #       fallback-error latch, Python index returned (df/ranking equal to
        #       the pure Python reference), and events record fallback-error.
        _reset_backend(bm)
        for bad_tok in ("a b", "a\tb", "a\nb"):
            with pytest.raises(ValueError):
                bm.token_blob(["ok", bad_tok])
        backend = bm.backend()
        assert backend.probe() is True, "probe failed before the whitespace-token build check"
        bad_items = [("ok1", ["alpha", "bravo"]), ("bad", ["a b"])]
        idx_bad = retrieval.build_index(bad_items, force_branch=branch)  # must NOT raise
        hits_bad, impl_bad = retrieval.search_traced(idx_bad, "alpha bravo", top_k=5)
        assert impl_bad == "fallback-error", (
            f"build fallback impl={impl_bad!r}, expected 'fallback-error'"
        )
        assert int(getattr(backend, "consecutive_errors", 0)) == 1, (
            f"consecutive_errors={getattr(backend, 'consecutive_errors', None)} (expected 1)"
        )
        assert backend.impl_value() == "fallback-error", (
            f"impl_value()={backend.impl_value()!r} after the build failure (latch must be set)"
        )
        # df / ranking parity with a pure vendored-BM25 reference
        from brain4agent import tokenize as b4a_tok

        index_fn, query_fn = retrieval.tokenizers(branch)
        ref = b4a_tok.BM25(
            k1=retrieval.BM25_K1, b=retrieval.BM25_B, index_fn=index_fn, query_fn=query_fn,
            fuzzy=True, normalize=b4a_tok.stem_term,
            phrase_bonus=retrieval.PHRASE_BONUS, proximity_bonus=retrieval.PROXIMITY_BONUS,
            proximity_window=retrieval.PROXIMITY_WINDOW,
            proximity_min_terms=retrieval.PROXIMITY_MIN_TERMS,
            proximity_min_doc_tokens=retrieval.PROXIMITY_MIN_DOC_TOKENS,
        )
        ref.index_tokens([(d, list(t)) for d, t in bad_items])
        assert dict(idx_bad._df) == dict(ref._df), "fallback index df differs from reference"
        ref_hits = ref.search("alpha bravo", top_k=5)
        ok_bad, why_bad = _pairwise_equal(hits_bad, ref_hits)
        assert ok_bad, f"fallback ranking differs from reference: {why_bad}"
        # event column carries the fallback reason
        from datetime import datetime, timezone

        from core.models import TieredResult
        from core.obs import model as obs_model
        from core.obs.store import ObsStore

        ev = obs_model.build_event(
            datetime.now(timezone.utc), "b7s", "alpha bravo", [], TieredResult(query="alpha bravo", impl=impl_bad),
            {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "",
        )
        ost = ObsStore(tmp_path / "bad_tok_obs.db")
        assert ost.check() == ""
        ost.insert_event(ev)
        rows = ost.all_events()
        ost.close()
        assert rows and rows[0].impl == "fallback-error", (
            f"obs event impl={rows[0].impl if rows else None!r}, expected 'fallback-error'"
        )
        _reset_backend(bm)


@pytest.fixture(scope="module")
def golden() -> dict:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
