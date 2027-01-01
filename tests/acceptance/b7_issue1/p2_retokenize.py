"""Probe C2 — branch switch / rollback as an abortable, resumable, observable job
(contract §4 C2: `LedgerStore.retokenize_branch(target) -> RetokenizeJob`).

Checks:
  C2-0   prerequisites (retokenize_branch / RETOKENIZE_CHUNK / jieba importable)
  C2-1   300-row bigram store: job state running->done, total==300,
         done_count==total, every row token_branch=='jieba' and tokens ==
         " ".join(both_tokens(text)); search then hits
  C2-2   cancel + resume: RETOKENIZE_CHUNK=20, cancel after first chunk ->
         state=='cancelled', 0<done<300, remainder still bigram; rerun ->
         done, index_fn call count == remaining rows; duplicate call while
         running returns the same job
  C2-3   rollback retokenize_branch('bigram') symmetric, labels back to bigram
  C2-4   invalid target -> ValueError; fresh store retokenize_status() is None;
         status dict shape while running; provider stats exposes 'retokenize'
  C2-5   branch-switch round: 99-row bigram db opened force_branch='jieba',
         prepare(warm_wait_ms=200, detail=True) <= 225ms, retokenize job
         state in (running, done) with total==99 (no 28s blocking)
  C2-6   df worker reuse: after the switch, a fresh jieba store prepares with
         ZERO index_fn calls (persisted tokens reused); INFO timings for
         one-off switch / steady prewarm / rollback

Run:  python3 tests/acceptance/b7_issue1/p2_retokenize.py [--json OUT]
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json  # noqa: E402

sys.path.insert(0, str(ROOT))

TEXT_FMT = "部署 脚本 日志 条目 {i} rk{i}"


def _seed(db: Path, n: int, branch: str = "bigram") -> None:
    from core.store import LedgerStore

    st = LedgerStore(db, force_branch=branch)
    try:
        with st.batch():
            for i in range(n):
                st.add(kind="fact", tags=["project:p1"], text=TEXT_FMT.format(i=i))
    finally:
        st.close()


def _rows(db: Path):
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT id, text, tokens, token_branch FROM memories ORDER BY rowid"
            ).fetchall()
        ]
    finally:
        conn.close()


def _expected_tokens(text: str, branch: str) -> str:
    from core import retrieval

    index_fn, _ = retrieval.tokenizers(branch)
    return " ".join(index_fn(text))


def _patch_tokenizers(rec: Recorder, delay_s: float = 0.0):
    """Wrap retrieval.tokenizers: slow index_fn (for cancel timing) + call counter."""
    from core import retrieval

    state = {"calls": 0}
    orig = retrieval.tokenizers

    def patched(force=None):
        index_fn, query_fn = orig(force)

        def slow_index_fn(text):
            state["calls"] += 1
            if delay_s:
                time.sleep(delay_s)
            return index_fn(text)

        return slow_index_fn, query_fn

    retrieval.tokenizers = patched

    def restore():
        retrieval.tokenizers = orig

    return state, restore


def _provider_stats(tmp: Path):
    """Try provider.stats(); fall back to the memory_stats tool payload."""
    try:
        import agent.memory_provider  # noqa: F401
    except Exception:
        return None, "agent.memory_provider not importable"
    from adapter.provider import LedgerProvider

    home = tmp / "hermes_home_profiles" / "b7i1" / "profiles" / "dev"
    home.mkdir(parents=True, exist_ok=True)
    import os

    old_db = os.environ.get("HERMES_MEMORY_DB")
    old_home = os.environ.get("HERMES_MEMORY_HOME")
    os.environ["HERMES_MEMORY_DB"] = str(tmp / "provider_ledger.db")
    os.environ["HERMES_MEMORY_HOME"] = str(home)
    try:
        p = LedgerProvider()
        p.initialize(
            "b7i1s",
            hermes_home=str(home),
            platform="cli",
            agent_context="primary",
            agent_workspace="hermes",
            cwd=str(tmp),
            resumed=False,
            message_count=0,
        )
        if callable(getattr(p, "stats", None)):
            return p.stats(), ""
        out = p.handle_tool_call("memory_stats", {})
        return json.loads(out) if isinstance(out, str) else out, ""
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        for key, old in (("HERMES_MEMORY_DB", old_db), ("HERMES_MEMORY_HOME", old_home)):
            import os as _os

            if old is None:
                _os.environ.pop(key, None)
            else:
                _os.environ[key] = old


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p2_retokenize")

    from core import retrieval
    from core import store as store_mod
    from core.store import LedgerStore

    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p2_"))
    delivered = hasattr(LedgerStore, "retokenize_branch") and hasattr(store_mod, "RETOKENIZE_CHUNK")
    if not delivered:
        rec.red("C2-0", "LedgerStore.retokenize_branch / RETOKENIZE_CHUNK missing (C2 not delivered)")
        _finish(rec, json_out)
        return 0
    if retrieval.tokenizer_available() is not True:
        rec.red("C2-0b", "jieba not importable: run with system python3 (jieba 0.42.1)")
        _finish(rec, json_out)
        return 0

    # ---- C2-1 300-row switch ------------------------------------------------
    db1 = tmp / "c2_1.db"
    _seed(db1, 300, "bigram")
    st = LedgerStore(db1, force_branch="bigram")
    try:
        t0 = time.perf_counter()
        job = st.retokenize_branch("jieba")
        rec.check(
            "C2-1a",
            job.target == "jieba" and job.total == 300 and job.state in ("running", "done")
            and 0 <= job.done_count <= job.total,
            f"job target={job.target} state={job.state} done={job.done_count} total={job.total}",
        )
        waited = job.wait(60)
        switch_ms = (time.perf_counter() - t0) * 1000.0
        rec.check(
            "C2-1b",
            waited is True and job.state == "done" and job.done_count == job.total == 300,
            f"wait={waited} state={job.state} done={job.done_count}/{job.total} "
            f"elapsed={switch_ms:.0f}ms",
        )
        rows = _rows(db1)
        wrong_branch = [r["id"] for r in rows if r["token_branch"] != "jieba"]
        bad_tokens = [
            r["id"]
            for r in rows
            if r["tokens"] != _expected_tokens(r["text"], "jieba")
        ]
        rec.check(
            "C2-1c",
            not wrong_branch and not bad_tokens,
            f"token_branch wrong={len(wrong_branch)} tokens mismatch={len(bad_tokens)} "
            f"(tokens == ' '.join(both_tokens(text)) for all 300 rows)",
        )
        res = st.tiered_search("部署 脚本 日志", session_id="s1", project="p1", profile="u1",
                               warm_wait_ms=4000)
        rec.check(
            "C2-1d",
            bool(res.evidence),
            f"search after switch: evidence={len(res.evidence)} warm_ready={res.warm_ready} "
            f"deadline_hit={res.deadline_hit}",
        )
        rec.info("C2-INFO-switch", f"one-off 300-row bigram->jieba switch = {switch_ms:.0f}ms")
    finally:
        st.close()

    # ---- C2-2 cancel + resume ----------------------------------------------
    db2 = tmp / "c2_2.db"
    _seed(db2, 300, "bigram")
    orig_chunk = store_mod.RETOKENIZE_CHUNK
    store_mod.RETOKENIZE_CHUNK = 20
    st2 = LedgerStore(db2, force_branch="bigram")
    state, restore = _patch_tokenizers(rec, delay_s=0.004)
    try:
        job2 = st2.retokenize_branch("jieba")
        same = st2.retokenize_branch("jieba")
        rec.check("C2-2a", same is job2, f"duplicate retokenize_branch while running returns same job: {same is job2}")
        # wait until at least one chunk completed
        deadline = time.time() + 20.0
        while job2.state == "running" and job2.done_count < 20 and time.time() < deadline:
            time.sleep(0.005)
        st2_status = st2.retokenize_status()
        rec.check(
            "C2-2b",
            isinstance(st2_status, dict)
            and {"target", "state", "done", "total"} <= set(st2_status)
            and st2_status.get("target") == "jieba",
            f"retokenize_status() while running = {st2_status}",
        )
        job2.cancel()
        job2.wait(30)
        rows_mid = _rows(db2)
        migrated = sum(1 for r in rows_mid if r["token_branch"] == "jieba")
        remaining = 300 - migrated
        rec.check(
            "C2-2c",
            job2.state == "cancelled" and 0 < job2.done_count < 300
            and migrated == job2.done_count and remaining > 0,
            f"after cancel: state={job2.state} done={job2.done_count} migrated={migrated} "
            f"remaining={remaining} (rows stay wholly migrated or wholly bigram)",
        )
        state["calls"] = 0
        job3 = st2.retokenize_branch("jieba")
        job3.wait(120)
        rows_end = _rows(db2)
        all_j = all(r["token_branch"] == "jieba" for r in rows_end)
        rec.check(
            "C2-2d",
            job3.state == "done" and all_j and job3.done_count == job3.total
            and state["calls"] == remaining,
            f"resume: state={job3.state} done={job3.done_count}/{job3.total} all_jieba={all_j} "
            f"index_fn calls={state['calls']} remaining={remaining} (calls == remaining rows)",
        )
    finally:
        restore()
        store_mod.RETOKENIZE_CHUNK = orig_chunk
        st2.close()

    # ---- C2-3 rollback ------------------------------------------------------
    st3 = LedgerStore(db1, force_branch="jieba")
    try:
        t0 = time.perf_counter()
        job_rb = st3.retokenize_branch("bigram")
        job_rb.wait(120)
        rollback_ms = (time.perf_counter() - t0) * 1000.0
        rows_rb = _rows(db1)
        rec.check(
            "C2-3",
            job_rb.state == "done" and all(r["token_branch"] == "bigram" for r in rows_rb),
            f"rollback: state={job_rb.state} rows bigram={sum(1 for r in rows_rb if r['token_branch']=='bigram')}/300 "
            f"elapsed={rollback_ms:.0f}ms",
        )
        # leave db1 as jieba for C2-6
        job_back = st3.retokenize_branch("jieba")
        job_back.wait(120)
    finally:
        st3.close()

    # ---- C2-4 invalid target / fresh status / provider stats ----------------
    st4 = LedgerStore(tmp / "c2_4.db", force_branch="bigram")
    try:
        try:
            st4.retokenize_branch("bogus")
            raised = False
        except ValueError:
            raised = True
        rec.check("C2-4a", raised, f"invalid target raises ValueError: {raised}")
        rec.check("C2-4b", st4.retokenize_status() is None,
                  f"fresh store retokenize_status() = {st4.retokenize_status()!r}")
    finally:
        st4.close()
    pstats, perr = _provider_stats(tmp)
    if pstats is None:
        rec.red("C2-4c", f"provider stats not reachable: {perr}")
    else:
        rec.check(
            "C2-4c",
            "retokenize" in pstats and (pstats.get("retokenize") is None or isinstance(pstats.get("retokenize"), dict)),
            f"provider stats['retokenize'] = {pstats.get('retokenize')!r}",
        )

    # ---- C2-5 branch switch round (99 rows, prepare <= 225ms) ---------------
    db5 = tmp / "c2_5.db"
    _seed(db5, 99, "bigram")
    st5 = LedgerStore(db5, force_branch="jieba")
    try:
        t0 = time.perf_counter()
        out = st5.prepare(warm_wait_ms=200, detail=True)
        prep_ms = (time.perf_counter() - t0) * 1000.0
        status = st5.retokenize_status()
        rec.check(
            "C2-5",
            prep_ms <= 225.0 and isinstance(status, dict)
            and status.get("state") in ("running", "done") and status.get("total") == 99,
            f"prepare(warm_wait_ms=200) elapsed={prep_ms:.1f}ms (<=225) detail={out} "
            f"retokenize_status={status}",
        )
        # wait for the background job so the test leaves no thread running
        deadline = time.time() + 60.0
        while time.time() < deadline:
            s_now = st5.retokenize_status()
            if s_now is None or s_now.get("state") != "running":
                break
            time.sleep(0.01)
    finally:
        st5.close()

    # ---- C2-7 entry.cancel stops the job at the next chunk boundary ---------
    # contract C2: "分支切换入口 ... `entry.cancel` 也使 job 在下一块边界停止"
    db7 = tmp / "c2_7.db"
    _seed(db7, 120, "bigram")
    orig_chunk7 = store_mod.RETOKENIZE_CHUNK
    store_mod.RETOKENIZE_CHUNK = 10
    st7 = LedgerStore(db7, force_branch="bigram")
    _state7, _restore7 = _patch_tokenizers(rec, delay_s=0.002)
    try:
        job7 = st7.retokenize_branch("jieba")
        t0 = time.time()
        while job7.state == "running" and job7.done_count < 10 and time.time() - t0 < 10.0:
            time.sleep(0.005)
        done_at_cancel = job7.done_count
        st7._entry.cancel.set()
        deadline = time.time() + 3.0
        while job7.state == "running" and time.time() < deadline:
            time.sleep(0.01)
        stopped = job7.state != "running"
        rec.check(
            "C2-7",
            stopped and job7.done_count < job7.total,
            f"entry.cancel stops the job at the next chunk boundary: "
            f"done_at_cancel={done_at_cancel} state_after={job7.state} "
            f"done_after={job7.done_count}/{job7.total} stopped={stopped}",
        )
    finally:
        _restore7()
        store_mod.RETOKENIZE_CHUNK = orig_chunk7
        st7.close()

    # ---- C2-6 df worker reuse: zero index_fn calls when tokens are current ---
    st6 = LedgerStore(db1, force_branch="jieba")
    state6, restore6 = _patch_tokenizers(rec, delay_s=0.0)
    try:
        t0 = time.perf_counter()
        st6.prepare(warm_wait_ms=4000, detail=True)
        steady_ms = (time.perf_counter() - t0) * 1000.0
        rec.check(
            "C2-6",
            state6["calls"] == 0,
            f"fresh jieba store over jieba tokens: index_fn calls={state6['calls']} (must be 0), "
            f"prepare={steady_ms:.0f}ms",
        )
        rec.info("C2-INFO-timings",
                 f"switch300={switch_ms:.0f}ms steady_prepare={steady_ms:.0f}ms "
                 f"rollback300={rollback_ms:.0f}ms df_reuse_calls={state6['calls']}")
    finally:
        restore6()
        st6.close()

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p2_retokenize", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
