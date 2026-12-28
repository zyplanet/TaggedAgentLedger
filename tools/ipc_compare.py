#!/usr/bin/env python3
"""② IPC/8k end-to-end comparison: inproc store vs loopback service.

Same copied DB, warm state, queries 30/800/8k/mixed-typo (3 runs each,
p50/p95), plus IPC overhead (tools.list RPC) and 8k prefetch degradation.
Exit code 0 when IPC p50 < 5ms and the 8k degradation is <=5% or <=50ms.

Usage:
  python3 tools/ipc_compare.py --db <ledger.db> [--rounds 3] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _pct(values, q):
    if not values:
        return 0.0
    s = sorted(values)
    i = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return round(s[i], 3)


def _build_queries():
    base = "部署 脚本 日志 超时报警 连接池 参数 缓存 预热 gateway timeout"
    q30 = "部署 脚本 日志 超时报警 连接池 参数 缓存 预热 gateway"
    q800 = " ".join([base] * 13)[:800]
    q8k = " ".join([base] * 130)[:8000]
    mixed = "部署 脚本 日志 超时报警 gtaeway timout 连接池 参数 缓存"  # typos
    return {"q30": q30, "q800": q800, "q8k": q8k, "mixed_typo": mixed}


def _wait_json(path: Path, timeout: float = 20.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        time.sleep(0.05)
    raise RuntimeError(f"service.json not written: {path}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="", help="source ledger.db (copied, never written)")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--json", default="", help="write result JSON here")
    args = ap.parse_args()
    if not args.db:
        print("--db required (path to a ledger.db copy source)", file=sys.stderr)
        return 2
    tmp = Path(tempfile.mkdtemp(prefix="ipc-compare-"))
    src = Path(args.db)
    db = tmp / "ledger.db"
    shutil.copy2(src, db)
    for suf in ("-wal", "-shm"):
        if Path(str(src) + suf).exists():
            shutil.copy2(str(src) + suf, str(db) + suf)

    # service process on the same copied DB (separate state dir / service.json)
    svc_dir = tmp / "svc"
    svc_dir.mkdir()
    env = dict(os.environ)
    env["HERMES_MEMORY_DB"] = str(db)
    env["HERMES_MEMORY_HOME"] = str(tmp)
    env.pop("LEDGER_SERVICE_JSON", None)
    py_path = [str(ROOT)]
    agent_dir = Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "hermes-agent"
    if agent_dir.is_dir():
        py_path.append(str(agent_dir))
    if env.get("PYTHONPATH"):
        py_path.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "service", "run", "--port", "0", "--state-dir", str(svc_dir)],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        info = _wait_json(svc_dir / "service.json")
        from adapter.service_client import ServiceClient
        from core.store import LedgerStore

        client = ServiceClient(svc_dir / "service.json", default_timeout=15.0)
        inst = client.call("instance.initialize", params={
            "session_id": "ipc-s1", "hermes_home": str(tmp), "cwd": "C:/work/alpha",
            "agent_context": "cli",
        }, timeout=10.0)["instance_id"]
        store = LedgerStore(db)
        store.tiered_search("部署 日志", session_id="trace-net", project="alpha", profile="default")
        store.wait_warm(timeout=60)
        client.call("prefetch", inst, {"query": "部署 日志", "session_id": "ipc-s1"}, timeout=30.0)

        ipc_times = []
        for _ in range(25):
            t0 = time.perf_counter()
            client.call("tools.list", inst, {}, timeout=5.0)
            ipc_times.append((time.perf_counter() - t0) * 1000.0)

        queries = _build_queries()
        results = {"ipc_ms": {"p50": _pct(ipc_times, 0.5), "p95": _pct(ipc_times, 0.95)},
                   "queries": {}}
        for name, q in queries.items():
            inproc, service = [], []
            for _ in range(args.rounds):
                t0 = time.perf_counter()
                store.tiered_search(q, session_id="trace-net", project="alpha", profile="default")
                inproc.append((time.perf_counter() - t0) * 1000.0)
                t0 = time.perf_counter()
                client.call("prefetch", inst, {"query": q, "session_id": "ipc-s1"}, timeout=30.0)
                service.append((time.perf_counter() - t0) * 1000.0)
            results["queries"][name] = {
                "len": len(q),
                "inproc_ms": {"p50": _pct(inproc, 0.5), "p95": _pct(inproc, 0.95)},
                "service_ms": {"p50": _pct(service, 0.5), "p95": _pct(service, 0.95)},
            }
        q8 = results["queries"]["q8k"]
        delta_ms = q8["service_ms"]["p50"] - q8["inproc_ms"]["p50"]
        limit = max(0.05 * q8["inproc_ms"]["p50"], 50.0)
        results["q8k_degradation_ms"] = round(delta_ms, 3)
        results["q8k_degradation_limit_ms"] = round(limit, 3)
        results["ipc_ok"] = results["ipc_ms"]["p50"] < 5.0
        results["q8k_ok"] = delta_ms <= limit
        results["ok"] = results["ipc_ok"] and results["q8k_ok"]
        print(json.dumps(results, ensure_ascii=False, indent=2))
        if args.json:
            Path(args.json).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        store.close()
        client.call("instance.shutdown", inst, {}, timeout=2.0)
        return 0 if results["ok"] else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
