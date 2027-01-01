"""batch7 / issue #3: Rust scoring kernel — parity, backend selection, breaker, impl column.

Covers the frozen contract points of `issues/batch6_t6_issue1.md` §7 that are
testable in-process:

* tokenisation stays in Python and the vendor surface is unchanged
  (`retrieval.build_index` / `store.search` signatures);
* Rust scores bit-for-bit like the vendored Python BM25 (ids + repr(score),
  tie order included) for both the base index and the overlay-layer views;
* `_expand` keeps the reference selection (six-letter threshold, best-by-df,
  first in `_df` order wins a tie, `_within_one_edit`) while walking the
  deletion-signature candidate index instead of the whole vocabulary;
* fallback reasons are recorded, a single Rust error falls back to Python for
  the same request, three consecutive errors trip the breaker;
* `recall_event.impl` is an additive column with the frozen value domain and
  old rows read ''.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from core import _backend, retrieval
from core.models import Evidence, TieredResult, TierTrace
from core.obs import model as obs_model
from core.obs import report as obs_report
from core.obs.model import build_event, row_to_event
from core.obs.store import ADDITIVE_COLUMNS, ObsStore
from core.store import LedgerStore

NOW = datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC)

# Tokenised fixture docs (index side tokens, as the store persists them).
DOCS = [
    ("d1", ["gateway", "process", "event", "loop", "starvation", "ledger", "prefetch"]),
    ("d2", ["timeout", "gateway", "ledger", "websocket", "disconnect", "tiered", "search"]),
    ("d3", ["部署", "脚本", "日志", "超时", "报警", "排查", "步骤"]),
    ("d4", ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"]),
    ("d5", ["ledger", "gateway", "timeout"]),
]
QUERIES = [
    "gateway ledger",
    "timeout prefetch",
    "部署 日志 超时",
    "alpha beta gamma delta epsilon zeta",
    "timout",
    "gatway ledger",
    "gateway prefetch timout websocket disconnect ledger",
    "zzqqxx 不存在词条",
    "",
]
LONG_QUERY = " ".join(["gateway", "process", "event", "loop", "prefetch", "timeout"] * 22)


@pytest.fixture(autouse=True)
def _fresh_backend():
    """Each test starts and ends with an unprobed backend (probe once per process)."""
    _backend.reset_backend()
    yield
    _backend.reset_backend()


def _require_rust() -> None:
    if not _backend.backend().probe():
        pytest.skip(f"ledger_core_rs artifact not usable: {_backend.backend().last_error}")


def _python_reference(docs=DOCS):
    index_fn, query_fn = retrieval.tokenizers("bigram")
    return retrieval._build_python_index(docs, index_fn, query_fn)


def _hits_sig(hits):
    return [(mid, repr(score)) for mid, score in hits]


# -- parity -----------------------------------------------------------------


def test_rust_scores_bit_exact_with_python():
    _require_rust()
    index = retrieval.build_index(DOCS, force_branch="bigram")
    assert isinstance(index, retrieval.RustIndex)
    ref = _python_reference()
    for query in (*QUERIES, LONG_QUERY):
        hits, impl = retrieval.search_traced(index, query, top_k=25)
        assert impl == "rust", query
        assert _hits_sig(hits) == _hits_sig(ref._python_search(query, 25)), query


def test_store_results_carry_impl_through_tiered_search(tmp_path):
    _require_rust()
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        with store.batch():
            for i in range(8):
                store.add(kind="fact", tags=["project:p"], text=f"部署 脚本 日志 超时 报警 行 {i}")
        single = store.search("部署 日志", limit=5)
        assert single.impl == "rust"
        result = store.tiered_search("部署 日志", project="p", profile="default")
        assert result.impl == "rust"
        # a write creates overlay layers (CombinedIndex + scored views): the
        # layers must still score in Rust, and identically to forced Python.
        store.add(kind="fact", tags=["project:p"], text="新增 部署 脚本 超时")
        warm = store.tiered_search("部署 日志 超时", project="p", profile="default")
        assert warm.impl == "rust"
        backend = _backend.backend()
        backend._tripped = True  # force the Python path for the same query
        try:
            forced = store.tiered_search("部署 日志 超时", project="p", profile="default")
        finally:
            backend._tripped = False
        # the breaker is a fallback state: the event carries fallback-error (A4)
        assert forced.impl == "fallback-error"
        assert [(e.memory_id, repr(e.score)) for e in warm.evidence] == [
            (e.memory_id, repr(e.score)) for e in forced.evidence
        ]
    finally:
        store.close()


def test_add_and_set_document_keep_kernel_in_sync():
    _require_rust()
    index = retrieval.build_index(DOCS, force_branch="bigram")
    assert index.add_document("d6", ["prefetch", "ledger", "新词"])
    assert not index.add_document("d6", ["prefetch"])  # duplicate id refused
    assert index.set_document("d1", ["gateway", "quark", "quark"])
    assert not index.set_document("nope", ["gateway"])
    expected = list(DOCS) + [("d6", ["prefetch", "ledger", "新词"])]
    expected[0] = ("d1", ["gateway", "quark", "quark"])
    ref = _python_reference(expected)
    for query in (*QUERIES, "quark", "新词 ledger"):
        hits, impl = retrieval.search_traced(index, query, top_k=25)
        assert impl == "rust"
        assert _hits_sig(hits) == _hits_sig(ref._python_search(query, 25)), query


# -- _expand: reference selection, indexed lookup ---------------------------


def test_expand_selection_matches_vendored_scan():
    _require_rust()
    # `timeoux` and `timeout` are both one substitution away from `timeouy`;
    # equal df, so the word earlier in `_df` insertion order wins.
    docs = [
        ("a", ["timeoux", "otherword"]),
        ("b", ["timeout", "otherword"]),
        ("c", ["gateway", "ledger"]),
    ]
    index = retrieval.build_index(docs, force_branch="bigram")
    ref = _python_reference(docs)
    vendored = retrieval.b4a_tok.BM25._expand
    # Contract A2: queries with at most one unknown word are bit-exact against
    # the vendored implementation (its `set(terms)` visit order cannot be
    # observed with a single unknown).
    for terms in (
        ["timeouy"],
        ["timeout"],  # known word: never expanded
        ["timeou"],  # six letters, one edit from `timeout`: expands
        ["gatwa"],  # five letters: under the six-letter threshold
        ["中文123"],  # non-ASCII: never expanded
        ["timeout", "timeout", "timeouy"],  # duplicates keep first-appearance order
    ):
        expected = vendored(ref, terms)
        assert ref._expand(terms) == expected, terms
        assert index._expand(terms) == expected, terms
    assert index._expand(["timeouy"]) == ["timeouy", "timeoux"]
    # reversed corpus order flips the tie winner, in both implementations
    flipped = [(a, b) for a, b in reversed(docs)]
    index2 = retrieval.build_index(flipped, force_branch="bigram")
    ref2 = _python_reference(flipped)
    assert index2._expand(["timeouy"]) == vendored(ref2, ["timeouy"])
    assert index2._expand(["timeouy"]) == ["timeouy", "timeout"]
    assert index._expand(["timeouy"]) != index2._expand(["timeouy"])


def test_multi_unknown_expand_first_appearance_order():
    """Contract A2: two unknown words -> first-appearance order in both backends.

    The vendored implementation iterates a `set(terms)` (hash order, not
    reproducible); Python and Rust both use first-appearance order, which
    selects the same word per unknown and yields the same expansion set.
    """
    _require_rust()
    docs = [("a", ["timeout", "gateway"]), ("b", ["timeout"]), ("c", ["gateway", "ledger"])]
    index = retrieval.build_index(docs, force_branch="bigram")
    ref = _python_reference(docs)
    terms = ["timeouy", "gatway"]
    want = ["timeouy", "gatway", "timeout", "gateway"]
    assert ref._expand(terms) == want
    assert index._expand(terms) == want
    vendored = retrieval.b4a_tok.BM25._expand(ref, terms)
    # same expansion set; per-unknown selection identical (checked one at a time)
    assert set(vendored) == set(want)
    assert ref._expand(["timeouy"]) == ["timeouy", "timeout"]
    assert ref._expand(["gatway"]) == ["gatway", "gateway"]
    # ids order identical and scores within rtol 1e-12 (contract A2 (c)/(d))
    for query in ("timeouy gatway", "gateway timeouy", "timeouy prefetch"):
        a, impl = retrieval.search_traced(index, query, top_k=10)
        assert impl == "rust"
        b = ref._python_search(query, 10)
        assert [m for m, _ in a] == [m for m, _ in b], query
        for (ma, sa), (mb, sb) in zip(a, b, strict=True):
            assert ma == mb
            assert abs(sa - sb) <= 1e-12 * max(abs(sa), abs(sb), 1e-12), (query, ma, sa, sb)


def test_expand_does_not_scan_the_vocabulary(monkeypatch):
    """`_expand` uses the candidate index, never the full `_fuzzy_candidates` walk."""
    ref = _python_reference()

    def boom(self):  # pragma: no cover - the assertion is the point
        raise AssertionError("full fuzzy vocabulary scan used")

    monkeypatch.setattr(retrieval.b4a_tok.BM25, "_fuzzy_candidates", boom)
    assert ref._expand(["timout"]) == ["timout", "timeout"]
    monkeypatch.undo()
    if _backend.backend().probe():
        index = retrieval.build_index(DOCS, force_branch="bigram")
        assert index._expand(["timout"]) == ["timout", "timeout"]
        assert index._rs_kernel.expand_terms(["timout"]) == ["timout", "timeout"]


# -- fallback / breaker -----------------------------------------------------


def test_fallback_import_and_abi_reasons(monkeypatch, tmp_path):
    # 1) no artifact (test hook per contract A1: monkeypatch artifact_candidates)
    monkeypatch.setattr(_backend, "artifact_candidates", lambda: [])
    backend = _backend.reset_backend()
    assert backend.probe() is False
    assert backend.reason == _backend.IMPL_FALLBACK_IMPORT
    assert backend.impl_value() == _backend.IMPL_FALLBACK_IMPORT
    index = retrieval.build_index(DOCS, force_branch="bigram")
    assert isinstance(index, retrieval._LedgerBM25)
    hits, impl = retrieval.search_traced(index, "gateway ledger", top_k=10)
    # contract A4: the probe failure reason travels with every event
    assert impl == "fallback-import"
    ref = _python_reference()
    assert _hits_sig(hits) == _hits_sig(ref._python_search("gateway ledger", 10))

    # 2) artifact present but ABI tag mismatch -> fallback-abi
    monkeypatch.undo()
    monkeypatch.setattr(_backend, "ABI_TAG", "ledger_core_rs/abi3-py311/999")
    backend = _backend.reset_backend()
    assert backend.probe() is False
    assert backend.reason == _backend.IMPL_FALLBACK_ABI
    assert backend.impl_value() == _backend.IMPL_FALLBACK_ABI
    index = retrieval.build_index(DOCS, force_branch="bigram")
    assert isinstance(index, retrieval._LedgerBM25)
    assert retrieval.search_traced(index, "gateway", top_k=5)[1] == "fallback-abi"


def test_rust_error_falls_back_same_request_and_breaker_trips():
    _require_rust()
    index = retrieval.build_index(DOCS, force_branch="bigram")
    ref = _python_reference()
    backend = _backend.backend()
    real_kernel = index._rs_kernel

    class _Boom:
        def search(self, q_terms, top_k):
            raise RuntimeError("boom")

    index._rs_kernel = _Boom()
    for attempt in range(1, _backend.BREAKER_THRESHOLD + 1):
        hits, impl = retrieval.search_traced(index, "gateway ledger", top_k=10)
        assert impl == _backend.IMPL_FALLBACK_ERROR, attempt
        # the same request is answered by Python, with identical results
        assert _hits_sig(hits) == _hits_sig(ref._python_search("gateway ledger", 10))
        assert backend.available is (attempt < _backend.BREAKER_THRESHOLD)
    # breaker is latched: no further attempt, every event records fallback-error
    assert backend.reason == "breaker"
    hits, impl = retrieval.search_traced(index, "gateway ledger", top_k=10)
    assert impl == "fallback-error"
    assert _hits_sig(hits) == _hits_sig(ref._python_search("gateway ledger", 10))
    assert backend.consecutive_errors == _backend.BREAKER_THRESHOLD
    # a fresh process state (reset) uses the kernel again
    fresh = _backend.reset_backend()
    assert fresh.probe() is True
    index._rs_kernel = real_kernel
    assert retrieval.search_traced(index, "gateway ledger", top_k=10)[1] == "rust"


def test_success_resets_consecutive_errors():
    _require_rust()
    index = retrieval.build_index(DOCS, force_branch="bigram")
    backend = _backend.backend()
    kernel = index._rs_kernel

    class _Boom:
        def search(self, q_terms, top_k):
            raise RuntimeError("boom")

    index._rs_kernel = _Boom()
    assert retrieval.search_traced(index, "gateway", top_k=5)[1] == "fallback-error"
    assert backend.consecutive_errors == 1
    index._rs_kernel = kernel
    assert retrieval.search_traced(index, "gateway", top_k=5)[1] == "rust"
    assert backend.consecutive_errors == 0
    assert backend.available is True


# -- impl column ------------------------------------------------------------


def _event(impl: str = "", *, matched_prefix: str = "") -> obs_model.RecallEvent:
    evs = [
        Evidence(memory_id="m1", matched_memory_id="m1", score=1.0, content="t", kind="fact",
                 tags=(), version=1, coverage=0.5, missing_terms=(), tier="project")
    ]
    result = TieredResult(
        query="q", evidence=evs,
        tiers=[TierTrace("project", 2, 2, 1, 1, 1, 0, 0, ["m1"], 0.1)],
        duration_ms=1.0, impl=impl,
    )
    return build_event(
        NOW, "s1", "q", evs, result, {"duration_ms": 2.0, "search_ms": 1.0, "source": "search"},
        matched_prefix=matched_prefix,
    )


def test_impl_column_is_additive_with_frozen_domain():
    assert "impl" in obs_model.ROW_COLUMNS
    # appended at the end (impl first; contract C3 src/b7-issue1 appends
    # tokenizer_branch right after it)
    assert tuple(obs_model.ROW_COLUMNS[-2:]) == ("impl", "tokenizer_branch")
    assert any(name == "impl" for name, _ddl in ADDITIVE_COLUMNS["recall_event"])
    assert obs_model.IMPLS == (
        "", "python", "rust", "fallback-import", "fallback-abi", "fallback-error",
    )
    # carried from the result, validated against the domain
    assert _event("rust").impl == "rust"
    assert _event("fallback-error").impl == "fallback-error"
    assert _event("bogus").impl == ""
    # template short-circuit never scores: impl stays empty
    sc = build_event(NOW, "s1", "[discussion: x]", [], None, {"duration_ms": 0.2},
                     matched_prefix="[discussion:")
    assert sc.impl == ""
    # old row without the column reads ''
    row = dict(zip(obs_model.ROW_COLUMNS, _event("rust").to_row(), strict=True))
    assert row["impl"] == "rust"
    assert row_to_event(row).impl == "rust"
    legacy = {k: v for k, v in row.items() if k != "impl"}
    legacy["id"] = 1
    legacy["injected"] = None
    legacy["injected_ids"] = None
    legacy["delivered_at"] = None
    assert row_to_event(legacy).impl == ""


def test_impl_roundtrips_through_obs_store_and_health(tmp_path):
    path = tmp_path / "obs.db"
    store = ObsStore(path)
    try:
        store.insert_event(_event("rust"))
        store.insert_event(_event("python"))
        store.insert_event(_event("fallback-error"))
        store.insert_event(build_event(NOW, "s1", "[discussion: y]", [], None,
                                      {"duration_ms": 0.1}, matched_prefix="[discussion:"))
        rows = store.events_for_day(NOW.strftime("%Y-%m-%d"))
        assert sorted(r.impl for r in rows) == ["", "fallback-error", "python", "rust"]
        h = obs_report.health(store, "24h", now=NOW)
        assert h["impl"]["rust"] == 1
        assert h["impl"]["python"] == 1
        assert h["impl"]["fallback-error"] == 1
        assert h["impl"]["unset"] == 1
        assert h["impl"]["fallback-import"] == 0
        text = obs_report.render_health(h)
        assert "impl" in text and "rust=1" in text and "fallback-error=1" in text
    finally:
        store.close()


# -- contract A1/A4/A5/A8 additions -----------------------------------------


def test_token_blob_rejects_whitespace_tokens():
    """Contract A1: token_blob refuses any token containing whitespace."""
    assert _backend.token_blob(["a", "b"]) == b"a\nb"
    assert _backend.token_blob([]) == b""
    assert _backend.token_blob(["中文", "b"]) == "中文\nb".encode()
    for bad in (["a b"], ["a", "b\tc"], ["a\nb"], ["a", "b\n"], ["a\u3000b"], [" x"], ["\x0b"]):
        with pytest.raises(ValueError):
            _backend.token_blob(bad)


def test_build_failure_counts_as_fallback_error_then_clears():
    """Contract A4: a Rust failure after a successful probe -> fallback-error."""
    _require_rust()
    backend = _backend.backend()
    # whitespace token: token_blob raises inside build_kernel -> python index
    bad_docs = [("d1", ["ok", "bad token"])]
    index = retrieval.build_index(bad_docs, force_branch="bigram")
    assert isinstance(index, retrieval._LedgerBM25)
    assert backend.consecutive_errors == 1
    assert backend.impl_value() == "fallback-error"
    hits, impl = retrieval.search_traced(index, "ok", top_k=5)
    assert impl == "fallback-error"  # the Python index that replaced the kernel
    # a later good build + successful Rust scoring clears counter and latch
    good = retrieval.build_index(DOCS, force_branch="bigram")
    assert isinstance(good, retrieval.RustIndex)
    hits, impl = retrieval.search_traced(good, "gateway ledger", top_k=5)
    assert impl == "rust"
    assert backend.consecutive_errors == 0
    assert backend.impl_value() == "rust"


def test_impl_write_boundary_normalizes_garbage(tmp_path):
    """Contract A5: build_event / to_row / insert_event all gate the value."""
    assert obs_model.normalize_impl("rust") == "rust"
    assert obs_model.normalize_impl("garbage") == ""
    assert obs_model.normalize_impl("garbage", default="python") == "python"
    assert obs_model.normalize_impl(None) == ""
    assert obs_model.normalize_impl("x" * 40) == ""
    assert obs_model.normalize_tokenizer_branch("jieba") == "jieba"
    assert obs_model.normalize_tokenizer_branch("garbage") == ""
    assert obs_model.normalize_tokenizer_branch("bigram") == "bigram"

    ev = _event("rust")
    ev.impl = "garbage"  # direct construction bypassing build_event
    row = dict(zip(obs_model.ROW_COLUMNS, ev.to_row(), strict=True))
    assert row["impl"] == ""
    store = ObsStore(tmp_path / "obs.db")
    try:
        ev.impl = "garbage"
        store.insert_event(ev)
        rows = store.events_for_day(NOW.strftime("%Y-%m-%d"))
        assert [r.impl for r in rows] == [""]
    finally:
        store.close()


def test_artifact_sha256sums_and_gitignore_boundary():
    """Contract A8: artifact hash pinned by SHA256SUMS; not git-ignored."""
    import hashlib
    import subprocess

    from core.retrieval import __file__ as _retrieval_file

    root = Path(_retrieval_file).resolve().parent.parent
    vendor = root / "vendor" / "ledger_core_rs"
    artifact = vendor / "ledger_core_rs.abi3.pyd"
    if not artifact.is_file():
        artifact = vendor / "ledger_core_rs.abi3.so"
    assert artifact.is_file(), f"missing built artifact under {vendor}"
    sums = vendor / "SHA256SUMS"
    assert sums.is_file()
    # M1: LF only — a CRLF checksum file breaks `sha256sum -c` on MSYS/Linux
    raw_sums = sums.read_bytes()
    _CR = bytes([13])
    _LF = bytes([10])
    assert _CR not in raw_sums, "SHA256SUMS must be LF-terminated (no CR)"
    assert raw_sums.endswith(_LF) and raw_sums.count(_LF) == 1
    entries = {}
    for line in sums.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            entries[name.strip()] = digest
    assert artifact.name in entries
    actual = hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert entries[artifact.name] == actual

    # .gitignore must not hide the shipped artifact (contract A8)
    if (root / ".git").exists() and shutil.which("git"):
        proc = subprocess.run(
            ["git", "check-ignore", "-q", str(artifact.relative_to(root))],
            cwd=str(root), capture_output=True,
        )
        assert proc.returncode != 0, "vendor artifact must not be git-ignored"
