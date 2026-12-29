"""obs hot-analysis CLI (design §4).

    python -m core.obs.cli health      [--window 24h|7d|30d]
    python -m core.obs.cli why-memory  <memory_id> [--window] [--session X]
    python -m core.obs.cli why-query   [--query Q | --hash H] [--window] [--session X]
    python -m core.obs.cli bad-queries [--window] [--session X]
    python -m core.obs.cli advice      [--window]
    python -m core.obs.cli join-claims [--window 7d] [--align delivered_at|ts]
                                       [--tolerance-s 120] [--session X]
    python -m core.obs.cli maintenance [--window ignored]

``join-claims`` joins each windowed recall_event's expected injected ids
(``injected_ids``; legacy rows fall back to ``items_json`` ids) against the
main ledger's ``injection_ledger`` claims. Default alignment is the delivery
time (``delivered_at``, ±120 s adjustable); ``--align ts`` uses the search
time and prints a clock-basis warning.

Common flags: ``--json`` (same dict as the text output), ``--include-origin
replay,fixture`` (default: live only — E13), ``--obs-db`` (default: env/next to
main db), ``--main-db`` (read-only main ledger, used by R2/R8/Q2),
``--now ISO`` (freeze the clock for drills). Exit codes: 0 ok, 1 error, 2 no
obs data.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from typing import Any, Sequence

from . import model, report, rollup
from .store import ObsStore, resolve_obs_path


def _parse_now(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise SystemExit(f"--now must be ISO8601, got {raw!r}")
    return dt if dt.tzinfo else dt.astimezone()


def _parse_origins(raw: str | None) -> tuple[str, ...] | None:
    if not raw:
        return None
    out = tuple(o.strip() for o in raw.split(",") if o.strip())
    bad = [o for o in out if o not in model.ORIGINS]
    if bad:
        raise SystemExit(f"unknown origin(s): {bad}; allowed: {model.ORIGINS}")
    return out


def _main_reader(args: argparse.Namespace) -> Any:
    try:
        from core.paths import resolve_db_path

        path = args.main_db or resolve_db_path()
        import os

        if not os.path.exists(path):
            return None
        return report.MainReader.from_path(path)
    except Exception:
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m core.obs.cli", description=__doc__)

    def common(p: argparse.ArgumentParser, *, top: bool) -> None:
        default = None if top else argparse.SUPPRESS
        p.add_argument("--window", default=default, help="24h | 7d | 30d (health default 24h, others 7d)")
        p.add_argument("--json", action="store_true", default=bool(False) if top else argparse.SUPPRESS)
        p.add_argument("--session", default=default)
        p.add_argument("--include-origin", default=default, help="comma list: live,replay,fixture")
        p.add_argument("--obs-db", default=default)
        p.add_argument("--main-db", default=default)
        p.add_argument("--now", default=default, help="freeze the clock (ISO8601)")

    common(parser, top=True)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("health", "advice", "bad-queries", "maintenance"):
        common(sub.add_parser(name), top=False)
    p_why = sub.add_parser("why-memory")
    common(p_why, top=False)
    p_why.add_argument("memory_id", nargs="?")
    p_why.add_argument("--memory-id", dest="memory_id_opt", default=None)
    p_q = sub.add_parser("why-query")
    common(p_q, top=False)
    p_q.add_argument("--query", default=None)
    p_q.add_argument("--hash", dest="query_hash", default=None)
    p_t = sub.add_parser("trace")
    common(p_t, top=False)
    p_t.add_argument("--memory-id", dest="memory_id_opt", default=None)
    p_t.add_argument("--query", default=None)
    p_t.add_argument("--hash", dest="query_hash", default=None)
    p_j = sub.add_parser("join-claims")
    common(p_j, top=False)
    p_j.add_argument("--align", choices=("delivered_at", "ts"), default="delivered_at",
                     help="clock basis for matching claims (default: delivered_at)")
    p_j.add_argument("--tolerance-s", dest="tolerance_s", type=int, default=120,
                     help="|injected_at - aligned_ts| tolerance in seconds (clamped to [0, 3600])")
    return parser


def _window(args: argparse.Namespace, default: str) -> str:
    window = args.window or default
    if window not in model.WINDOWS:
        raise SystemExit(f"unknown window {window!r}; allowed: {tuple(model.WINDOWS)}")
    return window


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    now = _parse_now(args.now) or datetime.now(timezone.utc)
    origins = _parse_origins(args.include_origin)
    store = ObsStore(args.obs_db, now=lambda: now)
    main_store = _main_reader(args)
    try:
        # E24 + CLI: refuse a stale sidecar with the readable message, no traceback,
        # non-zero exit; nothing is written or rolled up (the store latches).
        open_error = store.check()
        if open_error:
            print(open_error, file=sys.stderr)
            return 1
        if args.cmd == "maintenance":
            out = rollup.maintenance(store, now=now)
            print(json.dumps(out, ensure_ascii=False, default=str))
            return 0 if not out.get("errors") else 1

        if args.cmd == "health":
            d = report.health(store, _window(args, "24h"), now=now, main_store=main_store, origins=origins)
            print(json.dumps(d, ensure_ascii=False, default=str) if args.json else report.render_health(d))
            return 0 if d["events"] or d["rolled_days"] else 2

        if args.cmd == "advice":
            d = report.advice(store, _window(args, "7d"), now=now, main_store=main_store, origins=origins)
            print(json.dumps(d, ensure_ascii=False, default=str) if args.json else report.render_advice(d))
            return 0

        if args.cmd == "join-claims":
            if args.align == "ts":
                print(report.ALIGN_TS_WARNING, file=sys.stderr)
            d = report.join_claims(
                store, _window(args, "7d"), now=now, main_store=main_store, origins=origins,
                align=args.align, tolerance_s=args.tolerance_s, session=args.session,
            )
            print(json.dumps(d, ensure_ascii=False, default=str) if args.json
                  else report.render_join_claims(d))
            return 0

        if args.cmd == "bad-queries":
            d = report.bad_queries(store, _window(args, "7d"), now=now, session=args.session, origins=origins)
            print(json.dumps(d, ensure_ascii=False, default=str) if args.json else report.render_bad_queries(d))
            return 0

        if args.cmd == "why-memory":
            mid = args.memory_id or args.memory_id_opt
            if not mid:
                raise SystemExit("memory_id is required")
            d = report.why_memory(store, mid, _window(args, "7d"), now=now, session=args.session,
                                  main_store=main_store, origins=origins)
            print(json.dumps(d, ensure_ascii=False, default=str) if args.json else report.render_trace(d))
            return 0

        if args.cmd in ("why-query", "trace"):
            mid = getattr(args, "memory_id_opt", None)
            if args.cmd == "trace" and mid:
                d = report.why_memory(store, mid, _window(args, "7d"), now=now, session=args.session,
                                      main_store=main_store, origins=origins)
            else:
                d = report.why_query(store, getattr(args, "query", None),
                                     query_hash=getattr(args, "query_hash", None),
                                     window=_window(args, "7d"), now=now, session=args.session,
                                     origins=origins)
            print(json.dumps(d, ensure_ascii=False, default=str) if args.json else report.render_trace(d))
            return 0

        raise SystemExit(f"unknown command {args.cmd!r}")
    finally:
        store.close()
        if main_store is not None:
            main_store.close()


if __name__ == "__main__":
    raise SystemExit(main())
