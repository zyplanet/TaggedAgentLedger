"""Release gate: adversarial input matrix + concurrency/heartbeat + 2x-size benchmark.

Runs offline against *copies* of the live ledger (or --db) — never the live file,
gateway tokenizer branch (bigram).

Usage:
    python3 tools/release_gate.py [--db PATH] [--json OUT] [--strict-2x]

Two profiles:
  HARD (always exit-blocking, measured on the 1x copy):
    - adversarial matrix: 22 inputs, no exception, no deadline_hit, used_len<=800,
      clean<=500ms, search<=3000ms, prewarm completes
    - warm 8k tiered p95 <= 3000ms
    - 8k search with 20 concurrent adds: hard = max<=500ms + _conn_lock wait p95<=150ms;
      median / p95 are BENCH (the end-to-end median swings 0.4..70ms depending on how many
      of the 20 adds land inside the non-interruptible vendor index.search call: ~0.75s @5.4k rows)
    - event-loop heartbeat max gap <= 1000ms
  BENCH (recorded; service/Rust work closes the TARGETs; --strict-2x makes the
  2x bench numbers exit-blocking too):
    - 2x rows (duplicate of the source db): two-phase prewarm (t_global from
      registry stats index_ready, t_all from wait_warm), warm 8k tiered p50/p95,
      single vendor index.search call, concurrent-add quantiles, heartbeat
    - contract 2 capacity model: prewarm cost is priced in tokens
      (est_build_ms = ceil(tokens/1000) * WARM_COST_MS_PER_1K_TOKENS); the 2x
      prewarm target is prewarm_2x_global_within_est (hard when in capacity;
      TARGET-OPEN reason=over_capacity + first-search behavior bound otherwise)
    - TARGETs: 2x warm 8k p95 <1500ms; single vendor call <30ms (Rust gate);
      V5 monitoring trigger = vendor call >300ms or heartbeat >500ms

History: issues/2026-12-26_prefetch-followup-audit.md,
         issues/2026-12-27_ledger-service-decoupling.md
"""

from __future__ import annotations

import argparse
import json
import os
import http.client
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.index_registry import registry as index_registry  # noqa: E402
from core.query_clean import clean_prefetch_query  # noqa: E402
from core.store import ENTRY_GLOBAL_RESERVE_MS, LedgerStore  # noqa: E402
from core.taxonomy import normalize_tag  # noqa: E402

# ---- HARD gates (1x) ------------------------------------------------------
MAX_USED_LEN = 800
MAX_CLEAN_MS = 500.0
MAX_MATRIX_SEARCH_MS = 3000.0
WARM_TIERED_8K_P95_MAX_MS = 3000.0
ADD_MEDIAN_MAX_MS = 5.0
ADD_MAX_MAX_MS = 500.0        # ruling: p95 recorded-only, max<=500 is the hard gate
HEARTBEAT_MAX_MS = 1000.0     # scaled-down watchdog gate
LOCK_WAIT_P95_MAX_MS = 150.0  # _conn_lock acquire wait p95 (1x 61ms, 2x 123ms measured)

# ---- TARGETs (tracked; not exit-blocking unless --strict-2x) --------------
TARGET_WARM_TIERED_8K_P95_MS = 1500.0     # service/Rust after
TARGET_SINGLE_VENDOR_CALL_MS = 30.0       # Rust gate
TARGET_LOCK_WAIT_P95_MS = 50.0            # optimisation target
V5_VENDOR_TRIGGER_MS = 300.0
V5_HEARTBEAT_TRIGGER_MS = 500.0

BASE = (
    "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警，"
    "需要你帮忙看一下是不是因为连接池参数的问题。另外顺便确认一下上次说的缓存预热策略，"
    "如果每次请求都要重新建立连接，延迟肯定下不来，麻烦给一个明确的排查顺序和验证方法。"
)


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def _copy_db(src, dst, double=False):
    for suf in ("", "-wal", "-shm"):
        if os.path.exists(dst + suf):
            os.remove(dst + suf)
    s = sqlite3.connect(f"file:{src.replace(os.sep, '/')}?mode=ro", uri=True)
    d = sqlite3.connect(dst)
    s.backup(d); s.close()
    if double:
        cols = [r[1] for r in d.execute("PRAGMA table_info(memories)")]
        sel = ", ".join(("id||'x'" if c == "id" else c) for c in cols)
        d.execute(f"INSERT INTO memories ({', '.join(cols)}) SELECT {sel} FROM memories")
        d.commit()
    n = d.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
    d.close()
    return int(n)


def _scope_pick(db):
    c = sqlite3.connect(f"file:{db.replace(os.sep, '/')}?mode=ro", uri=True)
    sess = proj = None
    for (tags,) in c.execute("SELECT tags FROM memories WHERE superseded_by IS NULL"):
        for t in (tags or "").split():
            if not sess and t.startswith("session:"):
                sess = t.split(":", 1)[1]
            if not proj and t.startswith("project:"):
                proj = t.split(":", 1)[1]
        if sess and proj:
            break
    c.close()
    if not sess or not proj:
        raise SystemExit("release_gate: no session/project tags in db")
    return normalize_tag(sess), proj


def adversarial_inputs():
    many_roles = "\n".join(
        (f"User: 第{i}轮问题 {BASE[:40]}" if i % 2 == 0 else f"Assistant: 第{i}轮回答 {BASE[:40]}")
        for i in range(2000)
    )
    return {
        "empty": "", "space": "   ", "one_char": "汉", "punct": "？！……，。：；",
        "zh799": (BASE * 10)[:799], "zh800": (BASE * 10)[:800], "zh801": (BASE * 10)[:801],
        "zh2000": (BASE * 20)[:2000], "zh8000": (BASE * 100)[:8000], "zh16000": (BASE * 200)[:16000],
        "zh65536": (BASE * 700)[:65536], "zh131072": (BASE * 1400)[:131072],
        "ascii_only": "gateway process event loop starvation due to GIL holding bm25 scoring " * 40,
        "mixed_typo": "ledger prefetch timout 每次都超时 control-pipe 掉线 websocket disconnect " * 60,
        "unknown_words": " ".join(f"zzqx{i}yyx{i}" for i in range(300)),
        "code_block_50k": BASE[:300] + "\n```python\n" + ("print('x')\n" * 4000) + "```\n" + BASE[:300],
        "transcript_2000": many_roles,
        "unbroken_token_16k": "汉" * 16000, "newlines_10k": "\n" * 10000,
        "emoji_zwj": "👨‍👩‍👧‍👦🚀✨👍" * 2000,
        "nulls_ctrl": ("a\x00b\x01c\x07" * 1000),
        "html_script": "<script>alert(1)</script>" * 500,
    }


def _registry_stat(store):
    """This store's registry entry stats (empty dict when unavailable)."""
    try:
        key = index_registry.display_key(store._entry.key)
        return index_registry.stats().get(key, {}) or {}
    except Exception:
        return {}


def _heartbeat_probe():
    gaps = []
    stop = threading.Event()

    def run():
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.005)
            now = time.perf_counter(); gaps.append(now - last); last = now

    th = threading.Thread(target=run, daemon=True)
    return th, stop, gaps


def _concurrent_add_run(store, q8k, sid, proj, n=20):
    """Run an 8k tiered_search while 20 adds + heartbeat observe the process."""
    hb, stop, gaps = _heartbeat_probe(); hb.start()
    srch = {}

    def search():
        t0 = time.perf_counter()
        r = store.tiered_search(q8k, session_id=sid, project=proj, profile="default", deadline_ms=4000)
        srch.update({"ms": round((time.perf_counter() - t0) * 1000, 1), "deadline_hit": bool(r.deadline_hit)})

    th = threading.Thread(target=search); th.start(); time.sleep(0.02)
    adds, waits = [], []
    for i in range(n):
        t0 = time.perf_counter(); store._conn_lock.acquire(timeout=5); t1 = time.perf_counter(); store._conn_lock.release()
        waits.append(round((t1 - t0) * 1000, 2))
        store.add(kind="fact", tags=[f"session:{sid}", f"project:{proj}", "profile:default"],
                  text=f"release-gate add {i} 连接池 超时报警", source="turn", session_id=sid)
        adds.append(round((time.perf_counter() - t1) * 1000, 2))
    th.join(); stop.set(); hb.join()
    return {"search": srch, "adds": {"median": pct(adds, 0.5), "p95": pct(adds, 0.95), "max": max(adds)},
            "lock_wait_ms": {"p95": pct(waits, 0.95), "max": max(waits)},
            "heartbeat_max_gap_ms": round(max(gaps) * 1000, 1) if gaps else 0.0}


def _service_mode_probe(work, db_src, sid, proj, q8k):
    """INFO item (contract 3 §6.10): one service-transport pass on a fresh 1x
    copy: spawn `python -m service run`, initialize via the thin client, time
    10 tools.list IPC calls and 3 warm 8k prefetch RPCs. Never blocks the gate:
    any failure is recorded in the info dict instead of raising."""
    out: dict = {"ok": False}
    p = str(work / "gate_svc.db")
    out["rows"] = _copy_db(db_src, p)
    state = work / "svc_state"
    agent_dir = os.environ.get("HERMES_AGENT_DIR") or str(
        Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "hermes-agent"
    )
    env = {**os.environ, "HERMES_MEMORY_DB": p}
    env["PYTHONPATH"] = os.pathsep.join(
        [x for x in (env.get("PYTHONPATH"), agent_dir) if x]
    )  # the service process imports agent.memory_provider like the tests do
    # production gateway interpreter (venv python, no jieba -> bigram) and an
    # explicit branch pin so the probe cannot silently measure the jieba branch
    venv_py = os.environ.get("LEDGER_GATE_SERVICE_PYTHON") or shutil.which("python") or sys.executable
    env["LEDGER_TOKENIZER_BRANCH"] = "bigram"
    proc = subprocess.Popen(
        [venv_py, "-m", "service", "run", "--port", "0", "--state-dir", str(state)],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        sj = state / "service.json"
        deadline = time.time() + 30
        while time.time() < deadline and not sj.is_file():
            time.sleep(0.05)
        from adapter.service_client import ServiceClient

        def _health() -> dict:
            conn = http.client.HTTPConnection(
                "127.0.0.1", int(json.loads(sj.read_text(encoding="utf-8"))["port"]), timeout=5
            )
            try:
                conn.request("GET", "/v1/health")
                return (json.loads(conn.getresponse().read().decode("utf-8") or "{}").get("result") or {})
            finally:
                conn.close()

        client = ServiceClient(json_path=sj)
        hp = _health()
        branch = str(hp.get("tokenizer_branch") or "unknown")
        out["tokenizer_branch"] = branch
        out["branch_mismatch"] = branch != "bigram"
        out["service_python"] = venv_py
        t0 = time.perf_counter()
        res = client.call("instance.initialize", params={"session_id": sid, "project": proj, "profile": "default"},
                          timeout=10.0)
        inst = str(res.get("instance_id") or "")
        out["init_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        ipc = []
        for _ in range(10):
            t0 = time.perf_counter()
            client.call("tools.list", inst, {}, timeout=5.0)
            ipc.append(round((time.perf_counter() - t0) * 1000, 2))
        # one untimed warm-up (cold global/scope build may take up to ~7s)
        client.call_degraded("prefetch", inst, {"query": q8k + " warmup", "session_id": sid,
                                                "budget_ms": 7600}, timeout=20.0, default=None)
        warm, hits, counts, lens = [], [], [], []
        for i in range(3):
            t0 = time.perf_counter()
            # distinct query text per round: exact repeats are deduped to count 0
            r = client.call("prefetch", inst, {"query": f"{q8k} round{i}", "session_id": sid,
                                               "budget_ms": 7600}, timeout=7.6)
            warm.append(round((time.perf_counter() - t0) * 1000, 1))
            hits.append(bool(r.get("deadline_hit")))
            counts.append(int(r.get("count") or 0))
            lens.append(len(str(r.get("text") or "")))
        out.update({"ok": True, "ipc_p50_ms": pct(ipc, 0.5), "ipc_p95_ms": pct(ipc, 0.95),
                    "warm_8k_prefetch_ms": warm, "deadline_hits": hits, "counts": counts,
                    "text_lens": lens})
        client.call_degraded("instance.shutdown", inst, {}, timeout=2.0)
    except Exception as exc:  # INFO item only: never fail the gate here
        out["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return out


def run(db_src, strict_2x=False, transport="inproc"):
    work = Path(tempfile.mkdtemp(prefix="ledger_release_gate_"))
    res_work = str(work)
    res = {"hard_fail": [], "hard": [], "targets": [], "info": {"workdir": res_work}}

    def hard(name, ok, detail):
        res["hard"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            res["hard_fail"].append(name)

    def bench(name, detail, target_ok=None, strict=False):
        rec = {"name": name, "detail": detail}
        if target_ok is not None:
            rec["target_ok"] = bool(target_ok)
        res["targets"].append(rec)
        if strict and target_ok is not None and not target_ok:
            res["hard"].append({"name": "strict2x:" + name, "ok": False, "detail": detail})
            res["hard_fail"].append("strict2x:" + name)

    sid, proj = _scope_pick(db_src)
    scopes = [([normalize_tag(f"session:{sid}")], None), ([normalize_tag(f"project:{proj}")], None), (["profile:default"], None)]
    q8k, q30 = (BASE * 100)[:8000], BASE[:30]

    # ---------------- 1x: matrix + hard gates ------------------------------
    p1 = str(work / "gate_1x.db")
    rows1 = _copy_db(db_src, p1)
    s = LedgerStore(p1, force_branch="bigram")
    t0 = time.perf_counter(); s.start_prewarm(scopes=scopes); ok1 = s.wait_warm(120); prewarm_1x = round((time.perf_counter() - t0) * 1000, 1)
    res["info"].update({"rows_1x": rows1, "prewarm_1x_ms": prewarm_1x, "prewarm_1x_ok": ok1})
    hard("prewarm_1x_completes", bool(ok1), f"{prewarm_1x} ms")
    s.tiered_search("预热", session_id=sid, project=proj, profile="default", deadline_ms=0)

    matrix = []
    for name, q in adversarial_inputs().items():
        t0 = time.perf_counter()
        try:
            c = clean_prefetch_query(q)
            clean_ms = (time.perf_counter() - t0) * 1000
            t1 = time.perf_counter()
            r = s.tiered_search(c.text, session_id=sid, project=proj, profile="default",
                                deadline_ms=4000, warm_wait_ms=5000) if c.text else None
            search_ms = (time.perf_counter() - t1) * 1000 if r is not None else 0.0
            rec = {"input": name, "raw_len": len(q), "used_len": c.used_len, "flags": list(c.flags),
                   "clean_ms": round(clean_ms, 1), "search_ms": round(search_ms, 1),
                   "deadline_hit": bool(getattr(r, "deadline_hit", False)) if r is not None else None}
            if c.used_len > MAX_USED_LEN:
                hard(f"matrix:{name}:used_len", False, f"{c.used_len} > {MAX_USED_LEN}")
            if r is not None and r.deadline_hit:
                hard(f"matrix:{name}:deadline_hit", False, "deadline_hit True")
            if clean_ms > MAX_CLEAN_MS:
                hard(f"matrix:{name}:clean_ms", False, f"{clean_ms:.0f} > {MAX_CLEAN_MS}")
            if search_ms > MAX_MATRIX_SEARCH_MS:
                hard(f"matrix:{name}:search_ms", False, f"{search_ms:.0f} > {MAX_MATRIX_SEARCH_MS}")
        except Exception as exc:  # noqa: BLE001
            rec = {"input": name, "raw_len": len(q), "error": f"{type(exc).__name__}: {exc}"}
            hard(f"matrix:{name}:exception", False, rec["error"])
        matrix.append(rec)
    res["matrix"] = matrix
    hard("matrix_22_inputs_clean", not any("error" in m for m in matrix)
         and all(m.get("deadline_hit") in (None, False) for m in matrix), f"{len(matrix)} inputs")

    warm1 = []
    for _ in range(7):
        t0 = time.perf_counter()
        s.tiered_search(q8k, session_id=sid, project=proj, profile="default", deadline_ms=4000)
        warm1.append(round((time.perf_counter() - t0) * 1000, 1))
    p95_1x = pct(warm1, 0.95)
    res["info"]["tiered_8k_warm_1x_ms"] = {"runs": warm1, "p50": pct(warm1, 0.5), "p95": p95_1x, "max": max(warm1)}
    hard("warm_8k_tiered_p95_1x", p95_1x <= WARM_TIERED_8K_P95_MAX_MS, f"p95 {p95_1x} ms <= {WARM_TIERED_8K_P95_MAX_MS}")

    c1 = _concurrent_add_run(s, q8k, sid, proj)
    res["info"]["concurrent_1x"] = c1
    # median is BENCH at current size: the end-to-end add latency is dominated by the
    # non-interruptible vendor index.search call (~0.7s at 5.4k rows), so how many of the
    # 20 adds land inside that window (not a lock property) swings the median 0.4ms..60ms.
    bench("bench:concurrent_add_median_1x", f"median {c1['adds']['median']} p95 {c1['adds']['p95']} max {c1['adds']['max']} ms",
          target_ok=c1["adds"]["median"] <= ADD_MEDIAN_MAX_MS)
    hard("concurrent_add_max_1x", c1["adds"]["max"] <= ADD_MAX_MAX_MS, f"{c1['adds']['max']} ms <= {ADD_MAX_MAX_MS}")
    hard("heartbeat_max_gap_1x", c1["heartbeat_max_gap_ms"] <= HEARTBEAT_MAX_MS, f"{c1['heartbeat_max_gap_ms']} ms <= {HEARTBEAT_MAX_MS}")
    hard("lock_wait_p95_1x", c1["lock_wait_ms"]["p95"] <= LOCK_WAIT_P95_MAX_MS,
         f"p95 {c1['lock_wait_ms']['p95']} ms <= {LOCK_WAIT_P95_MAX_MS} (max {c1['lock_wait_ms']['max']})")
    bench("bench:lock_wait_p95_target", f"p95 {c1['lock_wait_ms']['p95']} ms (target <={TARGET_LOCK_WAIT_P95_MS})",
          target_ok=c1["lock_wait_ms"]["p95"] <= TARGET_LOCK_WAIT_P95_MS)
    i1 = s._index
    t0 = time.perf_counter(); i1.search(q8k, top_k=len(i1)); v1 = round((time.perf_counter() - t0) * 1000, 1)
    res["info"]["single_vendor_call_1x_ms"] = v1
    bench("bench:single_vendor_call_1x", f"{v1} ms (V5 trigger >{V5_VENDOR_TRIGGER_MS})",
          target_ok=v1 <= V5_VENDOR_TRIGGER_MS)

    # INFO bench (batch4 contract 1): long-doc overlay publish cost. Per-publish
    # work is O(|touched|) on the layer chain, not O(overlay size); recorded only,
    # no hard gate. 100 x 8k raw_turn writes first, then 10 timed single adds.
    long_text = (BASE * 100)[:8000]
    long_tags = [f"session:{sid}", f"project:{proj}", "profile:default"]
    for i in range(100):
        s.add(kind="raw_turn", tags=long_tags, text=long_text, source="turn", session_id=sid)
    pub_ms = []
    for i in range(10):
        t0 = time.perf_counter()
        s.add(kind="raw_turn", tags=long_tags, text=long_text, source="turn", session_id=sid)
        pub_ms.append(round((time.perf_counter() - t0) * 1000, 1))
    res["info"]["overlay_long_add_publish_ms"] = {
        "adds": pub_ms, "p50": pct(pub_ms, 0.5), "p95": pct(pub_ms, 0.95), "max": max(pub_ms),
        "warm_overlay_writes": 100,
    }
    bench("bench:overlay_long_add_publish",
          f"p50 {pct(pub_ms, 0.5)} p95 {pct(pub_ms, 0.95)} max {max(pub_ms)} ms over 10 x 8k raw_turn adds "
          f"(after 100 warm-up writes; per-add includes tokenize+insert+publish)")
    s.close()

    # ---------------- 2x: benchmark (recorded; targets tracked) ------------
    p2 = str(work / "gate_2x.db")
    rows2 = _copy_db(db_src, p2, double=True)
    res["info"]["rows_2x"] = rows2
    s2 = LedgerStore(p2, force_branch="bigram")
    # contract 2: two-phase prewarm - t_global (registry index_ready) vs t_all
    t0 = time.perf_counter()
    s2.start_prewarm(scopes=scopes)
    t_global = None
    while time.perf_counter() - t0 < 300.0:
        if _registry_stat(s2).get("index_ready"):
            t_global = round((time.perf_counter() - t0) * 1000, 1)
            break
        time.sleep(0.005)
    ok2 = s2.wait_warm(300)
    prewarm_2x = round((time.perf_counter() - t0) * 1000, 1)
    st2 = _registry_stat(s2)
    over2 = bool(st2.get("warm_over_budget"))
    est_global_2x = float(st2.get("warm_est_global_ms") or 0.0)
    est_scopes_2x = float(st2.get("warm_est_scopes_ms") or 0.0)
    # same formula/inputs as the store: min(warm_wait, entry - reserve), env-aware
    budget_2x = LedgerStore._warm_budget_ms()
    t_scopes = None if t_global is None else round(max(0.0, prewarm_2x - t_global), 1)
    res["info"].update({
        "prewarm_2x_ms": prewarm_2x, "prewarm_2x_ok": ok2,
        "prewarm_2x_global_ms": t_global, "prewarm_2x_scopes_ms": t_scopes,
        "prewarm_2x_warm_over_budget": over2,
        "est_global_ms": est_global_2x, "est_scopes_ms": est_scopes_2x,
        "warm_budget_ms": budget_2x,
        "warm_scope_order_2x": st2.get("warm_scope_order"),
    })
    bench("bench:prewarm_2x_over_budget",
          json.dumps({"prep_over_budget": over2, "est_global_ms": est_global_2x,
                      "est_scopes_ms": est_scopes_2x, "budget_ms": budget_2x}))
    if over2:
        bench("bench:prewarm_2x_global_within_est",
              f"TARGET-OPEN reason=over_capacity (t_global {t_global} ms; est_global "
              f"{est_global_2x} ms > budget {budget_2x:.0f} ms)")
        # behavior bound when over capacity: a first search issued while the
        # background build runs returns within budget + 20ms; then self-heals.
        p2b = str(work / "gate_2x_behavior.db")
        _copy_db(p2, p2b)
        s2b = LedgerStore(p2b, force_branch="bigram")
        try:
            s2b.start_prewarm(scopes=scopes)
            tb = time.perf_counter()
            rb = s2b.tiered_search(q8k, session_id=sid, project=proj, profile="default",
                                   deadline_ms=4000, entry_budget_ms=budget_2x)
            dur_b = round((time.perf_counter() - tb) * 1000, 1)
            healed = bool(s2b.wait_warm(300))
            res["info"]["prewarm_2x_over_budget_first_search"] = {
                "duration_ms": dur_b, "deadline_hit": bool(rb.deadline_hit), "healed": healed,
            }
            # ceiling = budget + scoring reserve (store's documented nominal
            # call ceiling) + 20ms prepare slice overshoot; the degraded
            # global scoring contains one non-preemptible vendor call.
            probe_bound = budget_2x + ENTRY_GLOBAL_RESERVE_MS + 20.0
            hard("prewarm_2x_over_budget_search_bound", dur_b <= probe_bound,
                 f"first search {dur_b} ms <= budget {budget_2x:.0f} + reserve "
                 f"{ENTRY_GLOBAL_RESERVE_MS:.0f} + 20 ms = {probe_bound:.0f} ms "
                 f"(deadline_hit={bool(rb.deadline_hit)}, healed={healed})")
        finally:
            s2b.close()
    else:
        hard("prewarm_2x_global_within_est",
             t_global is not None and t_global <= budget_2x,
             f"t_global {t_global} ms <= budget {budget_2x:.0f} ms (est_global {est_global_2x} ms)")
    bench("bench:prewarm_2x_scopes",
          f"{t_scopes} ms (t_all {prewarm_2x} - t_global {t_global}; best-effort, no target)")

    warm2 = []
    for _ in range(7):
        t0 = time.perf_counter()
        s2.tiered_search(q8k, session_id=sid, project=proj, profile="default", deadline_ms=4000)
        warm2.append(round((time.perf_counter() - t0) * 1000, 1))
    p50_2, p95_2 = pct(warm2, 0.5), pct(warm2, 0.95)
    res["info"]["tiered_8k_warm_2x_ms"] = {"runs": warm2, "p50": p50_2, "p95": p95_2, "max": max(warm2)}
    bench("bench:warm_8k_tiered_p95_2x", f"p50 {p50_2} p95 {p95_2} max {max(warm2)} ms",
          target_ok=p95_2 <= TARGET_WARM_TIERED_8K_P95_MS, strict=strict_2x)

    idx = s2._index
    t0 = time.perf_counter(); idx.search(q8k, top_k=len(idx)); vendor_ms = round((time.perf_counter() - t0) * 1000, 1)
    res["info"]["single_vendor_call_2x_ms"] = vendor_ms
    bench("bench:single_vendor_call_2x", f"{vendor_ms} ms (V5 trigger >{V5_VENDOR_TRIGGER_MS})",
          target_ok=vendor_ms <= TARGET_SINGLE_VENDOR_CALL_MS, strict=strict_2x)
    c2 = _concurrent_add_run(s2, q8k, sid, proj)
    res["info"]["concurrent_2x"] = c2
    bench("bench:concurrent_add_2x", json.dumps(c2["adds"]) + f" heartbeat {c2['heartbeat_max_gap_ms']}ms", strict=strict_2x,
          target_ok=(c2["adds"]["median"] <= ADD_MEDIAN_MAX_MS and c2["adds"]["max"] <= ADD_MAX_MAX_MS
                     and c2["heartbeat_max_gap_ms"] <= HEARTBEAT_MAX_MS))
    s2.close()
    if transport == "service":
        svc_info = _service_mode_probe(work, db_src, sid, proj, q8k)
        res["info"]["service_mode"] = svc_info
        bench("bench:service_mode", json.dumps(svc_info, ensure_ascii=False))
    return res


def main():
    ap = argparse.ArgumentParser()
    default_db = os.path.join(os.environ.get("LOCALAPPDATA", ""), "hermes-memory", "ledger.db")
    ap.add_argument("--db", default=default_db, help="source ledger.db (copied, never written)")
    ap.add_argument("--json", default="", help="write the result JSON here")
    ap.add_argument("--strict-2x", action="store_true", help="also exit-fail on 2x benchmark targets")
    ap.add_argument("--transport", choices=["inproc", "service"], default="inproc",
                    help="service = also run one INFO service-transport pass (contract 3 §6.10)")
    a = ap.parse_args()
    if not os.path.exists(a.db):
        print("release_gate: source db not found:", a.db)
        return 2
    res = run(a.db, strict_2x=a.strict_2x, transport=a.transport)
    # Issue #4 / #裁决: the bit-exact golden gate is a permanent HARD gate of
    # the release gate, run as a subprocess with --skip-probes (the full run
    # with performance probes stays the standalone `python3
    # tools/b7_golden_gate.py` documented in README; the gate does NOT call
    # release_gate back, so there is no recursion).
    try:
        gproc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "b7_golden_gate.py"), "--skip-probes"],
            capture_output=True, text=True, timeout=600, cwd=str(ROOT),
        )
        tail = (gproc.stdout or gproc.stderr or "").strip().splitlines()[-1:] or ["no output"]
        g_ok = gproc.returncode == 0
        g_detail = f"rc={gproc.returncode} {tail[0]}"
    except Exception as exc:  # noqa: BLE001 - a crashing gate is a FAIL
        g_ok = False
        g_detail = f"{type(exc).__name__}: {exc}"
    res["hard"].append({"name": "golden_gate(--skip-probes)", "ok": g_ok, "detail": g_detail})
    if not g_ok:
        res["hard_fail"].append("golden_gate")
    for h in res["hard"]:
        print(("PASS " if h["ok"] else "FAIL ") + h["name"] + "  " + h["detail"])
    for t in res["targets"]:
        tag = "TARGET-PASS" if t.get("target_ok") else ("TARGET-OPEN" if "target_ok" in t else "BENCH")
        print(tag + " " + t["name"] + "  " + t["detail"])
    print("info:", json.dumps(res["info"], ensure_ascii=False))
    if a.json:
        Path(a.json).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    if res["hard_fail"]:
        print("GATE FAILED:", res["hard_fail"])
        return 1
    print("GATE PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
