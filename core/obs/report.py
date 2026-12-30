"""Hot-analysis reports (design §4 + errata E1/E6/E11/E13).

Four questions, one fixed template each; ``--json`` output is the dict these
functions return, text rendering is a pure formatting pass over it.

Window rule (design §4): a local day that has an ``obs_daily`` row is read from
the rollup; a day without one is aggregated from raw; a day is never counted
twice. Non-live origins (``replay``/``fixture``) only ever come from raw and
only when explicitly requested (E13). Raw detail (per-event rows) is used for
the traces and per-bucket breakdowns; rolled days older than the raw window
contribute counts only, and every report states ``raw_days``/``rolled_days``.
"""

from __future__ import annotations

import json
import os
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from . import model
from .store import ObsStore

EPS = 1e-9


class MainRow:
    """Minimal read-only view of a main-store row (id / text / superseded_by / kind / created_at)."""

    __slots__ = ("id", "text", "superseded_by", "kind", "created_at")

    def __init__(self, id: str, text: str, superseded_by: str | None = None,
                 kind: str = "", created_at: str = "") -> None:
        self.id = id
        self.text = text or ""
        self.superseded_by = superseded_by
        self.kind = kind or ""
        self.created_at = created_at or ""


class MainReader:
    """Read-only main-store accessor for R2/R8/Q2 (never writes, never migrates)."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        # issue #2: set True by claims_for_sessions when the main ledger has no
        # injection_ledger table (legacy/partial db) — never raises.
        self.claims_table_missing = False

    @classmethod
    def from_path(cls, path: str | os.PathLike[str]) -> "MainReader":
        # core.store owns every sqlite connection (obs rule: only ObsStore touches
        # the sidecar, and core.store.open_readonly opens the main ledger read-only).
        from core.store import open_readonly

        conn = open_readonly(path)
        return cls(conn)

    def live_rows(self) -> list[MainRow]:
        rows = self.conn.execute(
            "SELECT id, text FROM memories WHERE superseded_by IS NULL"
        ).fetchall()
        return [MainRow(str(r["id"]), r["text"]) for r in rows]

    def live_rows_detailed(self) -> list[MainRow]:
        """``live_rows()`` plus kind/created_at for R8 (``live_rows()`` itself is unchanged)."""
        rows = self.conn.execute(
            "SELECT id, text, kind, created_at FROM memories WHERE superseded_by IS NULL"
        ).fetchall()
        return [
            MainRow(str(r["id"]), r["text"], None, str(r["kind"] or ""), str(r["created_at"] or ""))
            for r in rows
        ]

    def get(self, memory_id: str) -> MainRow | None:
        row = self.conn.execute(
            "SELECT id, text, superseded_by, kind, created_at FROM memories WHERE id = ?", (memory_id,)
        ).fetchone()
        if row is None:
            return None
        return MainRow(str(row["id"]), row["text"], row["superseded_by"],
                       str(row["kind"] or ""), str(row["created_at"] or ""))

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def claims_for_sessions(
        self, sessions: Iterable[str]
    ) -> dict[tuple[str, str], list[datetime]]:
        """Injection-ledger claim times grouped by ``(session_id, memory_id)``.

        Read-only; ``injection_ledger`` is chunked by ≤400 session ids. Time
        filtering is left to the caller (parsed as UTC). A missing table (old or
        partial main db) returns ``{}`` and flips ``claims_table_missing`` — it
        never raises. No index is created, nothing is written.
        """
        ids = [str(s) for s in dict.fromkeys(sessions) if s]
        if not ids:
            return {}
        try:
            has = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'injection_ledger'"
            ).fetchone()
        except Exception:
            has = None
        if has is None:
            self.claims_table_missing = True
            return {}
        out: dict[tuple[str, str], list[datetime]] = {}
        for k in range(0, len(ids), 400):
            chunk = ids[k : k + 400]
            ph = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                "SELECT session_id, memory_id, injected_at FROM injection_ledger"
                f" WHERE session_id IN ({ph})",
                chunk,
            ).fetchall()
            for r in rows:
                dt = model.parse_utc_ts(r["injected_at"])
                if dt is None:
                    continue
                out.setdefault((str(r["session_id"]), str(r["memory_id"])), []).append(dt)
        return out


# --------------------------------------------------------------------------- #
# window collection
# --------------------------------------------------------------------------- #


def _new_agg() -> dict[str, Any]:
    return {
        "events": 0,
        "ok_n": 0,
        "empty_n": 0,
        "error_n": 0,
        "dedup_empty_n": 0,
        "zero_hit_n": 0,
        "hit_n": 0,
        "injected_n": 0,
        "candidates_n": 0,
        "count_hist": model.empty_hist("count"),
        "coverage_hist": model.empty_hist("coverage"),
        "dur_hist": model.empty_hist("dur"),
        "search_dur_hist": model.empty_hist("dur"),
        "tier_funnel": {},
        "drop_reason": {r: 0 for r in model.REASONS},
        "missing_terms": Counter(),
        "corpus_missing": Counter(),
        "top_queries": Counter(),
        "repeat_query_n": 0,
        "ref_rows": 0,
        "ref_memories": set(),
        "cache_n": 0,
        "search_n": 0,
        "max_dur_ms": None,
        "multiline_n": 0,
        "multiline_zero_hit_n": 0,
        "missing_occ_n": 0,
        "template_missing_n": 0,
        "ref_lexical_n": 0,
        "ref_searched_n": 0,
        "cold_n": 0,
        "cold_max_ms": 0.0,
        # issue #2: three-state delivery buckets; NULL is never coerced to 0.
        "delivery": {
            "delivered": 0, "undelivered": 0, "recorded": 0, "missing": 0,
            "injected_sum": 0, "zero_n": 0,
        },
        # events on rolled days whose obs_daily row predates delivery_json
        # ('{}' = unknown): counted here, never folded into the buckets.
        "delivery_uncovered": 0,
        # issue #1: template short-circuit counter + per-prefix map; sc rows
        # are excluded from every quality/latency counter below.
        "shortcircuit_n": 0,
        "shortcircuit_prefix": Counter(),
        # issue #3: scoring implementation distribution (raw event value ->
        # count; '' = short-circuit / unset).
        "impl": Counter(),
        # issue #1 claim 2 (contract C3): tokenizer branch distribution (raw
        # event value -> count; '' = short-circuit / unset).
        "tokenizer_branch": Counter(),
    }


def _add_tier_funnel(agg: dict[str, Any], tiers: dict[str, dict[str, Any]]) -> None:
    for name, t in (tiers or {}).items():
        dst = agg["tier_funnel"].setdefault(
            name, {"searched": 0, "candidates": 0, "kept": 0, "dup": 0, "lowcov": 0,
                   "budget": 0, "carry_in": 0, "ms_sum": 0.0, "n": 0},
        )
        for key in ("searched", "candidates", "kept", "dup", "lowcov", "budget", "carry_in", "n"):
            dst[key] += int(t.get(key) or 0)
        dst["ms_sum"] = round(dst["ms_sum"] + float(t.get("ms_sum") or 0.0), 3)


def _add_daily(agg: dict[str, Any], row: dict[str, Any]) -> None:
    n = int(row.get("events") or 0)
    agg["events"] += n
    agg["ok_n"] += int(row.get("ok_n") or 0)
    agg["empty_n"] += int(row.get("empty_n") or 0)
    agg["error_n"] += int(row.get("error_n") or 0)
    agg["dedup_empty_n"] += int(row.get("dedup_empty_n") or 0)
    agg["injected_n"] += int(row.get("injected_n") or 0)
    agg["hit_n"] += round(float(row.get("hit_rate") or 0.0) * n)
    agg["zero_hit_n"] += round(float(row.get("zero_hit_rate") or 0.0) * n)
    agg["count_hist"] = model.hist_sum(agg["count_hist"], row.get("count_hist") or [])
    agg["coverage_hist"] = model.hist_sum(agg["coverage_hist"], row.get("coverage_hist") or [])
    agg["dur_hist"] = model.hist_sum(agg["dur_hist"], row.get("dur_hist") or [])
    agg["search_dur_hist"] = model.hist_sum(
        agg["search_dur_hist"], row.get("search_dur_hist") or []
    )
    _add_tier_funnel(agg, row.get("tier_funnel") or {})
    for reason, cnt in (row.get("drop_reason") or {}).items():
        agg["drop_reason"][reason] = agg["drop_reason"].get(reason, 0) + int(cnt or 0)
    for term, cnt in (row.get("missing_terms") or {}).items():
        agg["missing_terms"][term] += int(cnt or 0)
    for item in row.get("top_queries") or []:
        if len(item) == 3:
            agg["top_queries"][(str(item[0]), str(item[1]))] += int(item[2])
    # R3 v2.3: ``long_query_low_cov`` is no longer aggregated here -- eligibility
    # (cleaned / legacy) lives on raw detail rows only (see _r3_split).
    agg["repeat_query_n"] += int(row.get("repeat_query_n") or 0)
    agg["ref_rows"] += int(row.get("ref_rows") or 0)
    agg["ref_lexical_n"] += int(row.get("ref_lexical_n") or 0)
    agg["ref_searched_n"] += int(row.get("ref_searched_n") or 0)
    agg["cache_n"] += int(row.get("cache_n") or 0)
    agg["search_n"] += int(row.get("search_n") or 0)
    row_max = float(row.get("max_dur_ms") or 0.0)
    if row_max > 0 and (agg["max_dur_ms"] is None or row_max > agg["max_dur_ms"]):
        agg["max_dur_ms"] = round(row_max, 3)
    agg["multiline_n"] += int(row.get("multiline_n") or 0)
    agg["multiline_zero_hit_n"] += int(row.get("multiline_zero_hit_n") or 0)
    agg["missing_occ_n"] += int(row.get("missing_occ_n") or 0)
    agg["template_missing_n"] += int(row.get("template_missing_n") or 0)
    for term, cnt in (row.get("corpus_missing_terms") or {}).items():
        agg["corpus_missing"][term] += int(cnt or 0)
    agg["cold_n"] += int(row.get("cold_n") or 0)
    cold_row_max = float(row.get("cold_max_ms") or 0.0)
    if cold_row_max > agg["cold_max_ms"]:
        agg["cold_max_ms"] = round(cold_row_max, 3)
    # issue #2: delivery buckets from obs_daily.delivery_json; an old rolled row
    # ('{}') is unknown -> uncovered_events, never 0 and never a denominator.
    dj = row.get("delivery_json")
    if isinstance(dj, str):
        try:
            dj = json.loads(dj) if dj else {}
        except ValueError:
            dj = {}
    if isinstance(dj, dict) and dj:
        dst = agg["delivery"]
        for k in ("delivered", "undelivered", "recorded", "missing", "injected_sum", "zero_n"):
            dst[k] += int(dj.get(k) or 0)
    else:
        agg["delivery_uncovered"] += n
    # issue #1: short-circuit counters from the rolled row (old rows read 0/'{}')
    agg["shortcircuit_n"] += int(row.get("shortcircuit_n") or 0)
    sp = row.get("shortcircuit_prefix")
    if isinstance(sp, str):
        try:
            sp = json.loads(sp) if sp else {}
        except ValueError:
            sp = {}
    if isinstance(sp, dict):
        for k, v in sp.items():
            agg["shortcircuit_prefix"][str(k)] += int(v or 0)


def _add_event(agg: dict[str, Any], e: model.RecallEvent, seen: set[tuple[str, str]]) -> None:
    agg["events"] += 1
    agg["impl"][str(getattr(e, "impl", "") or "")] += 1
    agg["tokenizer_branch"][str(getattr(e, "tokenizer_branch", "") or "")] += 1
    if e.outcome == "ok":
        agg["ok_n"] += 1
    elif e.outcome == "empty":
        agg["empty_n"] += 1
    else:
        agg["error_n"] += 1
    # issue #2: three-state delivery accounting (delivered_at / injected).
    dstate = model.delivery_state(e)
    dl = agg["delivery"]
    if dstate == "recorded":
        dl["delivered"] += 1
        dl["recorded"] += 1
        val = int(e.injected)
        dl["injected_sum"] += val
        if val == 0:
            dl["zero_n"] += 1
    elif dstate == "injected_missing":
        dl["delivered"] += 1
        dl["missing"] += 1
    else:
        dl["undelivered"] += 1
    if e.matched_prefix:
        # issue #1 §3.5: short-circuit rows count in events / literal outcome /
        # delivery buckets and their own counters only; never in quality or
        # latency statistics (zero_hit, dedup_empty, hit_n, injected_n,
        # histograms, max, cold, search_source, repeat, multiline, missing
        # terms, top_queries, R3).
        agg["shortcircuit_n"] += 1
        agg["shortcircuit_prefix"][str(e.matched_prefix)] += 1
        return
    if e.outcome != "error" and e.count == 0 and e.candidates == 0:
        agg["zero_hit_n"] += 1
    if e.outcome != "error" and e.count == 0 and e.candidates > 0:
        agg["dedup_empty_n"] += 1
    if e.count > 0:
        agg["hit_n"] += 1
    agg["injected_n"] += int(e.count)
    agg["candidates_n"] += int(e.candidates)
    model.hist_add(agg["count_hist"], e.count, "count")
    if e.count > 0 and e.coverage_min is not None:
        model.hist_add(agg["coverage_hist"], e.coverage_min, "coverage")
    # E30-2: latency hists only cover warm events; cold starts are counted apart
    if e.cold_start:
        agg["cold_n"] += 1
        if e.duration_ms > agg["cold_max_ms"]:
            agg["cold_max_ms"] = round(float(e.duration_ms), 3)
    if e.search_source == "cache":
        agg["cache_n"] += 1
    else:
        agg["search_n"] += 1
    if not e.cold_start:
        if agg["max_dur_ms"] is None or e.duration_ms > agg["max_dur_ms"]:
            agg["max_dur_ms"] = round(e.duration_ms, 3)
        model.hist_add(agg["dur_hist"], e.duration_ms, "dur")
        model.hist_add(agg["search_dur_hist"], e.search_ms, "dur")
    is_tpl = model.is_template_shape(e.query_lines, e.query_trim)
    if is_tpl:
        agg["multiline_n"] += 1
        if e.outcome != "error" and e.count == 0 and e.candidates == 0:
            agg["multiline_zero_hit_n"] += 1
    for cm in e.corpus_missing or []:
        agg["corpus_missing"][str(cm)] += 1
    funnel: dict[str, dict[str, Any]] = {}
    for t in e.tiers:
        name = str(t.get("tier") or "")
        funnel[name] = {
            "searched": int(t.get("searched") or 0),
            "candidates": int(t.get("candidates") or 0),
            "kept": int(t.get("kept") or 0),
            "dup": int(t.get("dropped_duplicate") or 0),
            "lowcov": int(t.get("dropped_low_coverage") or 0),
            "budget": int(t.get("budget_cut") or 0),
            "carry_in": int(t.get("carry_in") or 0),
            "ms_sum": float(t.get("duration_ms") or 0.0),
            "n": 1,
        }
    _add_tier_funnel(agg, funnel)
    for reason, cnt in model.drop_reasons(e).items():
        agg["drop_reason"][reason] = agg["drop_reason"].get(reason, 0) + int(cnt)
    for term in model.iter_terms(e):
        agg["missing_terms"][term] += 1
        agg["missing_occ_n"] += 1
        if is_tpl:
            agg["template_missing_n"] += 1
    agg["top_queries"][(e.query_hash, e.query_trim[:60])] += 1
    key = (e.session_id, e.query_hash)
    if key in seen:
        agg["repeat_query_n"] += 1
    else:
        seen.add(key)


def _add_ref(agg: dict[str, Any], ref: dict[str, Any]) -> None:
    agg["ref_rows"] += 1
    agg["ref_memories"].add(str(ref.get("memory_id") or ""))
    if ref.get("signal") == "lexical_reuse":
        agg["ref_lexical_n"] += 1
    elif ref.get("signal") == "searched_again":
        agg["ref_searched_n"] += 1


def _agg_events(events: Sequence[model.RecallEvent], refs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    agg = _new_agg()
    seen: set[tuple[str, str]] = set()
    for e in events:
        _add_event(agg, e, seen)
    for r in refs:
        _add_ref(agg, r)
    agg["ref_memories_daily"] = set()
    return agg


def _memory_day_from_raw(
    events: Sequence[model.RecallEvent], refs: Sequence[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for e in events:
        for it in e.items:
            rec = out.setdefault(str(it.get("id")), {"injected_n": 0, "ref_n": 0, "last_tier": ""})
            rec["injected_n"] += 1
            rec["last_tier"] = str(it.get("tier") or rec["last_tier"] or "")
    for r in refs:
        mid = str(r.get("memory_id") or "")
        if mid:
            out.setdefault(mid, {"injected_n": 0, "ref_n": 0, "last_tier": ""})["ref_n"] += 1
    return out


def collect(
    store: ObsStore,
    window: str = "24h",
    *,
    now: datetime | None = None,
    origins: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Window data: rolled days from obs_daily, unrolled days from raw (no double count)."""
    now = now or store._now()
    origin_list = tuple(origins) if origins else ("live",)
    live_only = origin_list == ("live",)
    first, last, hours = model.window_bounds(now, window)
    days = model.day_range(first, last)
    rolled = store.rolled_days(first, last) if live_only else set()
    daily_rows = {r["day"]: r for r in store.daily_rows(first, last)} if rolled else {}

    agg = _new_agg()
    raw_used: list[model.RecallEvent] = []
    raw_refs_used: list[dict[str, Any]] = []
    raw_basis_days: set[str] = set()
    for day in days:
        if live_only and day in rolled:
            _add_daily(agg, daily_rows[day])
            continue
        evs = store.raw_events_between(day, day, origins=origin_list)
        refs = store.raw_refs_between(day, day, origins=origin_list)
        if evs or refs:
            raw_basis_days.add(day)
        seen: set[tuple[str, str]] = set()
        for e in evs:
            _add_event(agg, e, seen)
        for r in refs:
            _add_ref(agg, r)
        raw_used.extend(evs)
        raw_refs_used.extend(refs)

    # detail rows for traces / buckets: raw rows in the window for the origins asked
    detail_events = store.raw_events_between(first, last, origins=origin_list)
    detail_refs = store.raw_refs_between(first, last, origins=origin_list)
    # issue #1: search-quality baselines (R2/R3/R7/Q3 buckets, exact quantiles)
    # exclude template short-circuits (matched_prefix != "").
    search_events = [e for e in detail_events if not e.matched_prefix]

    memory_day: dict[str, dict[str, Any]] = {}
    if live_only:
        for day in days:
            if day in rolled:
                for r in store.memory_day_rows(day, day):
                    rec = memory_day.setdefault(
                        str(r["memory_id"]), {"injected_n": 0, "ref_n": 0}
                    )
                    rec["injected_n"] += int(r["injected_n"] or 0)
                    rec["ref_n"] += int(r["ref_n"] or 0)
            else:
                day_events = [e for e in raw_used if e.day == day]
                day_refs = [r for r in raw_refs_used if (r.get("day") or day) == day]
                for mid, rec in _memory_day_from_raw(day_events, day_refs).items():
                    dst = memory_day.setdefault(mid, {"injected_n": 0, "ref_n": 0})
                    dst["injected_n"] += rec["injected_n"]
                    dst["ref_n"] += rec["ref_n"]
    else:
        memory_day = _memory_day_from_raw(detail_events, detail_refs)

    start_ts = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) if False else None
    detail_days = {e.day for e in detail_events}
    # R3 v2.3 eligibility (cleaned/legacy) only exists on raw rows: a rolled day
    # whose raw rows have aged out cannot be classified and is left out of R3.
    r3_rolled_no_raw = sum(1 for d in days if d in rolled and d not in detail_days)
    return {
        "window": window,
        "hours": hours,
        "now": now,
        "from_day": first,
        "to_day": last,
        "days": days,
        "rolled_days": sorted(rolled),
        "origins": list(origin_list),
        "daily": daily_rows,
        "agg": agg,
        "events": detail_events,
        "search_events": search_events,
        "refs": detail_refs,
        "memory_day": memory_day,
        "raw_day_count": len(raw_basis_days),
        "detail_day_count": len(detail_days),
        "r3_rolled_no_raw": r3_rolled_no_raw,
    }


# --------------------------------------------------------------------------- #
# derived metrics
# --------------------------------------------------------------------------- #


def _rate(num: float, den: float) -> float:
    return round(float(num) / float(den), 4) if den else 0.0


def _summary_metrics(
    agg: dict[str, Any],
    detail: Sequence[model.RecallEvent],
    memory_day: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Derived metrics. Everything here comes from the *same* basis as ``events``
    (obs_daily for rolled days, raw for unrolled days), so no 14-day-subset vs
    30-day-window mismatch (E18/D3). ``detail`` is only used for free-text
    samples (Q3 buckets, R3 samples)."""
    n = int(agg["events"])
    coverage_total = sum(agg["coverage_hist"])
    low_cov = sum(agg["coverage_hist"][: model.LOW_COVERAGE_EDGE_INDEX])
    tier = agg["tier_funnel"]
    candidates_total = sum(int(t.get("candidates") or 0) for t in tier.values())
    drop = agg["drop_reason"]
    top_missing = [
        [term, cnt]
        for term, cnt in sorted(agg["missing_terms"].items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]
    top_corpus_missing = [
        [term, cnt]
        for term, cnt in sorted(agg["corpus_missing"].items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]
    multiline_n = int(agg["multiline_n"])
    missing_occ_n = int(agg["missing_occ_n"])
    if memory_day is not None:
        ref_memories = sum(1 for rec in memory_day.values() if int(rec.get("ref_n") or 0) > 0)
    else:
        ref_memories = len(agg["ref_memories"])
    dur_p50, dur_p50_open = model.hist_percentile(agg["dur_hist"], "dur", 0.50)
    dur_p95, dur_p95_open = model.hist_percentile(agg["dur_hist"], "dur", 0.95)
    search_p50, search_p50_open = model.hist_percentile(agg["search_dur_hist"], "dur", 0.50)
    search_p95, search_p95_open = model.hist_percentile(agg["search_dur_hist"], "dur", 0.95)
    r3 = _r3_split(detail)
    return {
        "events": n,
        "ok_n": int(agg["ok_n"]),
        "empty_n": int(agg["empty_n"]),
        "error_n": int(agg["error_n"]),
        "error_rate": _rate(agg["error_n"], n),
        "hit_rate": _rate(agg["hit_n"], n),
        "zero_hit_n": int(agg["zero_hit_n"]),
        "zero_hit_rate": _rate(agg["zero_hit_n"], n),
        "dedup_empty_n": int(agg["dedup_empty_n"]),
        "dedup_empty_rate": _rate(agg["dedup_empty_n"], n),
        "injected_n": int(agg["injected_n"]),
        "injected_avg": _rate(agg["injected_n"], n),
        "candidates_total": candidates_total,
        "candidates_event_total": int(agg["candidates_n"]),
        "drop_reason": {k: int(v) for k, v in drop.items()},
        "budget_cut_rate": _rate(drop.get("budget", 0), candidates_total),
        "low_cov_rate": _rate(drop.get("low_coverage", 0), candidates_total),
        "dup_rate": _rate(drop.get("duplicate", 0), candidates_total),
        "p50_ms_est": _round(dur_p50),
        "p95_ms_est": _round(dur_p95),
        "p50_ms_open": dur_p50_open,
        "p95_ms_open": dur_p95_open,
        "max_ms": agg["max_dur_ms"],
        "cold_n": int(agg["cold_n"]),
        "cold_max_ms": round(float(agg["cold_max_ms"]), 3) if agg["cold_n"] else None,
        "search_p50_ms_est": _round(search_p50),
        "search_p95_ms_est": _round(search_p95),
        "search_p50_ms_open": search_p50_open,
        "search_p95_ms_open": search_p95_open,
        "search_source": {"cache": int(agg["cache_n"]), "search": int(agg["search_n"]),
                          "cache_share": _rate(agg["cache_n"], int(agg["cache_n"]) + int(agg["search_n"]))},
        "cache_share": _rate(agg["cache_n"], int(agg["cache_n"]) + int(agg["search_n"])),
        "coverage_p50_est": _round(
            model.hist_percentile_est(agg["coverage_hist"], "coverage", 0.50), 3
        ),
        "low_coverage_rate": _rate(low_cov, coverage_total),
        "tier_funnel": tier,
        # R3 v2.3: numerator/denominator over eligible long/multiline raw detail
        # events only (semantically cleaned and legacy rows are reported apart).
        "long_query_low_cov": r3["low_cov"],
        "long_query_low_cov_rate": _rate(r3["low_cov"], r3["pool"]),
        "long_query_pool": r3["pool"],
        "long_query_cleaned": r3["cleaned"],
        "long_query_cleaned_flags": r3["cleaned_flags"],
        "long_query_legacy": r3["legacy"],
        "long_query_basis": "raw_detail",
        "repeat_query_n": int(agg["repeat_query_n"]),
        "repeat_query_rate": _rate(agg["repeat_query_n"], n),
        "ref_rows": int(agg["ref_rows"]),
        "ref_lexical_n": int(agg["ref_lexical_n"]),
        "ref_searched_n": int(agg["ref_searched_n"]),
        "ref_memories": ref_memories,
        "top_missing": top_missing,
        "n_terms": missing_occ_n,
        "corpus_missing": top_corpus_missing,
        "n_corpus_terms": sum(agg["corpus_missing"].values()),
        "template_missing_share": _rate(agg["template_missing_n"], missing_occ_n) if missing_occ_n else None,
        "multiline_events": multiline_n,
        "multiline_zero_hit": _rate(agg["multiline_zero_hit_n"], multiline_n) if multiline_n else None,
        "top_queries": [
            [h, t, c] for (h, t), c in sorted(agg["top_queries"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ],
    }


def _round(value: float | None, ndigits: int = 2) -> float | None:
    return None if value is None else round(float(value), ndigits)


def _is_multiline(event: model.RecallEvent) -> bool:
    """Template shape from the stored line count (query_trim is whitespace-folded)."""
    return model.is_template_shape(event.query_lines, event.query_trim)


def _r3_split(events: Sequence[model.RecallEvent]) -> dict[str, Any]:
    """R3 v2.3 buckets over raw detail events (classification lives in model.r3_bucket)."""
    events = [e for e in events if not e.matched_prefix]  # issue #1: sc excluded
    pool = low = cleaned = legacy = 0
    flags_dist: Counter[str] = Counter()
    for e in events:
        bucket = model.r3_bucket(e)
        if bucket == "other":
            continue
        if bucket == "cleaned":
            cleaned += 1
            for flag in model.used_flags(e):
                flags_dist[flag] += 1
            continue
        if bucket == "legacy":
            legacy += 1
            continue
        pool += 1
        if model.r3_low_cov(e):
            low += 1
    return {
        "pool": pool,
        "low_cov": low,
        "cleaned": cleaned,
        "cleaned_flags": dict(sorted(flags_dist.items())),
        "legacy": legacy,
    }


def _r3_notes(m: dict[str, Any], data: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    if m["long_query_cleaned"]:
        dist = " ".join(f"{k}={v}" for k, v in m["long_query_cleaned_flags"].items()) or "-"
        notes.append(
            f"R3 cleaned INFO: {m['long_query_cleaned']} long/multiline queries were semantically "
            f"cleaned ({dist}) -> excluded from the R3 rate"
        )
    if m["long_query_legacy"]:
        notes.append(
            f"legacy_events={m['long_query_legacy']} (long/multiline rows with query_used_len==0 "
            "and no flags) -> neither cleaned nor in the R3 denominator"
        )
    if data.get("r3_rolled_no_raw"):
        notes.append(
            f"R3 basis=raw_detail: {data['r3_rolled_no_raw']} rolled day(s) without raw rows "
            "cannot be classified (cleaned/legacy) and are left out of R3"
        )
    return notes


# --------------------------------------------------------------------------- #
# Q4 advice (also health verdict)
# --------------------------------------------------------------------------- #


def _r7_baseline(
    store: ObsStore, data: dict[str, Any], metrics: dict[str, Any]
) -> dict[str, Any]:
    """E11 baseline: env override > median of the 7 prior days' p50_est > window p50."""
    override = model.parse_r7_env_override()
    if override is not None:
        return {"source": "env", "baseline_ms": override, "days": 0}
    prior = model.day_range(model.add_days(data["to_day"], -8), model.add_days(data["to_day"], -1))
    rows = store.daily_rows(prior[0], prior[-1])
    p50s = []
    for row in rows:
        p50 = model.hist_percentile_est(row.get("dur_hist") or [], "dur", 0.50)
        if p50 is not None:
            p50s.append(p50)
    if len(p50s) >= 7:
        return {"source": "7d_median", "baseline_ms": round(statistics.median(p50s), 3),
                "days": len(p50s)}
    window_p50 = metrics.get("p50_ms_est")
    return {"source": "window_p50", "baseline_ms": window_p50, "days": len(p50s)}


def _parse_created(value: str) -> datetime | None:
    """Parse main-store ``created_at`` (ISO8601, usually ``+00:00``); None if unusable."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _r8_eval(main_store: Any, data: dict[str, Any]) -> dict[str, Any]:
    """R8 v2.3 dead-memory evaluation (callers gate on live windows + main_store).

    Candidate set: non-raw_turn live rows with ``created_at <= now - r8_grace_days``.
    Denominator: live non-raw_turn rows (``< r8_dead_min`` -> no flag, notes only).
    raw_turn rows are INFO only: they are reclaimed by the retention window.
    """
    T = model.THRESHOLDS
    grace = int(T["r8_grace_days"])
    now = data["now"]
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=grace)
    detailed = getattr(main_store, "live_rows_detailed", None)
    rows = detailed() if callable(detailed) else main_store.live_rows()
    raw_turn = [r for r in rows if getattr(r, "kind", "") == "raw_turn"]
    non_raw = [r for r in rows if getattr(r, "kind", "") != "raw_turn"]
    eligible = []
    for row in non_raw:
        created = _parse_created(getattr(row, "created_at", ""))
        if created is None or created <= cutoff:  # unknown age counts as old
            eligible.append(row)
    seen_ids = set(data["memory_day"])
    dead = [row for row in eligible if row.id not in seen_ids]
    denom = len(non_raw)
    ratio = _rate(len(dead), denom)
    below_min = denom < int(T["r8_dead_min"])
    flagged = (not below_min) and (
        len(dead) >= int(T["r8_dead_min"]) or ratio >= T["r8_dead_ratio"]
    )
    return {
        "raw_turn_live": len(raw_turn),
        "live_non_raw": denom,
        "eligible": len(eligible),
        "dead": len(dead),
        "ratio": ratio,
        "grace_days": grace,
        "cutoff": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "below_denominator_min": below_min,
        "flagged": flagged,
        "dead_rows": dead,
    }


def _r8_public(r8: dict[str, Any] | None) -> dict[str, Any] | None:
    """Health-facing R8 block (no row payloads)."""
    if r8 is None:
        return None
    return {k: v for k, v in r8.items() if k != "dead_rows"}


def advice(
    store: ObsStore,
    window: str = "7d",
    *,
    now: datetime | None = None,
    main_store: Any = None,
    origins: Sequence[str] | None = None,
    _data: dict[str, Any] | None = None,
    _r8: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = _data if _data is not None else collect(store, window, now=now, origins=origins)
    m = _summary_metrics(data["agg"], data["search_events"])
    T = model.THRESHOLDS
    n = m["events"]
    out: dict[str, Any] = {
        "kind": "advice",
        "window": window,
        "from_day": data["from_day"],
        "to_day": data["to_day"],
        "events": n,
        "raw_days": data["raw_day_count"],
        "rolled_days": len(data["rolled_days"]),
        "items": [],
        "notes": [],
        "status": "ok",
    }
    # E29-3: ref(proxy) is not trustworthy yet on real room queries (whole-message
    # queries make lexical_reuse ~always true), so the ref-driven rules are off
    # until the v2 proxy (assistant-side text, query-word exclusion, df<=5%) lands.
    ref_rules_disabled = ("R6", "R9")
    out["ref_rules_disabled"] = list(ref_rules_disabled)
    live_window = "live" in data["origins"]
    if not live_window:
        out["live_only_rules_skipped"] = ["R8", "R9"]
    out["notes"].extend(_r3_notes(m, data))
    # R3 v2.3 buckets in machine-readable form (same numbers as health/R3 measured).
    out["r3_split"] = {
        "basis": m["long_query_basis"],
        "pool": m["long_query_pool"],
        "low_cov": m["long_query_low_cov"],
        "rate": m["long_query_low_cov_rate"],
        "cleaned": m["long_query_cleaned"],
        "cleaned_flags": m["long_query_cleaned_flags"],
        "legacy": m["long_query_legacy"],
        "rolled_days_no_raw": int(data.get("r3_rolled_no_raw", 0)),
    }
    if n < int(T["min_events"]):
        out["status"] = "insufficient_window"
        out["min_events"] = int(T["min_events"])
        return out

    def add(rule: str, trigger: str, measured: Any, threshold: Any, knob: str, evidence: Any, verify: str) -> None:
        out["items"].append({
            "rule": rule, "trigger": trigger, "measured": measured, "threshold": threshold,
            "knob": knob, "evidence": evidence, "verify_cmd": verify,
        })

    # R1 budget cuts concentrated in one tier
    budget = m["drop_reason"].get("budget", 0)
    tiers = m["tier_funnel"]
    total_cut = sum(int(t.get("budget") or 0) for t in tiers.values())
    top_tier = max(tiers.items(), key=lambda kv: int(kv[1].get("budget") or 0))[0] if tiers else ""
    concentration = _rate(int(tiers.get(top_tier, {}).get("budget") or 0), total_cut)
    if m["budget_cut_rate"] >= T["r1_budget_cut_rate"] and concentration >= T["r1_concentration"]:
        add("R1", "budget_cut_rate", {"rate": m["budget_cut_rate"], "budget": budget,
                                      "candidates": m["candidates_total"],
                                      "candidates_source": "tier_funnel",
                                      "top_tier": top_tier, "concentration": concentration},
            T["r1_budget_cut_rate"],
            "raise that tier's budget or relax min_coverage",
            {"tier": top_tier, "budget_cut": int(tiers.get(top_tier, {}).get("budget") or 0),
             "per_tier_cut": {k: int(v.get("budget") or 0) for k, v in tiers.items()}},
            "python -m core.obs.cli health --window 24h")

    # R2 low coverage / vocabulary gap
    top10 = [t for t, _ in m["top_missing"][:10]]
    zero_df = None
    if main_store is not None:
        try:
            zero_df = sum(1 for t in top10 if not _term_in_main_store(main_store, t))
        except Exception:
            zero_df = None
    template_share = m.get("template_missing_share") or 0.0
    ok_zero_df = zero_df is not None and zero_df >= int(T["r2_zero_df_top10_min"])
    if m["low_cov_rate"] >= T["r2_low_cov_rate"] and (ok_zero_df or template_share >= T["r2_template_top10_ratio"]):
        add("R2", "low_coverage_rate", {"rate": m["low_cov_rate"], "low_coverage": m["drop_reason"].get("low_coverage", 0),
                                        "candidates": m["candidates_total"],
                                        "zero_df_top10": zero_df, "template_missing_share": template_share},
            T["r2_low_cov_rate"],
            "clean the query or extend stopwords / synonyms",
            {"top_missing": m["top_missing"][:5]},
            "python -m core.obs.cli health --window 24h")

    # R3 template query
    if (m["long_query_low_cov_rate"] >= T["r3_long_query_low_cov"]
            or (m.get("multiline_zero_hit") is not None
                and m["multiline_zero_hit"] >= T["r3_multiline_zero_hit"])):
        samples = [
            {"query_hash": e.query_hash, "query_len": e.query_len, "ts": e.ts,
             "count": e.count, "candidates": e.candidates}
            for e in sorted(
                (e for e in data["search_events"] if model.r3_bucket(e) == "eligible"),
                key=lambda e: (-e.query_len, e.ts),
            )[:3]
        ]
        add("R3", "long_query_low_cov_rate",
            {"long_query_low_cov_rate": m["long_query_low_cov_rate"],
             "long_query_low_cov": m["long_query_low_cov"],
             "long_query_pool": m["long_query_pool"],
             "long_query_cleaned": m["long_query_cleaned"],
             "long_query_legacy": m["long_query_legacy"],
             "multiline_zero_hit": m.get("multiline_zero_hit")},
            T["r3_long_query_low_cov"],
            "trim / de-template the prefetch query (use the last user turn)",
            samples,
            "python -m core.obs.cli bad-queries --window 7d")

    # R4 repeat query
    if m["repeat_query_rate"] >= T["r4_repeat_query_rate"]:
        rep = _repeat_split(data["search_events"])
        add("R4", "repeat_query_rate", {"rate": m["repeat_query_rate"], "n": m["repeat_query_n"],
                                        "zero_hit": rep["zero_hit"], "hit_rate": rep["hit_rate"]},
            T["r4_repeat_query_rate"],
            "split the cause: zero_hit high -> recall problem, hit high -> injection not sticking (check ref)",
            {"repeated": rep, "top_queries": m["top_queries"]},
            "python -m core.obs.cli health --window 7d")

    # R5 duplicate-heavy layers
    if m["dup_rate"] >= T["r5_dup_rate"]:
        add("R5", "dup_rate", {"rate": m["dup_rate"], "duplicate": m["drop_reason"].get("duplicate", 0),
                               "candidates": m["candidates_total"],
                               "candidates_source": "tier_funnel"},
            T["r5_dup_rate"],
            "dedupe across tiers before the merge",
            {"per_tier_dup": {k: int(v.get("dup") or 0) for k, v in tiers.items()}},
            "python -m core.obs.cli health --window 24h")

    # R6 injection not sticking (+ E6 dedup_empty note)
    dedup_note = m["dedup_empty_rate"] >= T["r6_dedup_empty_note"]
    if (
        "R6" not in ref_rules_disabled
        and m["injected_n"] >= T["r6_injected_min"]
        and _rate(m["ref_rows"], m["injected_n"]) < T["r6_ref_ratio"]
        and m["zero_hit_rate"] <= T["r6_zero_hit_max"]
    ):
        add("R6", "ref(proxy)/injected", {"ref_proxy_rows": m["ref_rows"], "injected": m["injected_n"],
                                          "ratio": _rate(m["ref_rows"], m["injected_n"]),
                                          "zero_hit_rate": m["zero_hit_rate"],
                                          "dedup_empty_rate": m["dedup_empty_rate"]},
            T["r6_ref_ratio"],
            "check injection placement / item cap / snippet length",
            {"injected_avg": m["injected_avg"]},
            "python -m core.obs.cli health --window 7d")
    if m.get("p95_ms_open"):
        out["notes"].append(
            "p95_est is a lower bound (open bucket); R7 non-firing is not evidence of health"
        )
    if dedup_note:
        out["notes"].append(
            f"dedup_empty_rate={m['dedup_empty_rate']} >= {T['r6_dedup_empty_note']}: "
            "candidates fully claimed by already_injected (not a recall miss) -> "
            "check anchor landing and re-injection after compression"
        )

    # R7 latency (E11 relative baseline)
    if n >= int(T["r7_min_events"]) and m["p95_ms_est"] is not None:
        base = _r7_baseline(store, data, m)
        p95 = float(m["p95_ms_est"])
        if base["source"] == "env":
            triggered = p95 >= float(base["baseline_ms"])
            threshold = float(base["baseline_ms"])
            ratio = round(p95 / dist_floor(base["baseline_ms"]), 2) if base["baseline_ms"] else None
        else:
            bl = base["baseline_ms"]
            triggered = bool(bl) and p95 >= T["r7_ratio"] * float(bl)
            threshold = round(T["r7_ratio"] * float(bl), 2) if bl else None
            ratio = round(p95 / float(bl), 2) if bl else None
        ms = {"searched": 0.0}
        for k, v in tiers.items():
            ms[k] = float(v.get("ms_sum") or 0.0)
        total_ms = sum(float(v.get("ms_sum") or 0.0) for v in tiers.values()) or 1.0
        top_ms_tier = max(
            ((k, float(v.get("ms_sum") or 0.0)) for k, v in tiers.items()),
            key=lambda kv: kv[1], default=("", 0.0),
        )
        if triggered:
            add("R7", "p95_ms_est", {"p95_ms_est": p95, "p50_ms_est": m["p50_ms_est"],
                                     "baseline_source": base["source"],
                                     "baseline_ms": base["baseline_ms"], "ratio": ratio,
                                     "ratio_threshold": T["r7_ratio"]},
                threshold,
                "slowest tier first: raise its budget/coverage work or shrink its scope",
                {"slowest_tier": top_ms_tier[0], "ms_sum": top_ms_tier[1],
                 "ms_sum_share": _rate(top_ms_tier[1], total_ms)},
                "python -m core.obs.cli health --window 24h")

    # R8 dead memories (candidates only, never auto-deleted; live windows only:
    # "dead" is a statement about the live ledger, not about replay rows).
    # v2.3: candidates are non-raw_turn live rows older than r8_grace_days;
    # denominator = live non-raw_turn rows (below r8_dead_min -> notes only);
    # raw_turn rows are an INFO line (reclaimed by retention, not by this review).
    if main_store is not None and live_window:
        try:
            r8 = _r8 if _r8 is not None else _r8_eval(main_store, data)
            out["notes"].append(
                f"raw_turn live={r8['raw_turn_live']} "
                "(not counted as dead; reclaimed by the retention window)"
            )
            if r8["below_denominator_min"]:
                out["notes"].append(
                    f"R8 not flagged: live non-raw_turn={r8['live_non_raw']} < r8_dead_min="
                    f"{int(T['r8_dead_min'])} (dead={r8['dead']}, eligible={r8['eligible']})"
                )
            elif r8["flagged"]:
                add("R8", "dead_memories",
                    {"dead": r8["dead"], "live": r8["live_non_raw"], "eligible": r8["eligible"],
                     "ratio": r8["ratio"], "grace_days": r8["grace_days"], "cutoff": r8["cutoff"],
                     "raw_turn_live": r8["raw_turn_live"]},
                    {"min": int(T["r8_dead_min"]), "ratio": T["r8_dead_ratio"]},
                    "review candidate dead memories (never auto-delete)",
                    [{"id": row.id, "text": row.text[:40]} for row in r8["dead_rows"][:20]],
                    "python -m core.obs.cli advice --window 7d")
        except Exception as exc:  # main store optional
            out["notes"].append(f"R8 skipped: main store unavailable ({type(exc).__name__})")

    # R9 redundant (injected a lot, never referenced)
    noisy = [
        {"memory_id": mid, "injected_n": rec["injected_n"], "ref_n": rec["ref_n"]}
        for mid, rec in data["memory_day"].items()
        if rec["injected_n"] >= int(T["r9_injected_min"]) and rec["ref_n"] == 0
    ] if live_window and "R9" not in ref_rules_disabled else []
    if live_window and "R9" not in ref_rules_disabled and len(noisy) >= int(T["r9_redundant_min"]):
        add("R9", "redundant_memories", {"redundant": len(noisy), "injected_min": int(T["r9_injected_min"])},
            int(T["r9_redundant_min"]),
            "down-weight or merge candidates (ref is a proxy signal, not a verdict)",
            sorted(noisy, key=lambda x: -x["injected_n"])[:20],
            "python -m core.obs.cli why-memory <id> --window 7d")

    return out


def dist_floor(value: float) -> float:
    return float(value) if value else EPS


def _term_in_main_store(main_store: Any, term: str) -> bool:
    """True when at least one live row's text contains the term (df > 0)."""
    rows = main_store.live_rows()
    return any(term in (row.text or "").lower() for row in rows)


def _len_bucket(n: int) -> str:
    if n <= 20:
        return "≤20"
    if n <= 80:
        return "20-80"
    if n <= 200:
        return "80-200"
    if n <= 600:
        return "200-600"
    return ">600"


def _repeat_split(events: Sequence[model.RecallEvent]) -> dict[str, Any]:
    seen: set[tuple[str, str]] = set()
    rep = []
    for e in events:
        key = (e.session_id, e.query_hash)
        if key in seen:
            rep.append(e)
        else:
            seen.add(key)
    return {
        "n": len(rep),
        "hit_rate": _rate(sum(1 for e in rep if e.count > 0), len(rep)),
        "zero_hit": _rate(sum(1 for e in rep if e.count == 0 and e.candidates == 0), len(rep)),
    }


# --------------------------------------------------------------------------- #
# Q1 health
# --------------------------------------------------------------------------- #


def health(
    store: ObsStore,
    window: str = "24h",
    *,
    now: datetime | None = None,
    main_store: Any = None,
    origins: Sequence[str] | None = None,
) -> dict[str, Any]:
    data = collect(store, window, now=now, origins=origins)
    m = _summary_metrics(data["agg"], data["search_events"], data["memory_day"])
    # -- issue #1: template short-circuit block ---------------------------------
    sc_counter = data["agg"]["shortcircuit_prefix"]
    sc_top = dict(sorted(sc_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:16])
    sc_other = sum(v for k, v in sc_counter.items() if k not in sc_top)
    if sc_other:
        sc_top["_other"] = sc_other
    sc_n = int(data["agg"]["shortcircuit_n"])
    shortcircuit = {
        "n": sc_n,
        "rate": _rate(sc_n, m["events"]),
        "prefixes": sc_top,
    }
    empty_n_effective = int(m["empty_n"]) - sc_n
    # -- issue #3: scoring implementation distribution (raw events) ------------
    impl_counter = data["agg"]["impl"]
    impl_block: dict[str, int] = {
        ("unset" if v == "" else v): int(impl_counter.get(v, 0)) for v in model.IMPLS
    }
    for k, v in impl_counter.items():
        if k not in model.IMPLS:
            impl_block[str(k) or "unset"] = int(v)
    # -- issue #1 (contract C3): tokenizer branch distribution (raw events) ----
    tb_counter = data["agg"]["tokenizer_branch"]
    tb_block: dict[str, int] = {
        ("unset" if v == "" else v): int(tb_counter.get(v, 0))
        for v in model.TOKENIZER_BRANCHES
    }
    for k, v in tb_counter.items():
        if k not in model.TOKENIZER_BRANCHES:
            tb_block[str(k) or "unset"] = int(v)
    # -- issue #2: delivery block (three states, never NULL-as-0) ------------
    dl = data["agg"]["delivery"]
    recorded_n = int(dl["recorded"])
    delivered_n = int(dl["delivered"])
    delivery = {
        "covered_events": delivered_n + int(dl["undelivered"]),
        "delivered_n": delivered_n,
        "undelivered_n": int(dl["undelivered"]),
        "recorded_n": recorded_n,
        "missing_n": int(dl["missing"]),
        "injected_sum": int(dl["injected_sum"]),
        "zero_n": int(dl["zero_n"]),
        "avg_per_recorded": (dl["injected_sum"] / recorded_n) if recorded_n else None,
        "detail_coverage": (recorded_n / delivered_n) if delivered_n else None,
        "uncovered_events": int(data["agg"].get("delivery_uncovered", 0)),
    }
    # -- issue #2: exact quantiles only when the window has no rolled day ----
    if data["rolled_days"]:
        p50_exact = p95_exact = s_p50_exact = s_p95_exact = None
        exact_n: int | None = None
        exact_basis = "none"
        exact_note = "rolled_days_in_window"
    else:
        # issue #2 exact population; issue #1: template short-circuits are
        # excluded as well (cold starts and matched_prefix != "").
        pop = [e for e in data["events"] if not e.cold_start and not e.matched_prefix]
        durs = [float(e.duration_ms) for e in pop]
        srs = [float(e.search_ms) for e in pop]
        p50_exact = _round(model.linear_quantile(durs, 0.50), 3)
        p95_exact = _round(model.linear_quantile(durs, 0.95), 3)
        s_p50_exact = _round(model.linear_quantile(srs, 0.50), 3)
        s_p95_exact = _round(model.linear_quantile(srs, 0.95), 3)
        exact_n = len(pop)
        exact_basis = "raw"
        exact_note = ""
    r8 = None
    if main_store is not None and "live" in data["origins"]:
        try:
            r8 = _r8_eval(main_store, data)
        except Exception:
            r8 = None
    adv = advice(store, window, now=now, main_store=main_store, origins=origins,
                 _data=data, _r8=r8)
    flagged = [it["rule"] for it in adv.get("items", [])]
    if adv["status"] == "insufficient_window":
        verdict = f"insufficient_window (events={adv['events']} < {adv['min_events']})"
    elif flagged:
        verdict = f"{len(flagged)} items flagged -> see Q4 ({', '.join(flagged)})"
    else:
        verdict = "clean"
    return {
        "kind": "health",
        "window": window,
        "from_day": data["from_day"],
        "to_day": data["to_day"],
        "now": data["now"].astimezone().strftime("%Y-%m-%d %H:%M"),
        "raw_days": data["raw_day_count"],
        "rolled_days": len(data["rolled_days"]),
        "origins": data["origins"],
        "events": m["events"],
        "ok_n": m["ok_n"],
        "empty_n": m["empty_n"],
        "empty_n_effective": empty_n_effective,
        "shortcircuit": shortcircuit,
        "impl": impl_block,
        "tokenizer_branch": tb_block,
        "error_n": m["error_n"],
        "error_rate": m["error_rate"],
        "hit_rate": m["hit_rate"],
        "zero_hit_n": m["zero_hit_n"],
        "zero_hit_rate": m["zero_hit_rate"],
        "dedup_empty_n": m["dedup_empty_n"],
        "dedup_empty_rate": m["dedup_empty_rate"],
        "latency_ms": {"p50_est": m["p50_ms_est"], "p95_est": m["p95_ms_est"], "max": m["max_ms"],
                       "p50_open": m["p50_ms_open"], "p95_open": m["p95_ms_open"],
                       "p50_exact": p50_exact, "p95_exact": p95_exact,
                       "exact_n": exact_n, "exact_basis": exact_basis,
                       "exact_note": exact_note},
        "search_ms": {"p50_est": m["search_p50_ms_est"], "p95_est": m["search_p95_ms_est"],
                      "p50_open": m["search_p50_ms_open"], "p95_open": m["search_p95_ms_open"],
                      "p50_exact": s_p50_exact, "p95_exact": s_p95_exact},
        "quantile_method": "linear(k=q*(n-1))",
        "delivery": delivery,
        "cold_start": {"n": m["cold_n"], "max": m["cold_max_ms"]},
        "search_source": {"cache": m["search_source"]["cache"], "search": m["search_source"]["search"],
                          "cache_share": m["cache_share"]},
        "coverage": {"p50_est": m["coverage_p50_est"], "low_rate": m["low_coverage_rate"]},
        "injected": {"rows": m["injected_n"], "events": m["events"], "avg": m["injected_avg"]},
        "drop_reason": m["drop_reason"],
        "tier_funnel": m["tier_funnel"],
        "top_missing": m["top_missing"],
        "n_terms": m["n_terms"],
        "template_missing_share": m["template_missing_share"],
        "long_query_low_cov": m["long_query_low_cov"],
        "long_query_low_cov_rate": m["long_query_low_cov_rate"],
        "long_query_pool": m["long_query_pool"],
        "long_query_cleaned": m["long_query_cleaned"],
        "long_query_cleaned_flags": m["long_query_cleaned_flags"],
        "long_query_legacy": m["long_query_legacy"],
        "long_query_basis": m["long_query_basis"],
        "long_query_rolled_days_no_raw": int(data.get("r3_rolled_no_raw", 0)),
        "dead_memories": _r8_public(r8),
        "multiline_n": m["multiline_events"],
        "multiline_zero_hit": m["multiline_zero_hit"],
        "repeat_query": {"n": m["repeat_query_n"], "rate": m["repeat_query_rate"],
                         "top": m["top_queries"]},
        "corpus_missing": m["corpus_missing"],
        "n_corpus_terms": m["n_corpus_terms"],
        "ref_proxy": {"lexical_reuse": m["ref_lexical_n"],
                      "searched_again": m["ref_searched_n"],
                      "memories_touched": m["ref_memories"]},
        "obs_health": {
            "size_bytes": store.size_bytes(),
            "page_bytes": store.page_bytes(),
            "last_rollup_day": store.get_meta("last_rollup_day", ""),
            "last_cleanup_at": store.get_meta("last_cleanup_at", ""),
            "last_cleanup_error": store.get_meta("last_cleanup_error", ""),
            "cap_overflow": (store.get_meta("cap_overflow", "0") or "0") == "1",
        },
        "flags": flagged,
        "verdict": verdict,
    }


# --------------------------------------------------------------------------- #
# join-claims (issue #2, claim 2): recall_event <-> injection_ledger join
# --------------------------------------------------------------------------- #

ALIGN_MODES = ("delivered_at", "ts")
JOIN_DEFAULT_TOLERANCE_S = 120
JOIN_MAX_TOLERANCE_S = 3600
JOIN_SAMPLE_LIMIT = 20
ALIGN_TS_WARNING = (
    "WARNING: --align ts uses search time, not delivery time; "
    "zero-injection may be a clock-basis artifact"
)


def join_claims(
    store: ObsStore,
    window: str = "7d",
    *,
    now: datetime | None = None,
    main_store: Any = None,
    origins: Sequence[str] | None = None,
    align: str = "delivered_at",
    tolerance_s: int = JOIN_DEFAULT_TOLERANCE_S,
    session: str | None = None,
) -> dict[str, Any]:
    """Join each recall_event's expected injected ids against injection_ledger.

    Clock basis (frozen): obs ``ts`` is the search time, ``delivered_at`` the
    delivery time, ``injection_ledger.injected_at`` the claim time. The default
    align is ``delivered_at`` (``--align ts`` is an explicit degraded mode that
    sets ``align_warning``). A claim matches when a ledger row exists for the
    same ``(session_id, memory_id)`` and
    ``|injected_at - aligned_ts| <= tolerance_s`` (parsed UTC instants, never
    string comparison).

    Expected ids: ``injected_ids`` when ``injected IS NOT NULL``; a legacy row
    (``injected IS NULL``) falls back to the ids in ``items_json``. Rows with
    no expected ids (``injected=0`` / ``injected_ids='[]'`` / empty items) are
    counted in ``skipped_no_ids``. Rolled days with no raw rows are counted in
    ``rolled_no_raw_days`` and skipped (no error).
    """
    if align not in ALIGN_MODES:
        raise ValueError(f"align must be one of {ALIGN_MODES}, got {align!r}")
    tol = max(0, min(int(tolerance_s), JOIN_MAX_TOLERANCE_S))
    now = now or store._now()
    origin_list = tuple(origins) if origins else ("live",)
    live_only = origin_list == ("live",)
    first, last, _hours = model.window_bounds(now, window)
    days = model.day_range(first, last)
    rolled = store.rolled_days(first, last) if live_only else set()
    raw_events = store.raw_events_between(first, last, origins=origin_list)
    raw_days = {e.day for e in raw_events}
    rolled_no_raw_days = sum(1 for d in days if d in rolled and d not in raw_days)
    events = [e for e in raw_events if not session or e.session_id == session]

    out: dict[str, Any] = {
        "window": window,
        "align": align,
        "tolerance_s": tol,
        "align_warning": ALIGN_TS_WARNING if align == "ts" else None,
        "events": len(events),
        "delivered": 0,
        "undelivered": 0,
        "skipped_no_time": 0,
        "joinable": 0,
        "skipped_no_ids": 0,
        "matched": 0,
        "partial": 0,
        "zero_claim": 0,
        "rolled_no_raw_days": rolled_no_raw_days,
        "main_claims_table_missing": False,
        "samples": [],
    }
    claims: dict[tuple[str, str], list[datetime]] = {}
    if main_store is None:
        out["main_claims_table_missing"] = True
    elif events:
        claims = main_store.claims_for_sessions([e.session_id for e in events])
        out["main_claims_table_missing"] = bool(
            getattr(main_store, "claims_table_missing", False)
        )
    samples: list[dict[str, Any]] = []
    for e in events:
        delivered_at = getattr(e, "delivered_at", None)
        if delivered_at:
            out["delivered"] += 1
        else:
            out["undelivered"] += 1
        aligned = model.parse_utc_ts(delivered_at if align == "delivered_at" else e.ts)
        if aligned is None:
            out["skipped_no_time"] += 1
            continue
        if getattr(e, "injected", None) is not None:
            ids = [str(x) for x in (e.injected_ids or [])]
        else:
            # legacy fallback: injected_ids may predate the detail columns
            ids = [str(it.get("id")) for it in (e.items or []) if it.get("id")]
        ids = [x for x in dict.fromkeys(ids) if x]
        if not ids:
            out["skipped_no_ids"] += 1
            continue
        out["joinable"] += 1
        hits = 0
        for mid in ids:
            stamps = claims.get((e.session_id, mid), [])
            if any(abs((c - aligned).total_seconds()) <= tol for c in stamps):
                hits += 1
        if hits == len(ids):
            out["matched"] += 1
        elif hits > 0:
            out["partial"] += 1
        else:
            out["zero_claim"] += 1
        if hits < len(ids) and len(samples) < JOIN_SAMPLE_LIMIT:
            samples.append({
                "event_id": getattr(e, "event_id", None),
                "session_id": e.session_id,
                "ts": e.ts,
                "delivered_at": delivered_at,
                "expected": len(ids),
                "matched": hits,
                "zero": hits == 0,
            })
    out["samples"] = samples
    return out


# --------------------------------------------------------------------------- #
# Q2 why-memory / why-query
# --------------------------------------------------------------------------- #


def why_memory(
    store: ObsStore,
    memory_id: str,
    window: str = "7d",
    *,
    now: datetime | None = None,
    session: str | None = None,
    main_store: Any = None,
    origins: Sequence[str] | None = None,
) -> dict[str, Any]:
    data = collect(store, window, now=now, origins=origins)
    events = [e for e in data["events"] if not session or e.session_id == session]
    exists = None
    rare: list[str] = []
    if main_store is not None:
        try:
            row = main_store.get(memory_id)
            exists = bool(row is not None and not row.superseded_by)
            from .api import rare_terms_from_main  # lazy: avoids import cycle at module load

            rare = rare_terms_from_main(main_store, row.text if row is not None else "", 8)
        except Exception:
            exists = None

    matched = [e for e in events if _memory_matched(e, memory_id)]
    injected = [e for e in events if _memory_injected(e, memory_id)]
    tier_searched = [e for e in events if any(int(t.get("searched") or 0) > 0 for t in e.tiers)]
    searched_by_tier: Counter[str] = Counter()
    for e in events:
        for t in e.tiers:
            if int(t.get("searched") or 0) > 0:
                searched_by_tier[str(t.get("tier") or "")] += 1
    kept_not_injected = len(matched) - len(injected)
    refs = [r for r in data["refs"] if str(r.get("memory_id") or "") == memory_id]
    covs = [float(it["coverage"]) for e in injected for it in e.items if str(it.get("id")) == memory_id]
    tiers_injected = [str(it.get("tier") or "") for e in injected for it in e.items if str(it.get("id")) == memory_id]
    low_drop = sum(int(t.get("dropped_low_coverage") or 0) for e in events for t in e.tiers)
    dup_drop = sum(int(t.get("dropped_duplicate") or 0) for e in events for t in e.tiers)
    budget_drop = sum(int(t.get("budget_cut") or 0) for e in events for t in e.tiers)
    top_missing = [t for t, _ in _summary_metrics(data["agg"], events)["top_missing"]]
    rare_hit = [t for t in rare if t in top_missing]

    steps = [
        {"step": 1, "name": "exists_live", "n": len(events) if exists is None else (len(events) if exists else 0),
         "note": "main store: live row" if exists is not None else "main store unavailable"},
        {"step": 2, "name": "tier_searched", "n": len(tier_searched),
         "note": ",".join(f"{k}={v}" for k, v in sorted(searched_by_tier.items()))},
        {"step": 3, "name": "term_matched", "n": len(matched),
         "note": ("matched ids in items/matched_ids (per-memory drop attribution is event-level only)"
                  if matched else
                  f"never matched; rare_terms={rare} top_missing_intersection={rare_hit}")},
        {"step": 4, "name": "survived_relevance", "n": len(matched),
         "note": f"event-level drops: low_coverage={low_drop} duplicate={dup_drop}"},
        {"step": 5, "name": "survived_budget", "n": len(matched),
         "note": f"event-level budget_cut={budget_drop}"},
        {"step": 6, "name": "claim_allowed", "n": len(injected),
         "note": f"already_injected(claimed elsewhere)={max(0, kept_not_injected)}"},
        {"step": 7, "name": "injected", "n": len(injected),
         "note": (f"tier={tiers_injected[-1] if tiers_injected else ''} "
                  f"avg_coverage={round(sum(covs) / len(covs), 3) if covs else None}")},
        {"step": 8, "name": "ref(proxy)", "n": len(refs),
         "note": ",".join(f"{k}={v}" for k, v in Counter(str(r.get('signal')) for r in refs).items()) or "-"},
    ]
    reason = ""
    if not matched:
        reason = "not_reached: term_matched (vocabulary/alias gap)" + (
            f"; missing terms overlap: {rare_hit}" if rare_hit else ""
        )
    elif kept_not_injected > 0:
        reason = "claim_allowed (already injected in session)"
    return {
        "kind": "why-memory",
        "memory_id": memory_id,
        "window": window,
        "session": session,
        "events_considered": len(events),
        "steps": steps,
        "not_reached_reason": reason,
        "rare_terms": rare,
        "rare_in_top_missing": rare_hit,
        "advice": (
            "vocabulary/alias gap: extend synonyms or stopwords for the missing terms"
            if not matched else
            ("budget cut: raise the tier budget" if budget_drop else
             "already injected: check anchor landing" if kept_not_injected else
             "injecting; ref(proxy)=0 means the model may not be using it (proxy only)")
        ),
    }


def why_query(
    store: ObsStore,
    query: str | None = None,
    *,
    query_hash: str | None = None,
    window: str = "7d",
    now: datetime | None = None,
    session: str | None = None,
    origins: Sequence[str] | None = None,
) -> dict[str, Any]:
    data = collect(store, window, now=now, origins=origins)
    target = query_hash or (model.query_hash(model.norm_query(query or "")) if query else None)
    events = [
        e for e in data["events"]
        if (not session or e.session_id == session) and (target is None or e.query_hash == target)
    ]
    m = _summary_metrics(_agg_events(events, data["refs"]), events)
    hit = sum(1 for e in events if e.count > 0)
    steps = [
        {"step": 1, "name": "existing", "n": len(events), "note": f"query_hash={target}"},
        {"step": 2, "name": "tier_searched", "n": sum(1 for e in events if any(int(t.get('searched') or 0) > 0 for t in e.tiers)),
         "note": f"query_terms~median={int(statistics.median([e.query_terms for e in events])) if events else 0} hit_rate={_rate(hit, len(events))}"},
        {"step": 3, "name": "term_matched", "n": sum(1 for e in events if e.candidates > 0),
         "note": f"candidates_total={m['candidates_event_total']}"},
        {"step": 4, "name": "survived_relevance", "n": sum(1 for e in events if e.candidates > 0),
         "note": f"low_coverage={m['drop_reason'].get('low_coverage', 0)} duplicate={m['drop_reason'].get('duplicate', 0)}"},
        {"step": 5, "name": "survived_budget", "n": sum(1 for e in events if e.candidates > 0),
         "note": f"budget={m['drop_reason'].get('budget', 0)}"},
        {"step": 6, "name": "claim_allowed", "n": sum(1 for e in events if e.count > 0),
         "note": f"already_injected={m['drop_reason'].get('already_injected', 0)}"},
        {"step": 7, "name": "injected", "n": hit,
         "note": f"avg={m['injected_avg']} p50_coverage_est={m['coverage_p50_est']}"},
        {"step": 8, "name": "ref(proxy)", "n": m["ref_rows"], "note": "-"},
    ]
    return {
        "kind": "why-query",
        "query": (query or "")[:200],
        "query_hash": target,
        "window": window,
        "events_considered": len(events),
        "steps": steps,
        "zero_hit_rate": m["zero_hit_rate"],
        "dedup_empty_rate": m["dedup_empty_rate"],
        "top_missing": m["top_missing"][:5],
        "advice": (
            "no events in window for this query" if not events else
            "budget cut in the top tier" if m["budget_cut_rate"] >= model.THRESHOLDS["r1_budget_cut_rate"] else
            "zero_hit: vocabulary gap / template noise" if m["zero_hit_rate"] >= 0.5 else
            "recall works; check injection placement and ref(proxy)"
        ),
    }


def _memory_matched(e: model.RecallEvent, memory_id: str) -> bool:
    if any(str(it.get("id")) == memory_id for it in e.items):
        return True
    for t in e.tiers:
        if memory_id in (t.get("matched_ids") or []):
            return True
    return False


def _memory_injected(e: model.RecallEvent, memory_id: str) -> bool:
    return any(str(it.get("id")) == memory_id for it in e.items)


# --------------------------------------------------------------------------- #
# Q3 bad-queries
# --------------------------------------------------------------------------- #


def _bucket_metrics(events: Sequence[model.RecallEvent]) -> dict[str, Any]:
    agg = _agg_events(events, [])
    m = _summary_metrics(agg, events)
    return {
        "n": len(events),
        "hit_rate": m["hit_rate"],
        "zero_hit": m["zero_hit_rate"],
        "cov_p50_est": m["coverage_p50_est"],
        "budget_cut_rate": m["budget_cut_rate"],
        "dup_rate": m["dup_rate"],
        "long_query_share": _rate(sum(1 for e in events if e.query_len > model.THRESHOLDS["long_query_chars"]), len(events)),
    }


def bad_queries(
    store: ObsStore,
    window: str = "7d",
    *,
    now: datetime | None = None,
    session: str | None = None,
    origins: Sequence[str] | None = None,
) -> dict[str, Any]:
    data = collect(store, window, now=now, origins=origins)
    events = [e for e in data["search_events"] if not session or e.session_id == session]
    T = model.THRESHOLDS

    def dim(name: str, buckets: list[tuple[str, list[model.RecallEvent]]]) -> list[dict[str, Any]]:
        out = []
        for label, evs in buckets:
            rec = _bucket_metrics(evs)
            rec["bucket"] = label
            # E23-2: flag is a judgement and keeps the min_events gate; low_sample
            # tells the reader a strong-looking but under-sampled bucket is not flagged.
            rec["low_sample"] = rec["n"] < int(T["min_events"])
            rec["flag"] = bool(rec["n"] >= int(T["min_events"]) and (
                rec["zero_hit"] >= 0.5 or rec["hit_rate"] <= 0.4
            ))
            out.append(rec)
        return out

    # E29-2: real room queries are 587-1556 chars, so the top bucket is split
    len_preds = [
        ("≤20", lambda n: n <= 20),
        ("20-80", lambda n: 20 < n <= 80),
        ("80-200", lambda n: 80 < n <= 200),
        ("200-600", lambda n: 200 < n <= 600),
        (">600", lambda n: n > 600),
    ]
    by_len = [(label, [e for e in events if pred(e.query_len)]) for label, pred in len_preds]
    multiline = [e for e in events if _is_multiline(e)]
    single = [e for e in events if not _is_multiline(e)]
    seen: set[tuple[str, str]] = set()
    first, repeated = [], []
    for e in events:
        key = (e.session_id, e.query_hash)
        (repeated if key in seen else first).append(e)
        seen.add(key)
    by_tier: dict[str, list[model.RecallEvent]] = {}
    for e in events:
        best = ""
        for candidate in ("session", "project", "profile", "global"):
            if any(str(it.get("tier")) == candidate for it in e.items):
                best = candidate
                break
        by_tier.setdefault(best or "none", []).append(e)

    worst = None
    # E29-2: longest populated length bucket among template-shaped events
    for label, _pred in reversed(len_preds):
        if label in ("≤20", "20-80", "80-200"):
            continue
        cell = [e for e in events if _len_bucket(e.query_len) == label and _is_multiline(e)]
        if cell:
            rec = _bucket_metrics(cell)
            sample = sorted(cell, key=lambda e: (e.count, e.ts))[0]
            worst = {
                "cell": f"len{label} × multiline",
                "n": rec["n"],
                "hit_rate": rec["hit_rate"],
                "zero_hit": rec["zero_hit"],
                "sample_hash": sample.query_hash,
                "sample": sample.query_trim[:80],
            }
            break
    return {
        "kind": "bad-queries",
        "window": window,
        "session": session,
        "n": len(events),
        "raw_days": data["raw_day_count"],
        "rolled_days": len(data["rolled_days"]),
        "dims": {
            "len": dim("len", by_len),
            "template": dim("template", [("multiline(≥3 行)", multiline), ("single/other", single)]),
            "repeat": dim("repeat", [("first_seen", first), ("repeated", repeated)]),
            "tier": dim("tier", sorted(by_tier.items(), key=lambda kv: -len(kv[1]))),
        },
        "worst_cell": worst,
    }


# --------------------------------------------------------------------------- #
# memory_stats 24h summary (obs_daily + today's raw only — no long window scan)
# --------------------------------------------------------------------------- #


def summary_block(
    store: ObsStore, now: datetime | None = None
) -> dict[str, Any]:
    data = collect(store, "24h", now=now)
    m = _summary_metrics(data["agg"], data["search_events"], data["memory_day"])
    adv = advice(store, "24h", now=now, _data=data)
    top_drop = sorted(m["drop_reason"].items(), key=lambda kv: -kv[1])[:3]
    return {
        "events": m["events"],
        "hit_rate": m["hit_rate"],
        "zero_hit_rate": m["zero_hit_rate"],
        "dedup_empty_n": m["dedup_empty_n"],
        "injected": m["injected_n"],
        "p95_ms_est": m["p95_ms_est"],
        "p95_search_ms_est": m["search_p95_ms_est"],
        "search_source": {"cache": m["search_source"]["cache"], "search": m["search_source"]["search"]},
        "top_drop_reason": [[k, int(v)] for k, v in top_drop if v],
        "top_missing_terms": [[t, int(c)] for t, c in m["top_missing"][:5]],
        "flags": [it["rule"] for it in adv.get("items", [])],
        "advice_status": adv["status"],
        "raw_days": data["raw_day_count"],
        "rolled_days": len(data["rolled_days"]),
    }


# --------------------------------------------------------------------------- #
# text rendering (same shape as the JSON, human-facing)
# --------------------------------------------------------------------------- #


def _fmt(value: Any) -> str:
    return "-" if value is None else str(value)


def _lat(value: Any, is_open: Any = False) -> str:
    """Latency quantile render: open-ended bucket -> ``>=boundary`` (E29-1)."""
    if value is None:
        return "-"
    return f"≥{value}" if is_open else str(value)


def _render_dead_memories(r8: dict[str, Any] | None) -> str:
    if not r8:
        return "dead_memories   : -"
    verdict = "flag" if r8.get("flagged") else (
        "no flag (denominator < min)" if r8.get("below_denominator_min") else "no flag"
    )
    return (
        f"dead_memories   : non_raw_live={r8['live_non_raw']} eligible={r8['eligible']} "
        f"dead={r8['dead']} ratio={r8['ratio']:.2f} (grace={r8['grace_days']}d, {verdict})  "
        f"raw_turn live={r8['raw_turn_live']} (not counted as dead; retention window)"
    )


def render_health(d: dict[str, Any]) -> str:
    lat = d["latency_ms"]
    lines = [
        f"== Q1 HEALTH window={d['window']} ({d['from_day']} → {d['to_day']}, "
        f"raw_days={d['raw_days']}, rolled_days={d['rolled_days']}, origins={','.join(d['origins'])}) ==",
        f"events          : {d['events']}  (ok={d['ok_n']} empty={d['empty_n']} "
        f"effective_empty={d.get('empty_n_effective', d['empty_n'])} error={d['error_n']})",
        f"shortcircuit   : n={d['shortcircuit']['n']} rate={d['shortcircuit']['rate']:.2f} "
        "prefixes=[" + (", ".join(f"{k}={v}" for k, v in d["shortcircuit"]["prefixes"].items()) or "")
        + "]  (excluded from latency/zero_hit/template/repeat/search_source/R3/R7)",
        f"hit_rate        : {d['hit_rate']:.2f}   zero_hit={d['zero_hit_rate']:.2f}   "
        f"dedup_empty={d['dedup_empty_rate']:.2f} ({d['dedup_empty_n']})   error_rate={d['error_rate']:.2f}",
        f"latency_ms      : p50_exact={_fmt(lat.get('p50_exact'))}  p95_exact={_fmt(lat.get('p95_exact'))}  "
        f"p50_est={_lat(lat['p50_est'], lat.get('p50_open'))}  "
        f"p95_est={_lat(lat['p95_est'], lat.get('p95_open'))}  "
        f"max={_fmt(lat['max'])}  | search_ms p50_exact={_fmt(d['search_ms'].get('p50_exact'))}  "
        f"p95_exact={_fmt(d['search_ms'].get('p95_exact'))}  p95_est="
        f"{_lat(d['search_ms']['p95_est'], d['search_ms'].get('p95_open'))}",
        f"cold_start      : n={d['cold_start']['n']}  max={_fmt(d['cold_start']['max'])}  "
        "(excluded from latency hists / R7)",
        f"search_source   : cache={d['search_source']['cache']} / search={d['search_source']['search']} "
        f"(cache_share={d['search_source']['cache_share']:.2f})",
        "impl            : "
        + " ".join(f"{k}={v}" for k, v in (d.get("impl") or {}).items())
        + "  (raw events; rust = every scored part ran in Rust; fallback-* excluded from rust targets)",
        "tokenizer_branch: "
        + " ".join(f"{k}={v}" for k, v in (d.get("tokenizer_branch") or {}).items())
        + "  (raw events; bigram = default branch; unset = short-circuit / old rows)",
        f"coverage        : p50_est={_fmt(d['coverage']['p50_est'])}  low(<0.4)={d['coverage']['low_rate']:.2f}",
        f"injected        : {d['injected']['rows']} rows / {d['injected']['events']} events (avg {d['injected']['avg']:.1f})",
        f"delivery        : delivered={d['delivery']['delivered_n']} recorded={d['delivery']['recorded_n']} "
        f"missing={d['delivery']['missing_n']} undelivered={d['delivery']['undelivered_n']} "
        f"avg_per_recorded={_fmt(round(d['delivery']['avg_per_recorded'], 2) if d['delivery']['avg_per_recorded'] is not None else None)} "
        "(NULL≠0; avg 仅对 recorded 行)",
        "drop_reason     : " + " ".join(f"{k}={v}" for k, v in d["drop_reason"].items()),
        "tier_funnel     : " + (
            " | ".join(
                f"{name} s/c/k {t['searched']}/{t['candidates']}/{t['kept']} cut={t['budget']}"
                for name, t in d["tier_funnel"].items()
            ) or "-"
        ),
        "top_missing     : " + (
            " ".join(f"{t}×{c}" for t, c in d["top_missing"][:5]) or "-"
        ) + f" (n_terms={d['n_terms']}, 模板疑似占比={_fmt(d['template_missing_share'])})",
        "corpus_missing  : " + (
            " ".join(f"{t}×{c}" for t, c in d["corpus_missing"][:5]) or "-"
        ) + f" (n_terms={d['n_corpus_terms']})",
        f"long_query_low_cov: {d['long_query_low_cov']} / {d.get('long_query_pool', d['events'])} "
        f"({d['long_query_low_cov_rate']:.2f})  cleaned={d.get('long_query_cleaned', 0)} "
        f"legacy={d.get('long_query_legacy', 0)}  basis={d.get('long_query_basis', 'raw_detail')}"
        + (f"  rolled_no_raw={d['long_query_rolled_days_no_raw']}"
           if d.get("long_query_rolled_days_no_raw") else ""),
        _render_dead_memories(d.get("dead_memories")),
        f"repeat_query    : {d['repeat_query']['n']} / {d['events']} ({d['repeat_query']['rate']:.2f})"
        + ("  top: " + " ".join(f"{h}×{c}" for h, _t, c in d["repeat_query"]["top"][:1]) if d["repeat_query"]["top"] else ""),
        f"ref(proxy)      : lexical_reuse={d['ref_proxy']['lexical_reuse']}  "
        f"searched_again={d['ref_proxy']['searched_again']}  memories_touched={d['ref_proxy']['memories_touched']}"
        "  (proxy; O1 pending; R6/R9 off)",
        f"obs_health      : size={d['obs_health']['size_bytes']}B  page={d['obs_health']['page_bytes']}B  "
        f"last_rollup_day={_fmt(d['obs_health']['last_rollup_day'] or None)}  "
        f"retention={'ok' if not d['obs_health']['last_cleanup_error'] else 'ERROR: ' + d['obs_health']['last_cleanup_error']}"
        + ("  cap_overflow=1" if d["obs_health"].get("cap_overflow") else ""),
        f"verdict         : {d['verdict']}",
        "quantile_method : p*_exact=linear k=q*(n-1) on raw values (only when no rolled day in window; "
        "excludes cold starts and template short-circuits); p*_est=linear-in-bucket estimate over dur "
        "hist (buckets 0-1..120000+ms, last bucket open)",
    ]
    return "\n".join(lines)


def render_join_claims(d: dict[str, Any]) -> str:
    lines = [
        f"== JOIN-CLAIMS window={d['window']} align={d['align']} tolerance_s={d['tolerance_s']} ==",
        f"events={d['events']} delivered={d['delivered']} undelivered={d['undelivered']} "
        f"skipped_no_time={d['skipped_no_time']} joinable={d['joinable']} skipped_no_ids={d['skipped_no_ids']}",
        f"matched={d['matched']} partial={d['partial']} zero_claim={d['zero_claim']} "
        f"rolled_no_raw_days={d['rolled_no_raw_days']} "
        f"main_claims_table_missing={int(bool(d['main_claims_table_missing']))}",
    ]
    if d.get("align_warning"):
        lines.append(f"align_warning   : {d['align_warning']}")
    for s in d.get("samples", []):
        lines.append(
            f"  - event={s['event_id']} session={s['session_id']} ts={s['ts']} "
            f"delivered_at={s['delivered_at']} expected={s['expected']} matched={s['matched']}"
        )
    return "\n".join(lines)


def render_advice(d: dict[str, Any]) -> str:
    if d["status"] == "insufficient_window":
        return (
            f"advice : insufficient_window (events={d['events']} < {d['min_events']}, window={d['window']})"
        )
    lines = [
        f"== Q4 ADVICE window={d['window']} ({d['from_day']} → {d['to_day']}, events={d['events']}) =="
    ]
    if not d["items"]:
        lines.append("advice : none (all gates within thresholds) — 阈值与实测见 health")
    for it in d["items"]:
        lines.append(f"[{it['rule']}] 触发: {it['trigger']}={it['measured']} ≥ {it['threshold']}")
        lines.append(f"     → 旋钮: {it['knob']}  证据: {it['evidence']}  建议验证: {it['verify_cmd']}")
    for note in d.get("notes", []):
        lines.append(f"note : {note}")
    if d.get("ref_rules_disabled"):
        lines.append(
            "note : ref(proxy) is a provisional proxy (O1 pending); "
            f"rules disabled until v2: {', '.join(d['ref_rules_disabled'])}"
        )
    return "\n".join(lines)


def render_bad_queries(d: dict[str, Any]) -> str:
    lines = [
        f"== Q3 BAD QUERIES window={d['window']} (n={d['n']}, raw_days={d['raw_days']}, "
        f"rolled_days={d['rolled_days']}) =="
    ]
    for name, buckets in d["dims"].items():
        parts = [
            f"{b['bucket']}: n={b['n']} hit={b['hit_rate']:.2f} zero={b['zero_hit']:.2f} "
            f"cov={_fmt(b['cov_p50_est'])}"
            + (" ← flag" if b.get("flag") else "")
            + (f" (low_sample n={b['n']})" if b.get("low_sample") else "")
            for b in buckets
        ]
        lines.append(f"[dim={name}] " + " | ".join(parts))
    wc = d["worst_cell"]
    if wc:
        lines.append(
            f"worst_cell     : {wc['cell']}  n={wc['n']} hit={wc['hit_rate']:.2f} "
            f"zero={wc['zero_hit']:.2f}  sample_hash={wc['sample_hash']}  sample=\"{wc['sample'][:40]}\""
        )
    else:
        lines.append("worst_cell     : -")
    return "\n".join(lines)


def render_trace(d: dict[str, Any]) -> str:
    label = f"memory_id={d['memory_id']}" if d["kind"] == "why-memory" else f"query_hash={d.get('query_hash')}"
    lines = [
        f"== Q2 TRACE {label}  window={d['window']}  (events_considered={d['events_considered']}) ==",
        "step                       n     note",
    ]
    for st in d["steps"]:
        lines.append(f"{st['step']} {st['name']:<24}{st['n']:<6}{st['note']}")
    if d["kind"] == "why-memory":
        lines.append(f"not_reached_reason        : {d['not_reached_reason'] or '-'}")
        lines.append(f"advice                    : {d['advice']}")
    else:
        lines.append(f"zero_hit_rate             : {d['zero_hit_rate']}  dedup_empty_rate={d['dedup_empty_rate']}")
        lines.append(f"top_missing               : {d['top_missing']}")
        lines.append(f"advice                    : {d['advice']}")
    return "\n".join(lines)


__all__ = [
    "MainReader",
    "MainRow",
    "advice",
    "bad_queries",
    "collect",
    "health",
    "render_advice",
    "render_bad_queries",
    "render_health",
    "render_trace",
    "summary_block",
    "why_memory",
    "why_query",
]
