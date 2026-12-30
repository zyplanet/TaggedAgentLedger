"""Probe P2 — scoring backend fallback, impl in events, circuit breaker (contract §A2/A4/A5).

Independent acceptance probe (does not reuse dev's tests/test_b7_rust.py).

Checks:
  FB-IMPORT-1..4   no artifact: probe fails once per process, reason
                   fallback-import, Python path, hits identical to the vendored
                   reference, probe not retried per call
  FB-ABI-1..3      artifact present but ABI tag wrong: reason fallback-abi,
                   Python path, hits identical
  FB-ERR-1..6      one Rust exception: same request recomputed in Python, hits
                   identical, impl=fallback-error; 3 consecutive errors trip
                   the breaker (one WARNING); after the breaker every event is
                   fallback-error; a success in between resets the counter
  FB-BUILD-1..3    A1/A4: a token containing whitespace makes token_blob raise;
                   build_kernel counts it as a Rust error, returns the Python
                   index and latches impl=fallback-error
  FB-OBS-1a..1d    the *event* impl (store.tiered_search -> TieredResult.impl ->
                   build_event -> recall_event.impl in the sidecar) for
                   fallback-import / fallback-abi / rust / breaker
  FB-OBS-2         report.health()["impl"] distribution + fallback rate formula
                   + render_health line

Prerequisites: core/_backend.py + impl plumbing (else RED). FB-ERR/FB-BUILD need
the Rust artifact.
Run:  python3 tests/acceptance/b7_impl/p2_fallback.py [--json OUT]
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import (  # noqa: E402
    ALLOWED_IMPLS,
    ROOT,
    Recorder,
    backend_module,
    emit_json,
    hits_equal,
    rust_artifact_present,
)

sys.path.insert(0, str(ROOT))

DOCS = [
    ("d1", ["gateway", "timeout", "in", "the", "control", "pipe"]),
    ("d2", ["gateway", "retry", "backoff", "policy"]),
    ("d3", ["router", "config", "for", "the", "cluster", "link"]),
    ("d4", ["pottery", "class", "schedule", "for", "beginners"]),
    ("d5", ["ledger", "prefetch", "budget", "line"]),
]
QUERY = "gatewaz timeout"  # typo -> expands to gateway (df 2)
QUERY_2 = "router config"


def _reference_hits(items, query, top_k=10):
    from core import retrieval

    from brain4agent import tokenize as b4a_tok

    index_fn, query_fn = retrieval.tokenizers("bigram")
    idx = b4a_tok.BM25(
        k1=retrieval.BM25_K1,
        b=retrieval.BM25_B,
        index_fn=index_fn,
        query_fn=query_fn,
        fuzzy=True,
        normalize=b4a_tok.stem_term,
        phrase_bonus=retrieval.PHRASE_BONUS,
        proximity_bonus=retrieval.PROXIMITY_BONUS,
        proximity_window=retrieval.PROXIMITY_WINDOW,
        proximity_min_terms=retrieval.PROXIMITY_MIN_TERMS,
        proximity_min_doc_tokens=retrieval.PROXIMITY_MIN_DOC_TOKENS,
    )
    idx.index_tokens([(d, list(t)) for d, t in items])
    return idx.search(query, top_k=top_k)


def _search_traced(index, query, top_k=10):
    from core import retrieval

    fn = getattr(retrieval, "search_traced", None)
    if fn is None:
        return None, ""
    return fn(index, query, top_k=top_k)


def _reset(bm):
    fn = getattr(bm, "reset_backend", None)
    if fn is not None:
        return fn()
    return bm.backend()


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def _store_event_impl(tmp: Path, tag: str) -> dict:
    """End-to-end: store.tiered_search -> TieredResult.impl -> build_event -> obs row."""
    from core.obs import model as om
    from core.obs.store import ObsStore
    from core.store import LedgerStore

    db = tmp / f"ledger_{tag}.db"
    obs_path = tmp / f"obs_{tag}.db"
    s = LedgerStore(db, force_branch="bigram")
    try:
        s.add(kind="fact", tags=["project:b7x"], text="gateway timeout ledger probe")
        res = s.tiered_search(
            "gateway timeout", session_id="b7s", project="b7x", profile="b7x", warm_wait_ms=4000
        )
    finally:
        s.close()
    now = datetime.now(timezone.utc)
    ev = om.build_event(
        now, "b7s", "gateway timeout", res.evidence, res,
        {"duration_ms": 1.0, "search_ms": res.duration_ms, "source": "search"}, "",
    )
    obstore = ObsStore(obs_path)
    assert obstore.check() == ""
    obstore.insert_event(ev)
    rows = obstore.all_events()
    obstore.close()
    return {
        "result_impl": str(getattr(res, "impl", "")),
        "event_impl": str(getattr(ev, "impl", "")),
        "db_impl": str(rows[0].impl) if rows else "",
        "evidence_n": len(res.evidence),
    }


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p2_fallback")

    bm = backend_module()
    if bm is None:
        rec.red("FB-0", "core/_backend.py missing (backend assembly not delivered)")
        _finish(rec, json_out)
        return 0
    from core import retrieval

    if not hasattr(retrieval, "search_traced"):
        rec.red("FB-0b", "core.retrieval.search_traced missing (impl plumbing not delivered)")
        _finish(rec, json_out)
        return 0
    if not hasattr(bm, "artifact_candidates"):
        rec.red("FB-0c", "core._backend.artifact_candidates seam missing (cannot force fallback in-process)")
        _finish(rec, json_out)
        return 0

    tmp = Path(tempfile.mkdtemp(prefix="b7_p2_"))
    ref_hits = _reference_hits(DOCS, QUERY)
    ref_hits2 = _reference_hits(DOCS, QUERY_2)
    assert ref_hits and ref_hits2, "reference query produced no hits"

    orig_candidates = bm.artifact_candidates

    # ---- FB-IMPORT: missing artifact --------------------------------------
    calls = {"n": 0}

    def empty_candidates():
        calls["n"] += 1
        return []

    bm.artifact_candidates = empty_candidates
    try:
        backend = _reset(bm)
        ok_probe = backend.probe()
        rec.check("FB-IMPORT-1", ok_probe is False, f"probe()={ok_probe} with no artifact")
        rec.check(
            "FB-IMPORT-2",
            getattr(backend, "reason", "") == "fallback-import",
            f"backend.reason={getattr(backend, 'reason', '?')!r}",
        )
        idx = retrieval.build_index(DOCS, force_branch="bigram")
        hits, impl = _search_traced(idx, QUERY)
        rec.check("FB-IMPORT-3a", impl == "fallback-import",
                  f"impl={impl!r} (A4: probe failed on loading artifact -> fallback-import)")
        eq, why = hits_equal(hits, ref_hits)
        rec.check("FB-IMPORT-3b", eq, f"hits equal vendored reference: {why or 'bit-exact'}")
        for _ in range(3):
            _search_traced(idx, QUERY_2)
            retrieval.build_index(DOCS[:2], force_branch="bigram")
        rec.check(
            "FB-IMPORT-4",
            calls["n"] <= 2,
            f"artifact probe attempts={calls['n']} across repeated build/search (must not be per call)",
        )
        ev = _store_event_impl(tmp, "import")
        rec.check(
            "FB-OBS-1a",
            ev["result_impl"] == ev["event_impl"] == ev["db_impl"] == "fallback-import",
            f"no-artifact event chain: {ev}",
        )
    finally:
        bm.artifact_candidates = orig_candidates

    # ---- FB-ABI: wrong ABI tag -------------------------------------------
    if hasattr(bm, "ABI_TAG"):
        orig_tag = bm.ABI_TAG
        bm.ABI_TAG = str(orig_tag) + "-b7-bogus"
        try:
            backend_abi = _reset(bm)
            ok_abi = backend_abi.probe()
            rec.check("FB-ABI-1", ok_abi is False, f"probe()={ok_abi} with wrong ABI tag")
            rec.check(
                "FB-ABI-2",
                getattr(backend_abi, "reason", "") == "fallback-abi",
                f"backend.reason={getattr(backend_abi, 'reason', '?')!r}",
            )
            idx_abi = retrieval.build_index(DOCS, force_branch="bigram")
            hits_abi, impl_abi = _search_traced(idx_abi, QUERY)
            eq, why = hits_equal(hits_abi, ref_hits)
            rec.check(
                "FB-ABI-3",
                impl_abi == "fallback-abi" and eq,
                f"impl={impl_abi!r} hits equal reference: {why or 'bit-exact'}",
            )
            ev_abi = _store_event_impl(tmp, "abi")
            rec.check(
                "FB-OBS-1b",
                ev_abi["result_impl"] == ev_abi["event_impl"] == ev_abi["db_impl"] == "fallback-abi",
                f"abi-failure event chain: {ev_abi}",
            )
        finally:
            bm.ABI_TAG = orig_tag
    else:
        rec.red("FB-ABI-1", "core._backend has no ABI_TAG seam (cannot simulate an ABI mismatch)")

    # ---- healthy rust event chain ----------------------------------------
    if not rust_artifact_present():
        rec.red("FB-ERR-1", "vendor/ledger_core_rs artifact missing: error-path/breaker checks pending")
    else:
        handler = _Capture()
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        try:
            backend = _reset(bm)
            if not backend.probe():
                rec.fail(
                    "FB-ERR-0",
                    f"probe failed with artifact present: reason={backend.reason!r} "
                    f"last_error={getattr(backend, 'last_error', '?')!r}",
                )
            else:
                ev_rust = _store_event_impl(tmp, "rust")
                rec.check(
                    "FB-OBS-1c",
                    ev_rust["result_impl"] == ev_rust["event_impl"] == ev_rust["db_impl"] == "rust",
                    f"healthy rust event chain: {ev_rust}",
                )
                idx = retrieval.build_index(DOCS, force_branch="bigram")
                _h, impl0 = _search_traced(idx, QUERY)
                rec.check("FB-ERR-0b", impl0 == "rust", f"healthy rust search impl={impl0!r}")
                real_kernel = getattr(idx, "_rs_kernel", None)
                if real_kernel is None:
                    rec.red("FB-ERR-1", "index has no _rs_kernel handle to inject a failing kernel")
                else:
                    class _Boom:
                        def search(self, q_terms, top_k):
                            raise RuntimeError("b7-injected-rust-failure")

                    idx._rs_kernel = _Boom()
                    threshold = int(getattr(bm, "BREAKER_THRESHOLD", 3))
                    rec.check("FB-ERR-1a", threshold == 3, f"BREAKER_THRESHOLD={threshold}")
                    for attempt in range(1, threshold + 1):
                        hits, impl = _search_traced(idx, QUERY)
                        eq, why = hits_equal(hits, ref_hits)
                        rec.check(
                            f"FB-ERR-2.{attempt}",
                            impl == "fallback-error" and eq and backend.available is (attempt < threshold),
                            f"attempt {attempt}: impl={impl!r} hits_equal={eq} ({why or 'bit-exact'}) "
                            f"available={backend.available}",
                        )
                    rec.check(
                        "FB-ERR-3",
                        getattr(backend, "reason", "") == "breaker",
                        f"reason after {threshold} consecutive errors={getattr(backend, 'reason', '?')!r}",
                    )
                    hits4, impl4 = _search_traced(idx, QUERY)
                    eq4, why4 = hits_equal(hits4, ref_hits)
                    rec.check(
                        "FB-ERR-4",
                        impl4 == "fallback-error" and eq4,
                        f"after breaker: impl={impl4!r} hits_equal={eq4} ({why4 or 'bit-exact'}) "
                        f"(A4: breaker-latched events record fallback-error)",
                    )
                    warns = [r for r in handler.records if r.levelno == logging.WARNING]
                    rec.check(
                        "FB-ERR-5",
                        any("breaker" in r.getMessage().lower() for r in warns),
                        f"WARNING records={len(warns)}; breaker warning present",
                    )
                    ev_breaker = _store_event_impl(tmp, "breaker")
                    rec.check(
                        "FB-OBS-1d",
                        ev_breaker["result_impl"] == ev_breaker["event_impl"]
                        == ev_breaker["db_impl"] == "fallback-error",
                        f"breaker-latched event chain: {ev_breaker}",
                    )

            # consecutive counter resets on a success (fresh backend)
            backend2 = _reset(bm)
            if backend2.probe():
                idx2 = retrieval.build_index(DOCS, force_branch="bigram")
                real_kernel2 = getattr(idx2, "_rs_kernel", None)
                if real_kernel2 is not None:
                    class _Boom2:
                        def search(self, q_terms, top_k):
                            raise RuntimeError("b7-injected-rust-failure-2")

                    idx2._rs_kernel = _Boom2()
                    _h1, i1 = _search_traced(idx2, QUERY)
                    _h2, i2 = _search_traced(idx2, QUERY)
                    ok_after_two = backend2.available
                    idx2._rs_kernel = real_kernel2
                    _h3, i3 = _search_traced(idx2, QUERY)
                    idx2._rs_kernel = _Boom2()
                    _h4, i4 = _search_traced(idx2, QUERY)
                    _h5, i5 = _search_traced(idx2, QUERY)
                    still_avail = backend2.available
                    rec.check(
                        "FB-ERR-6",
                        i1 == "fallback-error" and i2 == "fallback-error" and ok_after_two
                        and i3 == "rust" and i4 == "fallback-error" and i5 == "fallback-error"
                        and still_avail,
                        f"2 errs -> ok({ok_after_two}); success {i3!r}; 2 more errs -> "
                        f"still available({still_avail}) = consecutive counter reset on success",
                    )

            # ---- FB-BUILD: A1 whitespace token rejection -> build fallback ---
            backend3 = _reset(bm)
            if backend3.probe():
                bad_items = [(d, list(t)) for d, t in DOCS] + [("bad", ["bad token"])]
                idx_bad = retrieval.build_index(bad_items, force_branch="bigram")
                hits_bad, impl_bad = _search_traced(idx_bad, QUERY)
                ref_bad = _reference_hits(bad_items, QUERY)
                eq_b, why_b = hits_equal(hits_bad, ref_bad)
                ce = int(getattr(backend3, "consecutive_errors", -1))
                rec.check(
                    "FB-BUILD-1",
                    impl_bad == "fallback-error" and eq_b,
                    f"whitespace token build: impl={impl_bad!r} hits_equal={eq_b} ({why_b or 'bit-exact'})",
                )
                rec.check(
                    "FB-BUILD-2",
                    ce == 1 and getattr(backend3, "_error_latch", True) is True,
                    f"build failure counted: consecutive_errors={ce} error_latch=True",
                )
                # a whitespace newline / tab must be rejected too
                for bad_tok in ("a\nb", "a\tb", "a b"):
                    try:
                        bm.token_blob(["ok", bad_tok])
                        rejected = False
                    except ValueError:
                        rejected = True
                    except Exception:
                        rejected = False
                    if not rejected:
                        rec.fail("FB-BUILD-3", f"token_blob accepted whitespace token {bad_tok!r}")
                        break
                else:
                    rec.ok("FB-BUILD-3", "token_blob rejects newline/tab/space tokens with ValueError")
            else:
                rec.fail("FB-BUILD-1", f"probe failed before build-failure check: {backend3.reason!r}")
        finally:
            root_logger.removeHandler(handler)

    # ---- FB-OBS-2: health() impl distribution + fallback rate formula -----
    from core.obs import model as om
    from core.obs import report as obs_report
    from core.obs.store import ObsStore

    if hasattr(om, "IMPLS"):
        obs2 = ObsStore(tmp / "health_obs.db")
        assert obs2.check() == ""
        now = datetime.now(timezone.utc)
        for value in ("rust", "fallback-import", "fallback-abi", "fallback-error", "python"):
            ev = om.build_event(
                now, "b7s", "q", [], None,
                {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "", impl=value,
            )
            obs2.insert_event(ev)
        h = obs_report.health(obs2, "24h", now=now)
        impl_block = h.get("impl")
        rec.check(
            "FB-OBS-2a",
            isinstance(impl_block, dict)
            and all(impl_block.get(v, 0) >= 1 for v in
                    ("rust", "fallback-import", "fallback-abi", "fallback-error", "python")),
            f"health()['impl']={impl_block}",
        )
        scoped = {k: int(impl_block.get(k, 0)) for k in om.IMPLS if k}
        with_impl = sum(scoped.values())
        fb = scoped.get("fallback-import", 0) + scoped.get("fallback-abi", 0) + scoped.get("fallback-error", 0)
        expected_rate = (fb / with_impl) if with_impl else 0.0
        rec.check(
            "FB-OBS-2b",
            with_impl == 5 and fb == 3 and abs(expected_rate - 0.6) < 1e-9,
            f"fallback trigger rate formula = {fb}/{with_impl} = {expected_rate:.3f} (expected 3/5)",
        )
        rendered = obs_report.render_health(h)
        rec.check("FB-OBS-2c", "impl" in rendered and "fallback-error" in rendered,
                  "render_health has an impl distribution line")
        obs2.close()
    else:
        rec.red("FB-OBS-2", "obs model has no IMPLS value domain yet")

    _finish(rec, json_out)
    return 0


def _finish(rec: Recorder, json_out: str | None) -> None:
    payload = {"probe": "p2_fallback", "rows": rec.rows}
    _p, fails, _red = rec.summary()
    emit_json(json_out, payload)
    if fails:
        raise SystemExit(1)


if __name__ == "__main__":
    raise SystemExit(main())
