"""T7-RUST verification probe: parity, fallback, cost — on a read-only DB copy.

Runs against a throwaway copy of the ledger (never the live file):

    python3 tools/b7_rust_verify.py [--db PATH] [--json OUT]

Checks (all against the real corpus, plus synthetic fallback paths):

* Rust vs Python parity: base index, rebuilt index, overlay layers through
  ``store.tiered_search`` (forced-Python run compared hit for hit, score repr
  for score repr, tie order included);
* ``_expand`` reference behaviour on the typo query (no vocabulary scan);
* fallback paths: missing artifact -> ``fallback-import``, ABI mismatch ->
  ``fallback-abi``, Rust error -> same-request Python recompute with
  ``fallback-error`` and the breaker after three errors;
* cost: ``retrieval.build_index`` on the full copy (median of 5), 140-term
  long query, 800-char Chinese query, typo query, Python reference timings.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import _backend, retrieval  # noqa: E402
from core.store import LedgerStore  # noqa: E402

BASE = (
    "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警，"
    "需要你帮忙看一下是不是因为连接池参数的问题。另外顺便确认一下上次说的缓存预热策略，"
    "如果每次请求都要重新建立连接，延迟肯定下不来，麻烦给一个明确的排查顺序和验证方法。"
)
QUERIES = {
    "zh30": BASE[:30],
    "zh200": (BASE * 3)[:200],
    "zh800": (BASE * 7)[:800],
    "mixed_typo": "ledger prefetch timout 每次都超时 control-pipe 掉线 websocket disconnect，"
                  "为什么 tiered_search 这么慢？",
    "ascii_only": "gateway process event loop starvation due to GIL holding pure python bm25 "
                  "scoring, prefetch timeout",
    "two_typos": "gatway ledger prefetch timout websocket",
    "punct": "？？？……！！！",
    "empty": "",
    "unseen": "zzqqxx 不存在词条 量子纠缠调度器 xxyyzz",
}
LONG_QUERY = " ".join(["gateway", "process", "event", "loop", "starvation", "prefetch",
                       "timeout", "ledger", "websocket", "disconnect"] * 14)  # 140 terms


def same(a, b):
    if len(a) != len(b):
        return f"len {len(a)} != {len(b)}"
    for (ia, sa), (ib, sb) in zip(a, b):
        if ia != ib or repr(sa) != repr(sb):
            return f"{ia}:{sa!r} != {ib}:{sb!r}"
    return ""


def copy_db(src_path: str, work: str) -> str:
    dst_path = os.path.join(work, "copy.db")
    src = sqlite3.connect(f"file:{src_path.replace(os.sep, '/')}?mode=ro", uri=True)
    dst = sqlite3.connect(dst_path)
    src.backup(dst)
    src.close()
    dst.close()
    return dst_path


def timed_median(fn, n=5):
    samples = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return round(statistics.median(samples), 2), [round(x, 1) for x in samples]


def main() -> int:
    ap = argparse.ArgumentParser()
    default_db = os.path.join(os.environ.get("LOCALAPPDATA", ""), "hermes-memory", "ledger.db")
    ap.add_argument("--db", default=default_db)
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    work = tempfile.mkdtemp(prefix="b7verify_")
    db = copy_db(args.db, work)
    out: dict = {}
    _backend.reset_backend()
    backend = _backend.backend()
    out["probe_ok"] = backend.probe()
    out["probe_reason"] = backend.reason
    out["artifact"] = str(_backend.artifact_candidates())

    # ---- cost first, before any store/index is alive (memory pressure from
    # the store's own indexes and token lists would skew the timings) ----------
    conn = sqlite3.connect(db)
    item_rows = conn.execute(
        "SELECT id, tokens FROM memories WHERE tokens IS NOT NULL AND tokens != ''"
    ).fetchall()
    conn.close()
    items = [(mid, tokstr.split()) for mid, tokstr in item_rows]
    out["rows"] = len(items)
    out["tokens"] = sum(len(t) for _, t in items)
    if backend.available:
        t0 = time.perf_counter()
        index = retrieval.build_index(items, force_branch="bigram")
        out["build_once_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        out["build_index_type"] = type(index).__name__
        build_median, build_samples = timed_median(
            lambda: retrieval.build_index(items, force_branch="bigram"), 5
        )
        out["build_index_ms_median"] = build_median
        out["build_index_ms_samples"] = build_samples
        qcost = {}
        for name, q in (("long_140", LONG_QUERY), ("zh800", QUERIES["zh800"]),
                        ("mixed_typo", QUERIES["mixed_typo"])):
            rust_median, _ = timed_median(
                lambda q=q: retrieval.search_traced(index, q, top_k=10), 7
            )
            qcost[name] = {"rust_ms": rust_median}
        out["query_ms"] = qcost
        del index

    store = LedgerStore(db, force_branch="bigram")
    t0 = time.perf_counter()
    store.tiered_search(BASE[:30], session_id="s", project="p", profile="default")
    out["first_tiered_search_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    state = store._entry.current
    tokens = state.tokens
    items = [(mid, tokens[mid]) for mid in state.row_order if mid in tokens]
    out["rows"] = len(items)
    out["tokens"] = sum(len(t) for _, t in items)
    out["base_index_type"] = type(store._index).__name__
    out["base_kernel"] = getattr(store._index, "_rs_kernel", None) is not None

    # ---- parity: store tiered_search, Rust vs forced Python -------------------
    def tiered(q):
        r = store.tiered_search(q, session_id="s", project="p", profile="default")
        return [(e.memory_id, repr(e.score)) for e in r.evidence], r.impl

    parity = {}
    for name in ("zh30", "zh200", "mixed_typo", "ascii_only"):
        rust_hits, rust_impl = tiered(QUERIES[name])
        backend._tripped = True
        try:
            py_hits, py_impl = tiered(QUERIES[name])
        finally:
            backend._tripped = False
        parity[name] = {"impl": rust_impl, "forced_python_impl": py_impl,
                        "equal": rust_hits == py_hits, "n": len(rust_hits)}
    out["tiered_parity"] = parity

    # after a local write (overlay layers + scored views)
    store.add(kind="fact", tags=["project:p"], text="新增 部署 脚本 日志 超时 排查 ledger prefetch")
    rust_hits, rust_impl = tiered(QUERIES["zh200"])
    backend._tripped = True
    try:
        py_hits, py_impl = tiered(QUERIES["zh200"])
    finally:
        backend._tripped = False
    out["overlay_parity"] = {"impl": rust_impl, "equal": rust_hits == py_hits,
                             "n": len(rust_hits), "index_type": type(store._index).__name__}

    # ---- cost already measured above; here only the Python reference ---------

    # ---- parity: index level over every query ---------------------------------
    index = retrieval.build_index(items, force_branch="bigram")
    out["build_index_type"] = type(index).__name__
    py_index = retrieval._build_python_index(
        [(m, list(t)) for m, t in items], retrieval.b4a_tok.tokenize,
        retrieval.tokenizers("bigram")[1],
    )
    failures = []
    for name, q in QUERIES.items():
        a = py_index._python_search(q, 50)
        c, impl = retrieval.search_traced(index, q, top_k=50)
        why = same(a, c)
        if why or impl != "rust":
            failures.append([name, impl, why])
    a = py_index._python_search(LONG_QUERY, 50)
    c, impl = retrieval.search_traced(index, LONG_QUERY, top_k=50)
    why = same(a, c)
    if why or impl != "rust":
        failures.append(["long_140", impl, why])
    out["index_parity_failures"] = len(failures)
    out["index_parity_detail"] = failures[:5]
    for name, q in (("long_140", LONG_QUERY), ("zh800", QUERIES["zh800"]),
                    ("mixed_typo", QUERIES["mixed_typo"])):
        py_median, _ = timed_median(lambda q=q: py_index._python_search(q, 10), 3)
        qcost[name]["python_ms"] = py_median
    out["query_ms"] = qcost
    q_terms = [py_index.normalize(t) for t in py_index.query_fn(QUERIES["mixed_typo"])]
    dedup = list(dict.fromkeys(q_terms))
    out["python_expand_ms"] = timed_median(lambda: py_index._expand(dedup), 5)[0]
    out["rust_expand_ms"] = timed_median(
        lambda: index._rs_kernel.expand_terms(dedup), 5
    )[0]

    # ---- fallback paths ---------------------------------------------------------
    saved_dir = _backend._VENDOR_DIR
    try:
        _backend._VENDOR_DIR = Path(work) / "missing"
        b = _backend.reset_backend()
        b.probe()
        fb_index = retrieval.build_index(items, force_branch="bigram")
        hits, impl = retrieval.search_traced(fb_index, QUERIES["zh30"], top_k=10)
        out["fallback_import"] = {
            "reason": b.reason,
            "index_type": type(fb_index).__name__,
            "impl": impl,
            "matches_rust": [(m, repr(s)) for m, s in hits]
            == [(m, repr(s)) for m, s in py_index._python_search(QUERIES["zh30"], 10)],
        }
    finally:
        _backend._VENDOR_DIR = saved_dir

    saved_tag = _backend.ABI_TAG
    try:
        _backend.ABI_TAG = "ledger_core_rs/abi3-py311/999"
        b = _backend.reset_backend()
        b.probe()
        out["fallback_abi"] = {"reason": b.reason, "probe_ok": b.available}
    finally:
        _backend.ABI_TAG = saved_tag

    _backend.reset_backend()
    backend = _backend.backend()
    backend.probe()
    idx2 = retrieval.build_index(items[:400], force_branch="bigram")
    ref2 = retrieval._build_python_index(
        [(m, list(t)) for m, t in items[:400]], retrieval.b4a_tok.tokenize,
        retrieval.tokenizers("bigram")[1],
    )
    real_kernel = idx2._rs_kernel

    class _Boom:
        def search(self, q_terms, top_k):
            raise RuntimeError("probe boom")

    idx2._rs_kernel = _Boom()
    err_impls = []
    err_equal = True
    for _ in range(_backend.BREAKER_THRESHOLD):
        hits, impl = retrieval.search_traced(idx2, QUERIES["zh30"], top_k=10)
        err_impls.append(impl)
        err_equal = err_equal and same(hits, ref2._python_search(QUERIES["zh30"], 10)) == ""
    hits, impl_after = retrieval.search_traced(idx2, QUERIES["zh30"], top_k=10)
    out["fallback_error"] = {
        "impls": err_impls + [impl_after],
        "all_three_equal_python": err_equal,
        "breaker_latched": backend.available is False,
        "reason": backend.reason,
    }
    _backend.reset_backend()
    backend = _backend.backend()
    backend.probe()
    idx2._rs_kernel = real_kernel
    out["after_reset_impl"] = retrieval.search_traced(idx2, QUERIES["zh30"], top_k=10)[1]

    store.close()
    text = json.dumps(out, ensure_ascii=False, indent=1)
    print(text)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
