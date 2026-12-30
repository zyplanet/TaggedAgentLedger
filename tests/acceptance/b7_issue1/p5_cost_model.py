"""Probe C4 — capacity model split by scoring backend (contract §4 C4).

Checks:
  C4-0   prerequisites (WARM_COST_MS_PER_1K_TOKENS_RUST, est_build_ms(rust=))
  C4-1   constants: python coefficient 1.2 unchanged, rust 0.25
  C4-2   exact numbers: est(1_923_227)=2308.8; est(5_622_175, rust)=1405.75;
         est(11_244_350, rust)=2811.25; est(3_846_454, rust)=961.75;
         est(3_846_454)=4616.4
  C4-3   gate arithmetic: jieba python 6747.6 > 6600 (over); rust jieba
         1405.75 / 2811.25 <= 6600; bigram 2308.8 / 4616.4 <= 6600
  C4-4   warm stats wiring: stats() carries the warm block with
         warm_cost_backend 'rust' on the rust arm and 'python' on the python
         arm, and est_global_ms == est_build_ms(tokens_global, rust=<arm>)
  C4-5   over-budget surface: python+jieba over budget -> warm_over_budget
         True + one WARNING + branch stays jieba (no auto-rollback); the same
         load under the rust arm is NOT over (model split works)

Run:  python3 tests/acceptance/b7_issue1/p5_cost_model.py [--json OUT]
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
import time
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import (  # noqa: E402
    ROOT,
    Recorder,
    artifact_present,
    emit_json,
    force_python_backend,
    force_rust_backend,
)

sys.path.insert(0, str(ROOT))


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


def _find_warm_block(stats: dict) -> dict | None:
    """Locate the warm accounting block wherever stats() nests it."""
    if not isinstance(stats, dict):
        return None
    for key in ("warm", "prewarm", "warm_stats"):
        block = stats.get(key)
        if isinstance(block, dict) and any("est_global" in str(k) or "cost_backend" in str(k) for k in block):
            return block
    # flat keys fallback: collect warm_* keys into one block
    flat = {k: v for k, v in stats.items() if isinstance(k, str) and ("warm_" in k or k == "warm_cost_backend")}
    if flat:
        return flat
    return None


def _warm_block_for(st, db_path):
    """Warm accounting block: store.stats() if it carries one, else the
    per-entry block from core.index_registry.stats() (the existing warm-stats
    surface, same keys warm_* used by tests/test_warm_budget._stats_for)."""
    block = _find_warm_block(st.stats())
    if block:
        return block
    try:
        from core.index_registry import registry as _registry
    except Exception:
        return None
    want = str(Path(db_path).resolve()).replace("\\", "/").lower()
    branch = str(getattr(st, "_branch", "") or "")
    for k, v in _registry.stats().items():
        kk = str(k).replace("\\", "/").lower()
        if want in kk and (not branch or branch in kk) and isinstance(v, dict):
            blk = _find_warm_block(v)
            if blk:
                return blk
    return None


def _warm_stat(block: dict, name: str):
    """Read a warm field by suffix (warm_est_global_ms / est_global_ms / ...)."""
    if not isinstance(block, dict):
        return None
    if name in block:
        return block[name]
    for k, v in block.items():
        if isinstance(k, str) and k.endswith(name):
            return v
    return None


def _seed(db: Path, n: int = 40) -> None:
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            for i in range(n):
                st.add(kind="fact", tags=["project:p1"], text=f"成本 模型 语料 {i} costprobe")
    finally:
        st.close()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p5_cost_model")

    from core import store as store_mod
    from core.store import LedgerStore

    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p5_"))
    est = getattr(store_mod, "est_build_ms")
    sig = inspect.signature(est)
    delivered = hasattr(store_mod, "WARM_COST_MS_PER_1K_TOKENS_RUST") and "rust" in sig.parameters
    if not delivered:
        rec.red("C4-0", "WARM_COST_MS_PER_1K_TOKENS_RUST / est_build_ms(rust=) missing (C4 not delivered)")
        _finish(rec, json_out)
        return 0

    # ---- C4-1 constants -----------------------------------------------------
    rec.check(
        "C4-1",
        abs(store_mod.WARM_COST_MS_PER_1K_TOKENS - 1.2) < 1e-12
        and abs(store_mod.WARM_COST_MS_PER_1K_TOKENS_RUST - 0.25) < 1e-12,
        f"python coeff={store_mod.WARM_COST_MS_PER_1K_TOKENS} rust coeff={store_mod.WARM_COST_MS_PER_1K_TOKENS_RUST}",
    )

    # ---- C4-2 exact numbers -------------------------------------------------
    cases = [
        (3_923_227 - 2_000_000, {}, 2308.8),  # 1_923_227 python
        (5_622_175, {"rust": True}, 1405.75),
        (11_244_350, {"rust": True}, 2811.25),
        (3_846_454, {"rust": True}, 961.75),
        (3_846_454, {}, 4616.4),
    ]
    bad = []
    for tokens, kw, want in cases:
        got = est(tokens, **kw)
        if abs(float(got) - want) > 1e-6:
            bad.append((tokens, kw, got, want))
    rec.check("C4-2", not bad, f"exact est_build_ms values: {bad or 'all 5 match'}")

    # ---- C4-3 gate arithmetic ----------------------------------------------
    budget = LedgerStore._warm_budget_ms()
    checks = [
        ("jieba python 1x", est(5_622_175), True),
        ("jieba python 2x", est(11_244_350), True),
        ("jieba rust 1x", est(5_622_175, rust=True), False),
        ("jieba rust 2x", est(11_244_350, rust=True), False),
        ("bigram python 1x", est(1_923_227), False),
        ("bigram python 2x", est(3_846_454), False),
    ]
    bad = []
    for label, value, want_over in checks:
        over = float(value) > budget
        if over != want_over:
            bad.append((label, value, over, want_over))
    rec.check("C4-3", not bad, f"budget={budget} arithmetic: {bad or 'all match (jieba python over >= 1x)'}")

    # ---- C4-4 warm stats wiring (python arm / rust arm) ---------------------
    orig_est = store_mod.est_build_ms

    def _warm_arm(arm: str, tmp: Path, rec: Recorder, check_prefix: str, est_patch=None):
        if est_patch is not None:
            store_mod.est_build_ms = est_patch
        try:
            db = tmp / f"c4_{arm}_{'patch' if est_patch else 'plain'}.db"
            _seed(db, 40)
            st = LedgerStore(db, force_branch="bigram")
            try:
                out = st.prepare(warm_wait_ms=4000, detail=True)
                stats = st.stats()
                tokens_global = int(sum(len(t) for t in st._tokens.values()))
                warm_block = _warm_block_for(st, db)
                return st, stats, tokens_global, out, warm_block
            except Exception:
                st.close()
                raise
        finally:
            store_mod.est_build_ms = orig_est

    # python arm
    restore_py, _bm = force_python_backend()
    try:
        st_py, stats_py, tok_py, _out, block_py = _warm_arm("python", tmp, rec, "C4-4a")
        try:
            block = block_py
            backend_val = _warm_stat(block, "cost_backend")
            est_val = _warm_stat(block, "est_global_ms")
            want = round(float(orig_est(tok_py)), 3)
            rec.check(
                "C4-4a",
                isinstance(block, dict) and backend_val == "python"
                and est_val is not None and abs(float(est_val) - want) < 0.01,
                f"python arm warm block: cost_backend={backend_val!r} est_global_ms={est_val} "
                f"expected={want} (tokens={tok_py}) block_keys={sorted(block) if block else None}",
            )
        finally:
            st_py.close()
    finally:
        restore_py()

    # rust arm
    rust_backend = force_rust_backend() if artifact_present() else None
    if rust_backend is None:
        rec.red("C4-4b", "Rust artifact/backend probe unavailable: rust-arm warm stats pending")
    else:
        st_rs, stats_rs, tok_rs, _out, block_rs = _warm_arm("rust", tmp, rec, "C4-4b")
        try:
            block = block_rs
            backend_val = _warm_stat(block, "cost_backend")
            est_val = _warm_stat(block, "est_global_ms")
            want = round(float(orig_est(tok_rs, rust=True)), 3)
            rec.check(
                "C4-4b",
                isinstance(block, dict) and backend_val == "rust"
                and est_val is not None and abs(float(est_val) - want) < 0.01,
                f"rust arm warm block: cost_backend={backend_val!r} est_global_ms={est_val} "
                f"expected={want} (tokens={tok_rs})",
            )
        finally:
            st_rs.close()

    # ---- C4-5 over-budget surface + no auto-rollback ------------------------
    def fake_est(tokens, *, rust=False):
        if not tokens:
            return 0.0
        return 1405.75 if rust else 6747.6  # jieba-scale: over on python, in-budget on rust

    cap = _Capture()
    root_logger = logging.getLogger()
    root_logger.addHandler(cap)
    try:
        restore_py, _ = force_python_backend()
        try:
            st_py2, stats_py2, _tok, _, block_py2 = _warm_arm("python", tmp, rec, "C4-5", est_patch=fake_est)
            try:
                block = block_py2
                over = _warm_stat(block, "over_budget")
                if over is None:
                    over = _warm_stat(block, "warm_over_budget")
                warns = [r.getMessage() for r in cap.records if "over budget" in r.getMessage().lower()]
                rec.check(
                    "C4-5a",
                    bool(over) is True and bool(warns),
                    f"python arm over budget: over_budget={over!r} warnings={len(warns)} "
                    f"first={warns[0][:120] if warns else None}",
                )
            finally:
                st_py2.close()
        finally:
            restore_py()

        # rust arm: same jieba load is inside budget (model split), no auto-rollback anyway
        if force_rust_backend() is not None:
            st_rs2, stats_rs2, _tok, _, block_rs2 = _warm_arm("rust", tmp, rec, "C4-5", est_patch=fake_est)
            try:
                block = block_rs2
                over = _warm_stat(block, "over_budget")
                if over is None:
                    over = _warm_stat(block, "warm_over_budget")
                rec.check(
                    "C4-5b",
                    over is False,
                    f"rust arm same load: over_budget={over!r} (jieba only over on the python backend)",
                )
            finally:
                st_rs2.close()
        else:
            rec.red("C4-5b", "rust arm unavailable for the over-budget split check")

        # no auto rollback: with env jieba on the python arm the branch stays jieba
        from core import retrieval

        if not retrieval.tokenizer_available():
            rec.red("C4-5c", "jieba not importable (run with system python3)")
        else:
            import os

            saved_env = os.environ.get("LEDGER_TOKENIZER_BRANCH")
            os.environ["LEDGER_TOKENIZER_BRANCH"] = "jieba"
            if hasattr(retrieval, "_CACHED_PAIR"):
                retrieval._CACHED_PAIR = None
            restore_py, _ = force_python_backend()
            try:
                store_mod.est_build_ms = fake_est
                db_rb = tmp / "c4_norevert.db"
                _seed(db_rb, 40)
                st_rb = LedgerStore(db_rb)
                try:
                    st_rb.prepare(warm_wait_ms=4000, detail=True)
                    # opening a bigram-tokenised db on the jieba branch starts the
                    # retokenize job + warm accounting asynchronously: let both settle
                    deadline = time.time() + 30.0
                    while time.time() < deadline:
                        status = st_rb.retokenize_status() if hasattr(st_rb, "retokenize_status") else None
                        if status is None or status.get("state") != "running":
                            break
                        time.sleep(0.02)
                    if hasattr(st_rb, "wait_warm"):
                        st_rb.wait_warm(30)
                    n_warn_before = len([r for r in cap.records if "over budget" in r.getMessage().lower()])
                    # a recall drives the jieba prewarm; the over-budget warning
                    # and accounting must surface on this python+jieba arm
                    res_rb = st_rb.tiered_search(
                        "成本 模型 语料", session_id="s1", project="p1", profile="u1",
                        warm_wait_ms=4000,
                    )
                    if hasattr(st_rb, "wait_warm"):
                        st_rb.wait_warm(30)
                    branch_after = getattr(st_rb, "branch", None)
                    tok_stat = st_rb.stats().get("tokenizer")
                    block = _warm_block_for(st_rb, db_rb)
                    over = _warm_stat(block, "over_budget")
                    new_warns = [
                        r.getMessage() for r in cap.records
                        if "over budget" in r.getMessage().lower()
                    ][n_warn_before:]
                    mentions = any(
                        "tokenizer_branch=jieba" in m and "no automatic rollback" in m
                        for m in new_warns
                    )
                    rec.check(
                        "C4-5c",
                        branch_after == "jieba" and tok_stat == "jieba" and bool(over) is True
                        and bool(new_warns) and mentions,
                        f"python+jieba over budget: over={over!r} new_warnings={len(new_warns)} "
                        f"mentions_jieba_no_rollback={mentions} branch stays {branch_after!r} / "
                        f"stats.tokenizer={tok_stat!r} est="
                        f"{_warm_stat(block, 'est_global_ms')!r} ev={len(res_rb.evidence)}",
                    )
                finally:
                    st_rb.close()
            finally:
                store_mod.est_build_ms = orig_est
                restore_py()
                if saved_env is None:
                    os.environ.pop("LEDGER_TOKENIZER_BRANCH", None)
                else:
                    os.environ["LEDGER_TOKENIZER_BRANCH"] = saved_env
                if hasattr(retrieval, "_CACHED_PAIR"):
                    retrieval._CACHED_PAIR = None
    finally:
        store_mod.est_build_ms = orig_est
        root_logger.removeHandler(cap)

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p5_cost_model", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
