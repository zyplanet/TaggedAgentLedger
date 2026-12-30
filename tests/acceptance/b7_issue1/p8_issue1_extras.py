"""Probe E — T7-ISSUE1 extras (contract §5/D + earlier rulings):

  A7-1  store build path passes the DB ``memories.tokens`` string (str) to
        ``retrieval.build_index`` / ``add_document`` for rows whose branch is
        the active one; ``state.tokens`` stays a list (list/str mixed usable);
        search results are bit-identical to a plain list-path control store
  M1    ``vendor/ledger_core_rs/SHA256SUMS`` is LF-terminated (no CR), its
        digest matches the shipped artifact, and the artifact is unchanged vs
        the verified 4199124 blob unless rebuilt (then sha must still match)
  GATE  ``tools/release_gate.py`` mounts ``tools/b7_golden_gate.py
        --skip-probes`` as a hard gate, and ``golden_gate --skip-probes`` does
        not call release_gate back (no recursion)

Baseline (T7-ISSUE1 not delivered) reports RED for all three sections.
Run:  python3 tests/acceptance/b7_issue1/p8_issue1_extras.py [--json OUT]
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json  # noqa: E402

sys.path.insert(0, str(ROOT))

VERIFIED_PYD_SHA = "5f433ee5e6c4b7b1d5353d297e10f8a4721ee604d983719a6b4fecfe88ddc949"
SEED_TEXTS = [
    "部署 脚本 日志 条目 检索 探针 rowstoreone",
    "连接池 参数 缓存 预热 策略 rowstoretwo",
    "数据库 索引 重建 延迟 rowstorethree",
]


def _seed(db: Path, n: int = 12) -> None:
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch="bigram")
    try:
        with st.batch():
            for i in range(n):
                st.add(kind="fact", tags=["project:p1", "profile:dev"],
                       text=SEED_TEXTS[i % len(SEED_TEXTS)] + f" #{i}")
    finally:
        st.close()


def _spy_build_index():
    """Wrap retrieval.build_index: record item payload types + add_document types."""
    from core import retrieval

    state = {"build_calls": 0, "item_types": [], "add_types": [], "str_items": 0,
             "list_items": 0, "nonempty_calls": 0}
    orig = retrieval.build_index

    def spy(items, *a, **kw):
        lst = list(items) if not isinstance(items, list) else items
        state["build_calls"] += 1
        if lst:
            state["nonempty_calls"] += 1
        for _doc_id, tokens in lst:
            t = type(tokens).__name__
            state["item_types"].append(t)
            if isinstance(tokens, str):
                state["str_items"] += 1
            else:
                state["list_items"] += 1
        idx = orig(lst, *a, **kw)
        orig_add = getattr(idx, "add_document", None)
        if orig_add is not None:
            def add_spy(doc_id, tokens, _orig=orig_add):
                state["add_types"].append(type(tokens).__name__)
                return _orig(doc_id, tokens)
            try:
                idx.add_document = add_spy
            except Exception:
                pass
        return idx

    retrieval.build_index = spy

    def restore():
        retrieval.build_index = orig

    return state, restore


def _evidence_sig(res):
    return [[ev.memory_id, float(ev.score).hex()] for ev in res.evidence]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p8_issue1_extras")

    from core.store import LedgerStore

    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p8_"))

    # ---- A7-1: store passes DB token strings --------------------------------
    db = tmp / "a71.db"
    _seed(db, 12)
    # control: plain list-path build over the same rows (no spy)
    ctrl = LedgerStore(db, force_branch="bigram")
    try:
        ctrl.prepare(warm_wait_ms=4000, detail=True)
        ctrl_res = ctrl.tiered_search("部署 脚本 日志 检索", session_id="s1", project="p1",
                                      profile="dev", warm_wait_ms=4000)
        ctrl_sig = _evidence_sig(ctrl_res)
    finally:
        ctrl.close()

    st = LedgerStore(db, force_branch="bigram")
    state, restore = _spy_build_index()
    try:
        out = st.prepare(warm_wait_ms=4000, detail=True)
        res = st.tiered_search("部署 脚本 日志 检索", session_id="s1", project="p1",
                               profile="dev", warm_wait_ms=4000)
        res_sig = _evidence_sig(res)
        # scope searches so scope-index builds go through the spy too
        st.tiered_search("连接池 参数", session_id="s1", project="p1", profile="dev",
                         warm_wait_ms=4000)
        tokens_types = sorted({type(v).__name__ for v in st._tokens.values()})
        payload_types = sorted(set(state["item_types"] + state["add_types"]))
        str_items = state["str_items"] + sum(1 for t in state["add_types"] if t == "str")
        list_items = state["list_items"] + sum(1 for t in state["add_types"] if t == "list")
    finally:
        restore()
        st.close()

    if str_items > 0 and list_items == 0:
        rec.ok(
            "A7-1a",
            f"store build payloads are DB token strings: build_items={sorted(set(state['item_types']))} "
            f"add_document={sorted(set(state['add_types']))} (str={str_items} list={list_items})",
        )
    elif str_items > 0 and list_items > 0:
        rec.fail(
            "A7-1a",
            f"mixed payload types on the store build path: str={str_items} list={list_items} "
            f"items={sorted(set(state['item_types']))} add={sorted(set(state['add_types']))}",
        )
    else:
        rec.red(
            "A7-1a",
            f"store still passes list payloads to build_index/add_document "
            f"(str={str_items} list={list_items}; items={sorted(set(state['item_types']))}) "
            f"— A7-1 store token-string wiring not delivered",
        )
    rec.check(
        "A7-1b",
        tokens_types == ["list"],
        f"state.tokens value types={tokens_types} (contract: keep list)",
    )
    rec.check(
        "A7-1c",
        res_sig == ctrl_sig and bool(res_sig),
        f"search results identical to list-path control: evidence={len(res_sig)} "
        f"sig_equal={res_sig == ctrl_sig}",
    )
    rec.info("A7-1d", f"prepare detail={out} build_calls={state['build_calls']} "
                      f"nonempty_calls={state['nonempty_calls']}")

    # ---- M1: SHA256SUMS LF + digest -----------------------------------------
    pyd = ROOT / "vendor" / "ledger_core_rs" / "ledger_core_rs.abi3.pyd"
    sums = ROOT / "vendor" / "ledger_core_rs" / "SHA256SUMS"
    build_py = ROOT / "tools" / "build_rust.py"
    if not sums.exists() or not pyd.exists():
        rec.red("M1-0", "vendor/ledger_core_rs artifact/SHA256SUMS missing")
    else:
        raw = sums.read_bytes()
        has_cr = b"\r" in raw
        ends_lf = raw.endswith(b"\n")
        text = raw.decode("utf-8")
        parts = text.split()
        listed = parts[0] if parts else ""
        actual = hashlib.sha256(pyd.read_bytes()).hexdigest()
        if has_cr:
            rec.red(
                "M1-1a",
                f"SHA256SUMS still CRLF (bytes={len(raw)} contains \\r) — LF fix not delivered",
            )
        else:
            rec.check("M1-1a", ends_lf and not has_cr, f"SHA256SUMS LF-terminated (bytes={len(raw)})")
        rec.check("M1-1b", listed == actual, f"SHA256SUMS value == pyd sha256 ({actual})")
        src = build_py.read_text(encoding="utf-8", errors="ignore") if build_py.exists() else ""
        lf_write = ('newline="\\n"' in src) or ("newline='\\n'" in src) or ("write_bytes" in src and "\\n" in src)
        if lf_write:
            rec.ok("M1-1c", "tools/build_rust.py writes SHA256SUMS with LF newline semantics")
        else:
            rec.red("M1-1c", "tools/build_rust.py still uses text write without LF newline (M1 not delivered)")
        rec.info(
            "M1-2",
            f"pyd sha256={actual} {'== 4199124 verified artifact' if actual == VERIFIED_PYD_SHA else '!= 4199124 verified (rebuilt; must re-run p3 gate)'}",
        )
        if actual != VERIFIED_PYD_SHA:
            rec.info("M1-2b", "artifact changed vs 4199124 — confirm p3 <100ms still holds (separate probe)")

    # ---- GATE: release_gate mounts b7_golden_gate --skip-probes -------------
    rg_path = ROOT / "tools" / "release_gate.py"
    gg_path = ROOT / "tools" / "b7_golden_gate.py"
    if not rg_path.exists() or not gg_path.exists():
        rec.red("GATE-0", "tools/release_gate.py or tools/b7_golden_gate.py missing")
    else:
        rg = rg_path.read_text(encoding="utf-8", errors="ignore")
        gg = gg_path.read_text(encoding="utf-8", errors="ignore")
        mounts = ("b7_golden_gate.py" in rg) and ("--skip-probes" in rg)
        if mounts and ("subprocess" in rg or "run(" in rg or "check_call" in rg):
            rec.ok("GATE-1a", "release_gate.py references b7_golden_gate.py --skip-probes")
        else:
            rec.red("GATE-1a", "release_gate.py has no b7_golden_gate.py --skip-probes mount (not delivered)")
        import re as _re

        no_recursion = (
            "import release_gate" not in gg
            and "from release_gate" not in gg
            and not _re.search(r"subprocess\.\w+\([^)]*release_gate", gg, _re.S)
        )
        rec.check("GATE-1b", no_recursion, "golden_gate does not call release_gate (no recursion)")
        # --skip-probes path in golden_gate really skips the probes step
        rec.check(
            "GATE-1c",
            '"--skip-probes"' in gg or "'--skip-probes'" in gg,
            "b7_golden_gate.py implements --skip-probes",
        )

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p8_issue1_extras", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
