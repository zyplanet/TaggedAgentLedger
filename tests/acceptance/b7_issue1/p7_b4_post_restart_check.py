"""Probe B4 — post-restart first-recall checker (contract §3 B4 exit gate), offline.

The real B4 verdict needs >=3 independent gateway restarts, which the owner
performs (the team never restarts the gateway).  This script is the read-only
checker to run afterwards against the live obs sidecar:

    python3 tests/acceptance/b7_issue1/p7_b4_post_restart_check.py \
        --obs-db <ledger_obs.db> \
        --restarts "2026-12-31T09:00:00Z,2026-12-31T09:20:00Z,2026-12-31T09:40:00Z" \
        [--rounds-json rounds.json] [--json OUT]

Per round (window = [restart_i, restart_{i+1})):
  * sample = first live event with matched_prefix == '' (non short-circuit);
    must satisfy duration_ms < 7500 AND warm_ready == 1 AND deadline_hit == 0;
  * window violations: any non-sc live event with (cold_start == 1 AND
    (warm_ready == 0 OR deadline_hit == 1)) OR duration_ms > 7500 -> round FAIL;
  * records phase_json.prepare_ms, impl, tokenizer_branch, pid/StartTime from
    --rounds-json when given.
Verdict: PASS only when >=3 rounds and every round passes (no median, red line
is the ceiling); FAIL on any round failure; PENDING when <3 rounds / no data.

``--self-test`` builds a synthetic sidecar (3 good rounds -> PASS; one slow
event -> FAIL) to prove the checker fails when it should.

Run without arguments for usage + PENDING.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone

DURATION_LIMIT_MS = 7500.0


def _parse_ts(text: str) -> datetime:
    t = text.strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    dt = datetime.fromisoformat(t)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _norm_ts(value) -> datetime | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    # event ts is ISO-8601 with Z or offset; also tolerate trailing 'Z'
    try:
        return _parse_ts(s)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _columns(conn, table="recall_event") -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def check_sidecar(obs_db: str, restarts: list[datetime], rounds_meta: list[dict] | None = None) -> dict:
    wanted = [
        "id", "ts", "day", "duration_ms", "warm_ready", "deadline_hit", "cold_start",
        "matched_prefix", "impl", "tokenizer_branch", "phase_json", "origin",
    ]
    conn = sqlite3.connect(f"file:{obs_db.replace(os.sep, '/')}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = _columns(conn)
        sel = [c for c in wanted if c in cols]
        rows = [dict(r) for r in conn.execute(f"SELECT {', '.join(sel)} FROM recall_event ORDER BY id")]
    finally:
        conn.close()

    def _is_sc(r) -> bool:
        return bool(str(r.get("matched_prefix") or ""))

    def _is_live(r) -> bool:
        origin = r.get("origin")
        if origin is None:
            return True  # old row without origin: treat as live
        return str(origin) == "live"

    rounds_out = []
    now = datetime.now(timezone.utc)
    for i, start in enumerate(restarts):
        end = restarts[i + 1] if i + 1 < len(restarts) else now
        window = []
        for r in rows:
            ts = _norm_ts(r.get("ts"))
            if ts is None or not _is_live(r):
                continue
            if start <= ts < end:
                window.append((ts, r))
        window.sort(key=lambda item: item[0])
        first = next(((ts, r) for ts, r in window if not _is_sc(r)), None)
        violations = []
        for _ts, r in window:
            if _is_sc(r):
                continue
            dur = float(r.get("duration_ms") or 0.0)
            cold = int(r.get("cold_start") or 0) == 1
            warm = int(r.get("warm_ready") or 0) == 1
            dh = int(r.get("deadline_hit") or 0) == 1
            if dur > DURATION_LIMIT_MS or (cold and (not warm or dh)):
                violations.append(
                    {
                        "event_id": r.get("id"),
                        "ts": str(r.get("ts")),
                        "duration_ms": dur,
                        "cold_start": cold,
                        "warm_ready": warm,
                        "deadline_hit": dh,
                        "impl": r.get("impl"),
                    }
                )
        round_rec: dict = {
            "round": i + 1,
            "window_start": start.isoformat(),
            "sample": None,
            "violations": violations,
            "ok": False,
        }
        if i < len(rounds_meta or []):
            round_rec.update({k: (rounds_meta or [])[i].get(k) for k in ("pid", "start_time")})
        if first is None:
            round_rec["reason"] = "no non-short-circuit live event in window"
        else:
            ts, r = first
            dur = float(r.get("duration_ms") or 0.0)
            warm = int(r.get("warm_ready") or 0) == 1
            dh = int(r.get("deadline_hit") or 0) == 1
            prepare_ms = None
            try:
                phase = json.loads(r.get("phase_json") or "{}") if r.get("phase_json") else {}
                prepare_ms = phase.get("prepare_ms") if isinstance(phase, dict) else None
            except (ValueError, TypeError):
                prepare_ms = None
            round_rec["sample"] = {
                "event_id": r.get("id"),
                "ts": str(r.get("ts")),
                "duration_ms": dur,
                "warm_ready": warm,
                "deadline_hit": dh,
                "cold_start": int(r.get("cold_start") or 0) == 1,
                "prepare_ms": prepare_ms,
                "impl": r.get("impl"),
                "tokenizer_branch": r.get("tokenizer_branch"),
            }
            ok = dur < DURATION_LIMIT_MS and warm and not dh
            round_rec["ok"] = ok and not violations
            if not ok:
                round_rec["reason"] = (
                    f"first recall failed: duration_ms={dur} (<7500={dur < DURATION_LIMIT_MS}) "
                    f"warm_ready={warm} deadline_hit={dh}"
                )
        if violations:
            round_rec["ok"] = False
        rounds_out.append(round_rec)

    if len(restarts) < 3:
        verdict = "PENDING"
        reason = f"only {len(restarts)} restart round(s) supplied (need >= 3)"
    elif not rounds_out:
        verdict = "PENDING"
        reason = "no rounds evaluated"
    elif all(r["ok"] for r in rounds_out):
        verdict = "PASS"
        reason = f"{len(rounds_out)}/{len(rounds_out)} rounds pass"
    else:
        verdict = "FAIL"
        reason = "rounds failed: " + ",".join(str(r["round"]) for r in rounds_out if not r["ok"])

    return {
        "gate": "B4",
        "verdict": verdict,
        "reason": reason,
        "rounds_required": 3,
        "duration_limit_ms": DURATION_LIMIT_MS,
        "rounds": rounds_out,
    }


def _make_synthetic_obs(path: str, rounds: list[dict]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE recall_event ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, duration_ms REAL,"
        " warm_ready INTEGER DEFAULT 0, deadline_hit INTEGER DEFAULT 0,"
        " cold_start INTEGER DEFAULT 0, matched_prefix TEXT DEFAULT '', impl TEXT DEFAULT '',"
        " tokenizer_branch TEXT DEFAULT '', phase_json TEXT DEFAULT '', origin TEXT DEFAULT 'live')"
    )
    for r in rounds:
        conn.execute(
            "INSERT INTO recall_event (ts, day, duration_ms, warm_ready, deadline_hit, cold_start,"
            " matched_prefix, impl, tokenizer_branch, phase_json, origin)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["ts"], r["ts"][:10], r["duration_ms"], r["warm_ready"], r["deadline_hit"],
                r.get("cold_start", 0), r.get("matched_prefix", ""), r.get("impl", "rust"),
                r.get("tokenizer_branch", "bigram"),
                json.dumps({"prepare_ms": r.get("prepare_ms", 120.0)}), "live",
            ),
        )
    conn.commit()
    conn.close()


def _self_test() -> int:
    tmp = os.path.join(tempfile.mkdtemp(prefix="b7i1_b4_"), "obs.db")
    now = datetime.now(timezone.utc)
    starts = [now - timedelta(hours=3), now - timedelta(hours=2), now - timedelta(hours=1)]
    restarts = [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in starts]
    base = []
    for i, start in enumerate(starts):
        base.append({
            "ts": (start + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration_ms": 900.0 + i * 50, "warm_ready": 1, "deadline_hit": 0,
        })
    _make_synthetic_obs(tmp, base)
    good = check_sidecar(tmp, [_parse_ts(t) for t in restarts])
    print(f"PASS B4-self-test-good  verdict={good['verdict']} rounds_ok={[r['ok'] for r in good['rounds']]}")
    ok_good = good["verdict"] == "PASS" and all(r["ok"] for r in good["rounds"])

    # one bad round: first recall over the red line
    bad = [dict(r) for r in base]
    bad[1]["duration_ms"] = 7600.0
    tmp2 = os.path.join(tempfile.mkdtemp(prefix="b7i1_b4b_"), "obs.db")
    _make_synthetic_obs(tmp2, bad)
    res_bad = check_sidecar(tmp2, [_parse_ts(t) for t in restarts])
    print(f"PASS B4-self-test-bad   verdict={res_bad['verdict']} rounds_ok={[r['ok'] for r in res_bad['rounds']]}")
    ok_bad = res_bad["verdict"] == "FAIL" and res_bad["rounds"][1]["ok"] is False

    # only two rounds -> PENDING
    tmp3 = os.path.join(tempfile.mkdtemp(prefix="b7i1_b4c_"), "obs.db")
    _make_synthetic_obs(tmp3, base[:2])
    res_pending = check_sidecar(tmp3, [_parse_ts(t) for t in restarts[:2]])
    print(f"PASS B4-self-test-pend  verdict={res_pending['verdict']}")
    ok_pending = res_pending["verdict"] == "PENDING"

    # a short-circuit event before the first real recall must be skipped
    sc = [dict(r) for r in base]
    sc[0] = {"ts": (starts[0] + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "duration_ms": 1.0, "warm_ready": 1, "deadline_hit": 0, "matched_prefix": "[discussion:"}
    sc.append(dict(base[0]))
    tmp4 = os.path.join(tempfile.mkdtemp(prefix="b7i1_b4d_"), "obs.db")
    _make_synthetic_obs(tmp4, sc + base[1:])
    res_sc = check_sidecar(tmp4, [_parse_ts(t) for t in restarts])
    print(f"PASS B4-self-test-sc    verdict={res_sc['verdict']} round1_dur={res_sc['rounds'][0]['sample'] and res_sc['rounds'][0]['sample']['duration_ms']}")
    ok_sc = res_sc["verdict"] == "PASS" and res_sc["rounds"][0]["sample"]["duration_ms"] == 900.0
    results = [ok_good, ok_bad, ok_pending, ok_sc]
    if all(results):
        print("SUMMARY p7_b4_post_restart_check: pass=4 fail=0 red=0 info=0 total=4")
        return 0
    print("FAIL self-test mismatch:", results)
    print("SUMMARY p7_b4_post_restart_check: pass=0 fail=1 red=0 info=0 total=4")
    return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--obs-db", default="")
    ap.add_argument("--restarts", default="", help="comma-separated ISO timestamps of gateway restarts")
    ap.add_argument("--rounds-json", default="", help="optional [{round,pid,start_time}] metadata")
    ap.add_argument("--json", default="")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test:
        return _self_test()
    if not args.obs_db or not args.restarts:
        print(
            "STATUS PENDING: B4 needs >=3 owner gateway restarts; supply "
            "--obs-db <ledger_obs.db> --restarts <iso,iso,iso> after deployment.\n"
            "SUMMARY p7_b4_post_restart_check: pass=0 fail=0 red=0 info=1 total=1"
        )
        return 0
    if not os.path.exists(args.obs_db):
        print(f"FAIL B4-obs-db missing: {args.obs_db}")
        return 1
    restarts = [_parse_ts(t) for t in args.restarts.split(",") if t.strip()]
    meta = []
    if args.rounds_json and os.path.exists(args.rounds_json):
        meta = json.loads(open(args.rounds_json, encoding="utf-8").read())
    result = check_sidecar(args.obs_db, restarts, meta)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    if args.json:
        open(args.json, "w", encoding="utf-8").write(json.dumps(result, ensure_ascii=False, indent=1))
    print(
        f"SUMMARY p7_b4_post_restart_check: pass={1 if result['verdict'] == 'PASS' else 0} "
        f"fail={1 if result['verdict'] == 'FAIL' else 0} "
        f"red={1 if result['verdict'] == 'PENDING' else 0} info=0 total=1"
    )
    return 1 if result["verdict"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
