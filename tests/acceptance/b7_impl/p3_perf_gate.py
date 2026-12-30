"""Probe P3 — issue #3 performance gate, sliced by ``impl`` (contract §A7/A7-M).

Measurement protocol (A7-M, frozen):
  * every arm runs in its **own fresh subprocess** (new interpreter, imports
    only this repo's ``core`` + the frozen corpus generator, corpus generated
    in-process);
  * 1 warmup + 5 timed ``retrieval.build_index`` calls -> median gates
    ``<100 ms``; only samples whose impl is ``rust`` count;
  * the long query (>=120 terms) and ``_expand`` 1x/2x are timed inside the
    build process;
  * the python arm runs in another subprocess under the same protocol and is
    reported only (never gates);
  * ``STRESS-INFO`` (165k-vocabulary stress corpus) and the 2x corpus are
    reported only.

Gate corpus: ``perf_corpus.py`` (5000 rows / 1.9M +/- 2% tokens / 110k +/- 10%
distinct terms).  Bands are asserted by the generator itself.

Prerequisite: core.retrieval.search_traced / core._backend + artifact; else RED.
Run:  python3 tests/acceptance/b7_impl/p3_perf_gate.py [--json OUT]
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

GATE_BUILD_MS = 100.0
GATE_LONG_QUERY_MS = 5.0
GATE_EXPAND_MS = 5.0
N_WARMUP = 1
N_BUILD = 5
N_QUERY = 7
N_EXPAND = 7
N_TYPO = 5
CHILD_JSON_PREFIX = "CHILD_JSON "


# ---------------------------------------------------------------------------
# child mode: one arm, one corpus, one fresh interpreter
# ---------------------------------------------------------------------------


def _child(arm: str, corpus: str, docs: int) -> int:
    from common import ROOT, backend_module  # noqa: F401  (ROOT from B7_REPO_ROOT)

    sys.path.insert(0, str(ROOT))
    import perf_corpus as PC
    from core import retrieval

    out: dict = {"arm": arm, "corpus": corpus, "docs": docs}
    bm = backend_module()
    if bm is None or not hasattr(retrieval, "search_traced"):
        out["error"] = "core._backend / retrieval.search_traced missing"
        print(CHILD_JSON_PREFIX + json.dumps(out, ensure_ascii=False))
        return 0
    if arm == "python":
        if not hasattr(bm, "artifact_candidates"):
            out["error"] = "artifact_candidates seam missing"
            print(CHILD_JSON_PREFIX + json.dumps(out, ensure_ascii=False))
            return 0
        bm.artifact_candidates = lambda: []
    if hasattr(bm, "reset_backend"):
        bm.reset_backend()
    if arm == "rust":
        backend = bm.backend()
        if not backend.probe():
            out["error"] = f"probe failed: reason={getattr(backend, 'reason', '?')!r}"
            print(CHILD_JSON_PREFIX + json.dumps(out, ensure_ascii=False))
            return 0

    items = PC.build_corpus(docs) if corpus == "frozen" else PC.build_stress_corpus(docs)
    stats = PC.corpus_stats(items)
    out["stats"] = stats
    long_text = PC.long_query_text()
    base_word, typo = PC.typo_query()
    sample_query = " ".join(items[0][1][:4])

    impl_counts: dict[str, int] = {}

    def _note(impl: str) -> None:
        impl_counts[impl] = impl_counts.get(impl, 0) + 1

    # warmup (untimed)
    t0 = time.perf_counter()
    idx = retrieval.build_index(items, force_branch="bigram")
    out["warmup_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
    _hits, impl0 = retrieval.search_traced(idx, sample_query, top_k=10)
    _note(impl0)
    out["hits_sample"] = len(_hits)

    build_ms: list[float] = []
    for _ in range(N_BUILD):
        t0 = time.perf_counter()
        idx = retrieval.build_index(items, force_branch="bigram")
        build_ms.append(round((time.perf_counter() - t0) * 1000.0, 3))
    out["build_ms"] = build_ms
    _hits, impl1 = retrieval.search_traced(idx, long_text, top_k=10)
    _note(impl1)
    out["long_query_hits"] = len(_hits)

    q_ms: list[float] = []
    for _ in range(N_QUERY):
        t0 = time.perf_counter()
        hits = idx.search(long_text, top_k=10)
        q_ms.append(round((time.perf_counter() - t0) * 1000.0, 3))
        if not hits:
            out["error"] = "long query returned no hits"
            break
    out["long_query_ms"] = q_ms
    _hits, impl2 = retrieval.search_traced(idx, long_text, top_k=10)
    _note(impl2)

    # _expand timing on the typo query (candidate index, not O(vocab) scan)
    ty_terms = [idx.normalize(t) for t in idx.query_fn(typo)]
    expanded = idx._expand(list(ty_terms))
    out["expanded_added"] = [t for t in expanded if t not in ty_terms]
    expand_ms: list[float] = []
    for _ in range(N_EXPAND):
        t0 = time.perf_counter()
        idx._expand(list(ty_terms))
        expand_ms.append(round((time.perf_counter() - t0) * 1000.0, 4))
    out["expand_ms"] = expand_ms

    typo_ms: list[float] = []
    for _ in range(N_TYPO):
        t0 = time.perf_counter()
        hits = idx.search(typo, top_k=10)
        typo_ms.append(round((time.perf_counter() - t0) * 1000.0, 3))
    out["typo_search_ms"] = typo_ms
    _hits, impl3 = retrieval.search_traced(idx, typo, top_k=10)
    _note(impl3)
    out["impl_counts"] = impl_counts
    print(CHILD_JSON_PREFIX + json.dumps(out, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------------------
# parent mode
# ---------------------------------------------------------------------------


def _spawn(arm: str, corpus: str, docs: int, timeout: float = 180.0) -> dict:
    env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--child",
         "--arm", arm, "--corpus", corpus, "--docs", str(docs)],
        capture_output=True, text=True, env=env, timeout=timeout,
    )
    payload = None
    for line in proc.stdout.splitlines():
        if line.startswith(CHILD_JSON_PREFIX):
            payload = json.loads(line[len(CHILD_JSON_PREFIX):])
    if payload is None:
        return {
            "arm": arm, "corpus": corpus, "docs": docs,
            "error": f"child produced no payload (rc={proc.returncode}): "
                     f"{(proc.stderr or proc.stdout)[-400:]}",
        }
    return payload


def _median(xs: list[float]) -> float:
    return round(statistics.median(xs), 3) if xs else float("nan")


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--child" in argv:
        def _arg(name: str, default: str) -> str:
            return argv[argv.index(name) + 1] if name in argv else default

        return _child(_arg("--arm", "rust"), _arg("--corpus", "frozen"), int(_arg("--docs", "5000")))

    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    from common import Recorder, backend_module, emit_json, rust_artifact_present

    rec = Recorder("p3_perf_gate")
    import perf_corpus as PC

    bands = PC.check_frozen_bands()
    rec.info(
        "CORPUS-FROZEN",
        f"5000 rows / {bands['tokens']} tokens / {bands['distinct']} distinct terms "
        f"(bands: tokens 1.9M+-2%, distinct 110k+-10%)",
    )

    bm = backend_module()
    from core import retrieval

    if bm is None or not hasattr(retrieval, "search_traced"):
        rec.red("PERF-0", "core/_backend.py + retrieval.search_traced not delivered: perf gate pending")
        _finish(rec, json_out)
        return 0
    if not rust_artifact_present():
        rec.red("PERF-0", "vendor/ledger_core_rs artifact missing: rust perf gate pending")
        _finish(rec, json_out)
        return 0

    runs: dict[str, dict] = {}
    plan = [
        ("rust", "frozen", 5000, "gate-1x"),
        ("rust", "frozen", 10000, "rust-2x"),
        ("python", "frozen", 5000, "python-1x"),
        ("rust", "stress", 5000, "STRESS-INFO-rust"),
        ("python", "stress", 5000, "STRESS-INFO-python"),
    ]
    for arm, corpus, docs, key in plan:
        payload = _spawn(arm, corpus, docs)
        runs[key] = payload
        if "error" in payload:
            rec.info(key.upper(), f"child error: {payload['error']}")
            continue
        rec.info(
            key.upper(),
            json.dumps(
                {
                    "arm": arm,
                    "corpus": corpus,
                    "docs": docs,
                    "stats": payload.get("stats"),
                    "impl_counts": payload.get("impl_counts"),
                    "warmup_ms": payload.get("warmup_ms"),
                    "build_ms_samples": payload.get("build_ms"),
                    "build_median_ms": _median(payload.get("build_ms", [])),
                    "long_query_median_ms": _median(payload.get("long_query_ms", [])),
                    "long_query_samples": payload.get("long_query_ms"),
                    "expand_median_ms": _median(payload.get("expand_ms", [])),
                    "expand_samples": payload.get("expand_ms"),
                    "typo_search_median_ms": _median(payload.get("typo_search_ms", [])),
                    "expanded_added": payload.get("expanded_added"),
                    "long_query_hits": payload.get("long_query_hits"),
                },
                ensure_ascii=False,
            ),
        )

    gate = runs.get("gate-1x", {})
    if "error" in gate:
        rec.fail("PERF-0b", f"rust 1x gate arm failed: {gate['error']}")
        _finish(rec, json_out)
        return 1

    # ---- sample admissibility: only impl == 'rust' samples count ----------
    impl_counts = gate.get("impl_counts", {})
    rust_impl_ok = bool(impl_counts) and set(impl_counts) == {"rust"}
    rec.check(
        "PERF-1a",
        rust_impl_ok,
        f"gate arm impl distribution={impl_counts} (all samples must be impl='rust')",
    )
    if not rust_impl_ok:
        rec.fail(
            "PERF-1b",
            "no impl='rust' samples on the gate arm -> every sample is excluded "
            "from the rust gate (fallback/python samples are reported separately)",
        )
        _finish(rec, json_out)
        return 1

    build_ms = gate.get("build_ms", [])
    rec.check("PERF-1c", len(build_ms) == N_BUILD, f"timed build samples={len(build_ms)} (warmup={N_WARMUP})")
    med_build = _median(build_ms)
    rec.check(
        "PERF-1d",
        med_build < GATE_BUILD_MS,
        f"frozen corpus 5000 rows build median={med_build} ms (samples={build_ms}; gate <{GATE_BUILD_MS:.0f} ms, "
        f"impl='rust', 1 warmup + {N_BUILD} timed, fresh subprocess)",
    )

    # long query
    q_ms = gate.get("long_query_ms", [])
    rec.check("PERF-2a", len(q_ms) == N_QUERY, f"long query samples={len(q_ms)}")
    q_terms = len(PC.long_query_text().split())
    rec.check("PERF-2b", q_terms >= 120 and gate.get("long_query_hits", 0) > 0,
              f"long query terms={q_terms}, hits={gate.get('long_query_hits')}")
    med_q = _median(q_ms)
    rec.check(
        "PERF-2c",
        med_q < GATE_LONG_QUERY_MS,
        f"long query ({q_terms} terms) median={med_q} ms (samples={q_ms}; gate <{GATE_LONG_QUERY_MS:.0f} ms)",
    )

    # _expand: 1x (gate arm) vs 2x (rust 2x child), both <5ms and ratio <= 2
    e1 = gate.get("expand_ms", [])
    e2 = runs.get("rust-2x", {}).get("expand_ms", [])
    if not gate.get("expanded_added"):
        rec.fail("PERF-3a", f"typo query expanded to nothing: {gate.get('expanded_added')!r}")
    else:
        rec.ok("PERF-3a", f"typo expansion: {gate.get('expanded_added')}")
    if len(e1) == N_EXPAND and len(e2) == N_EXPAND:
        m1, m2 = statistics.median(e1), statistics.median(e2)
        if max(m1, m2) < 1.0:
            rec.check("PERF-3b", True, f"_expand median 1x={m1:.4f}ms 2x={m2:.4f}ms (under timer floor)")
        else:
            rec.check(
                "PERF-3b",
                m1 < GATE_EXPAND_MS and m2 < GATE_EXPAND_MS and m2 <= 2.0 * m1,
                f"_expand median 1x={m1:.4f}ms 2x={m2:.4f}ms (both <{GATE_EXPAND_MS:.0f} ms, ratio<=2)",
            )
    else:
        rec.fail("PERF-3b", f"expand samples 1x={len(e1)} 2x={len(e2)} (need {N_EXPAND} each)")

    # 2x build / stress / python arms: report only
    r2 = runs.get("rust-2x", {})
    if "error" not in r2:
        rec.info("PERF-2X-BUILD", f"median={_median(r2.get('build_ms', []))} ms "
                                   f"samples={r2.get('build_ms')} (2x corpus, INFO only)")
    py = runs.get("python-1x", {})
    if "error" not in py:
        rec.info("PERF-PYTHON", f"build median={_median(py.get('build_ms', []))} ms, "
                                 f"long query median={_median(py.get('long_query_ms', []))} ms, "
                                 f"impl={py.get('impl_counts')} (INFO only, not gated)")
    sig_counts: dict[str, int] = {}
    for key, payload in runs.items():
        if "error" in payload:
            sig_counts["error"] = sig_counts.get("error", 0) + 1
            continue
        for impl, n in (payload.get("impl_counts") or {}).items():
            sig_counts[impl] = sig_counts.get(impl, 0) + int(n)
    rec.info("PERF-IMPL-DIST", f"all child samples by impl: {sig_counts} "
                                f"(fallback/python excluded from the rust gate)")
    _finish(rec, json_out)
    return 0


def _finish(rec: Recorder, json_out: str | None) -> None:
    from common import emit_json

    payload = {"probe": "p3_perf_gate", "rows": rec.rows}
    _p, fails, _red = rec.summary()
    emit_json(json_out, payload)
    if fails:
        raise SystemExit(1)


if __name__ == "__main__":
    raise SystemExit(main())
