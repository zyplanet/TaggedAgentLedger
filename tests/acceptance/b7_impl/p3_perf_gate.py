"""Probe P3 — issue #3 performance gate, sliced by ``impl``.

Gate (frozen §7.5 / issue #3 验收口径):
  * 5000-row isolated corpus: index build median < 100 ms, **impl='rust'** samples
  * long query (120+ terms): median < 5 ms, impl='rust'
  * ``_expand`` no longer O(vocab): typo query at 2x corpus does not degrade
    (both < 5 ms, 2x/1x ratio < 2 unless under the timer floor)
  * ``fallback-*`` / ``python`` samples are reported separately and NEVER count
    toward the rust gate (fallback trigger rate is a health metric)

The corpus is synthetic + deterministic (no external files, no live DB copy).
Prerequisite: core.retrieval.search_traced / core._backend + artifact (else RED).
Run:  python3 tests/acceptance/b7_impl/p3_perf_gate.py [--json OUT]
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import (  # noqa: E402
    ROOT,
    Recorder,
    backend_module,
    emit_json,
    rust_artifact_present,
)

sys.path.insert(0, str(ROOT))

SYLLABLES = [
    "ba", "be", "bi", "bo", "bu", "ca", "ce", "ci", "co", "cu",
    "da", "de", "di", "do", "du", "fa", "fe", "fi", "fo", "fu",
    "ga", "ge", "gi", "go", "gu", "ha", "he", "hi", "ho", "hu",
    "ja", "je", "ji", "jo", "ju", "ka", "ke", "ki", "ko", "ku",
    "la", "le", "li", "lo", "lu", "ma", "me", "mi", "mo", "mu",
    "na", "ne", "ni", "no", "nu", "pa", "pe", "pi", "po", "pu",
    "ra", "re", "ri", "ro", "ru", "sa", "se", "si", "so", "su",
    "ta", "te", "ti", "to", "tu", "va", "ve", "vi", "vo", "vu",
    "wa", "we", "wi", "wo", "wu", "xa", "xe", "xi", "xo", "xu",
    "ya", "ye", "yi", "yo", "yu", "za", "ze", "zi", "zo", "zu",
]

CN_CHARS = (
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何除消构府称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属圆包火住调满县局照参红细引听该铁价严龙飞"
)


def _vocab(n: int) -> list[str]:
    """``n`` distinct 6-letter ASCII words from the syllable alphabet (3 x 2)."""
    words: list[str] = []
    i = 0
    while len(words) < n:
        a = i % 100
        b = (i // 100) % 100
        c = (i // 10000) % 100
        words.append(SYLLABLES[a] + SYLLABLES[b] + SYLLABLES[c])
        i += 1
    return words


def build_corpus(n_docs: int) -> tuple[list[tuple[str, list[str]]], list[str], str, str]:
    """Deterministic synthetic corpus; returns (items, long_query_terms, long_query_text, typo_query).

    Sized like the issue #3 baseline: ~5000 rows x ~380 tokens (~1.9M tokens,
    the live bigram token count at 5k rows), so the 100 ms build gate is not
    trivially met by a too-small corpus.
    """
    # ASCII vocab grows with the corpus (8 words/row) so an O(vocab) fuzzy scan
    # would visibly degrade at 2x while a candidate index does not.
    n_ascii = n_docs * 8
    vocab = _vocab(n_ascii)
    n_cn = len(CN_CHARS)
    items: list[tuple[str, list[str]]] = []
    for i in range(n_docs):
        ascii_toks = [vocab[(i * 37 + k * 409) % n_ascii] for k in range(20)]
        cn_text = "".join(
            CN_CHARS[(i * 7 + k * 11 + k * k * 3 + (i // 997) * 137) % n_cn]
            for k in range(361)
        )
        # bigram-tokenise the Chinese run the same way the production bigram
        # branch does (avoid importing the tokenizer in the generator loop)
        cn_toks = [cn_text[j : j + 2] for j in range(len(cn_text) - 1)]
        items.append((f"d{i:05d}", ascii_toks + cn_toks))
    long_terms = [vocab[i] for i in range(120)]
    long_text = " ".join(long_terms)
    base_word = vocab[0]
    typo = base_word[:-1] + "q"  # one substitution, not in the corpus
    assert typo not in set(vocab) and len(typo) == 6 and typo.isalpha()
    return items, long_terms, long_text, typo


class Samples:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, kind: str, impl: str, ms: float, **extra) -> None:
        self.rows.append({"kind": kind, "impl": impl or "unset", "ms": round(ms, 3), **extra})

    def by(self, kind: str, impl: str) -> list[float]:
        return [r["ms"] for r in self.rows if r["kind"] == kind and r["impl"] == impl]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.rows:
            out[r["impl"]] = out.get(r["impl"], 0) + 1
        return out


def _timed_factories():
    """Return (impl_label, build_fn) helpers for the current backend arm."""
    from core import retrieval

    def traced_impl(index, query):
        fn = getattr(retrieval, "search_traced", None)
        if fn is None:
            return ""
        _hits, impl = fn(index, query, top_k=10)
        return str(impl)

    return traced_impl


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p3_perf_gate")
    samples = Samples()

    bm = backend_module()
    from core import retrieval

    if bm is None or not hasattr(retrieval, "search_traced") or not hasattr(bm, "artifact_candidates"):
        rec.red("PERF-0", "core/_backend.py + retrieval.search_traced not delivered: perf gate pending")
        _finish(rec, samples, json_out)
        return 0

    traced_impl = _timed_factories()
    items_5k, long_terms, long_text, typo = build_corpus(5000)
    items_10k, _lt, _ltxt, _t = build_corpus(10000)
    assert len(long_terms) == 120 and len(set(long_terms)) == 120
    rec.info("CORPUS", f"5000 docs / {sum(len(t) for _, t in items_5k)} tokens / "
                       f"10000 docs / {sum(len(t) for _, t in items_10k)} tokens; "
                       f"long query terms={len(long_terms)}; typo={typo!r}")

    def measure(arm: str, items, n_build=3, n_query=5, expect_impl: str = "python"):
        times_build: list[float] = []
        impls_search: list[str] = []
        index = None
        for _ in range(n_build):
            t0 = time.perf_counter()
            index = retrieval.build_index(items, force_branch="bigram")
            times_build.append((time.perf_counter() - t0) * 1000.0)
            impls_search.append(traced_impl(index, long_text))
        q_times: list[float] = []
        for _ in range(n_query):
            t0 = time.perf_counter()
            hits = index.search(long_text, top_k=10)
            q_times.append((time.perf_counter() - t0) * 1000.0)
            assert hits, "long query returned no hits"
            impls_search.append(traced_impl(index, long_text))
        # _expand timing on the typo query (candidate index vs O(vocab) scan)
        expand_fn = getattr(index, "_expand", None)
        ty_query = [index.normalize(t) for t in index.query_fn(typo)]
        e_times: list[float] = []
        if expand_fn is not None:
            for _ in range(7):
                t0 = time.perf_counter()
                expand_fn(list(ty_query))
                e_times.append((time.perf_counter() - t0) * 1000.0)
        # full typo search too (covers _expand + scoring, the spike's mixed_typo)
        s_times: list[float] = []
        for _ in range(5):
            t0 = time.perf_counter()
            hits = index.search(typo, top_k=10)
            s_times.append((time.perf_counter() - t0) * 1000.0)
        # the pre-fix O(vocab) scan (vendored BM25._expand) on the same _df, for
        # comparison only: if it is slow and grows at 2x while the indexed path
        # does not, the entry gate (issue #3) is demonstrably met.
        old_expand = None
        try:
            from brain4agent import tokenize as b4a_tok

            old_times: list[float] = []
            for _ in range(3):
                t0 = time.perf_counter()
                b4a_tok.BM25._expand(index, list(ty_query))
                old_times.append((time.perf_counter() - t0) * 1000.0)
            old_expand = round(statistics.median(old_times), 3)
        except Exception as exc:  # noqa: BLE001
            old_expand = f"n/a ({type(exc).__name__})"
        impl_typo = traced_impl(index, typo)
        impls_search.extend([impl_typo, traced_impl(index, typo)])
        impl_counts = {}
        for v in impls_search:
            impl_counts[v] = impl_counts.get(v, 0) + 1
        # label samples by the impl that actually scored
        impl_label = max(impl_counts, key=impl_counts.get) if impl_counts else arm
        for ms in times_build:
            samples.add("build", impl_label, ms, docs=len(items), arm=arm)
        for ms in q_times:
            samples.add("long_query", impl_label, ms, terms=len(long_terms), arm=arm)
        for ms in e_times:
            samples.add("expand", impl_label, ms, arm=arm)
        for ms in s_times:
            samples.add("typo_search", impl_label, ms, arm=arm)
        if impl_label != expect_impl:
            rec.info(f"ARM-{arm}", f"expected impl {expect_impl!r}, observed {impl_counts}")
        return {
            "build_median": round(statistics.median(times_build), 3),
            "build_min": round(min(times_build), 3),
            "long_query_median": round(statistics.median(q_times), 3),
            "expand_median": round(statistics.median(e_times), 3) if e_times else None,
            "typo_search_median": round(statistics.median(s_times), 3),
            "old_expand_median": old_expand,
            "impl_counts": impl_counts,
            "impl_label": impl_label,
        }

    # ---- Python arm (report only, never counted for the rust gate) ---------
    orig_candidates = bm.artifact_candidates
    bm.artifact_candidates = lambda: []
    try:
        if hasattr(bm, "reset_backend"):
            bm.reset_backend()
        py5 = measure("python", items_5k, expect_impl="python")
        py10 = measure("python", items_10k, expect_impl="python", n_build=1, n_query=3)
        rec.info("PY-5K", str(py5))
        rec.info("PY-10K", str(py10))
    finally:
        bm.artifact_candidates = orig_candidates

    # ---- Rust arm ----------------------------------------------------------
    if not rust_artifact_present():
        rec.red("PERF-0", "vendor/ledger_core_rs artifact missing: rust perf gate pending")
        _finish(rec, samples, json_out)
        return 0
    if hasattr(bm, "reset_backend"):
        bm.reset_backend()
    if not bm.backend().probe():
        rec.fail("PERF-0", f"probe failed with artifact present: reason={bm.backend().reason!r}")
        _finish(rec, samples, json_out)
        return 1
    rs5 = measure("rust", items_5k, expect_impl="rust")
    rs10 = measure("rust", items_10k, expect_impl="rust", n_build=2, n_query=5)
    rec.info("RS-5K", str(rs5))
    rec.info("RS-10K", str(rs10))

    # Gate only on impl=='rust' samples (frozen §7.5: fallback samples are
    # reported separately and never count toward the target).
    rust_build_5k = samples.by("build", "rust")[:3]
    rust_q_5k = samples.by("long_query", "rust")[:5]
    rec.check(
        "PERF-1a",
        len(rust_build_5k) == 3,
        f"rust build samples={len(rust_build_5k)} (impl distribution overall: {samples.counts()})",
    )
    if len(rust_build_5k) == 3:
        med = round(statistics.median(rust_build_5k), 3)
        rec.check("PERF-1b", med < 100.0, f"5000-row build median={med} ms (<100 ms, rust samples)")
    rec.check("PERF-2a", len(rust_q_5k) == 5, f"rust long-query samples={len(rust_q_5k)}")
    if len(rust_q_5k) == 5:
        medq = round(statistics.median(rust_q_5k), 3)
        rec.check("PERF-2b", medq < 5.0, f"120-term query median={medq} ms (<5 ms, rust samples)")

    # _expand: 2x must not degrade (no O(vocab) scan)
    ex = samples.by("expand", "rust")
    # in order: first 7 are the 5000-row arm, next 7 the 10000-row arm
    if len(ex) >= 14:
        m5 = statistics.median(ex[:7])
        m10 = statistics.median(ex[7:14])
        if max(m5, m10) < 1.0:
            rec.check("PERF-3", True, f"_expand median 1x={m5:.3f}ms 2x={m10:.3f}ms (timer floor)")
        else:
            rec.check(
                "PERF-3",
                m5 < 5.0 and m10 < 5.0 and (m10 <= 2.0 * m5),
                f"_expand median 1x={m5:.3f}ms 2x={m10:.3f}ms (both <5ms, ratio<=2)",
            )
    else:
        rec.check("PERF-3", False, f"not enough expand rust samples: {len(ex)}")

    # fallback samples reported separately
    non_rust = {k: v for k, v in samples.counts().items() if k != "rust"}
    rec.info("PERF-FALLBACK", "non-rust samples (excluded from gate): " + json.dumps(non_rust))
    _finish(rec, samples, json_out)
    return 0


def _finish(rec: Recorder, samples: Samples, json_out: str | None) -> None:
    payload = {"probe": "p3_perf_gate", "rows": rec.rows, "samples": samples.rows}
    _p, fails, _red = rec.summary()
    emit_json(json_out, payload)
    if fails:
        raise SystemExit(1)


if __name__ == "__main__":
    raise SystemExit(main())
