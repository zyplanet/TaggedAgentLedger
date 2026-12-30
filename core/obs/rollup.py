"""Daily rollup + retention for the obs sidecar (design §3.4/§3.5 + E6/E9/E11/E13).

Rules frozen in the errata:
- E13: only ``origin='live'`` rows ever enter ``obs_daily`` / ``obs_memory_day``;
- E6: ``zero_hit_rate`` counts events with ``count == 0 and candidates == 0``;
  ``dedup_empty_n`` counts ``count == 0 and candidates > 0``;
- E9: no lock file — every write is its own short ``BEGIN IMMEDIATE``
  transaction (one day per transaction) so a 250ms busy_timeout never trips the
  provider's fail-open write path;
- raw rows are NOT deleted by rollup: they live for the retention window
  (14 days) and are removed only by retention / the 20MB cap. The report picks
  per day: rolled day -> obs_daily, unrolled day -> raw, so nothing is counted
  twice (design §4).
"""

from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Sequence

from . import model
from .store import ObsStore


def _frac(num: float, den: float) -> float:
    return round(float(num) / float(den), 6) if den else 0.0


DELIVERY_KEYS = ("delivered", "undelivered", "recorded", "missing", "injected_sum", "zero_n")


def delivery_buckets(events: Sequence[model.RecallEvent]) -> dict[str, int]:
    """Three-state delivery counts for one day (issue #2, keys frozen).

    ``delivered + undelivered == events`` and ``recorded + missing == delivered``.
    ``injected_sum`` sums ``injected`` only over ``recorded`` rows (NULL is never
    read as 0); ``zero_n`` counts recorded rows with ``injected == 0`` (delivered
    with zero injected memories — a fact, not a missing value).
    """
    out = {k: 0 for k in DELIVERY_KEYS}
    for e in events:
        state = model.delivery_state(e)
        if state == "recorded":
            out["delivered"] += 1
            out["recorded"] += 1
            val = int(e.injected)
            out["injected_sum"] += val
            if val == 0:
                out["zero_n"] += 1
        elif state == "injected_missing":
            out["delivered"] += 1
            out["missing"] += 1
        else:
            out["undelivered"] += 1
    return out


class RollupDay:
    """Pure daily aggregator (E13: filters to live rows itself)."""

    @staticmethod
    def build(
        day: str,
        events: Sequence[model.RecallEvent],
        refs: Sequence[dict[str, Any]] | None = None,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        evs = [e for e in events if e.origin == "live" and e.day == day]
        live_refs = [r for r in (refs or []) if (r.get("origin") or "live") == "live"
                     and (r.get("day") or day) == day]

        n = len(evs)
        ok_n = sum(1 for e in evs if e.outcome == "ok")
        empty_n = sum(1 for e in evs if e.outcome == "empty")
        error_n = sum(1 for e in evs if e.outcome == "error")
        delivery = delivery_buckets(evs)
        # issue #1 §3.5: template short-circuit rows count in events / literal
        # outcome / delivery buckets and their own two counters, and NEVER in
        # any search-quality or latency statistic below.
        shortcircuit_n = sum(1 for e in evs if e.matched_prefix)
        sc_counter: Counter[str] = Counter(
            e.matched_prefix for e in evs if e.matched_prefix
        )
        top_sc = dict(sorted(sc_counter.items(), key=lambda kv: (-kv[1], kv[0]))[:16])
        sc_other = sum(v for k, v in sc_counter.items() if k not in top_sc)
        if sc_other:
            top_sc["_other"] = sc_other
        qevs = [e for e in evs if not e.matched_prefix]
        # E6 + E2: a zero hit is a completed search with nothing to inject; an
        # errored call never ran the pipeline and is counted in error_n only.
        zero_hit_n = sum(
            1 for e in qevs if e.outcome != "error" and e.count == 0 and e.candidates == 0
        )
        dedup_empty_n = sum(
            1 for e in qevs if e.outcome != "error" and e.count == 0 and e.candidates > 0
        )
        hit_n = sum(1 for e in qevs if e.count > 0)
        # "检索侧注入条目数" (selected items, = sum of items_json rows); NOT the
        # delivery column injected (recall_event.injected). Frozen semantics.
        injected_n = sum(int(e.count) for e in evs)

        count_hist = model.empty_hist("count")
        coverage_hist = model.empty_hist("coverage")
        dur_hist = model.empty_hist("dur")
        search_dur_hist = model.empty_hist("dur")
        tier_funnel: dict[str, dict[str, float]] = {}
        drop = {reason: 0 for reason in model.REASONS}
        missing: Counter[str] = Counter()
        corpus_missing: Counter[str] = Counter()
        queries: Counter[tuple[str, str]] = Counter()
        long_low = 0
        repeat = 0
        seen: set[tuple[str, str]] = set()
        cache_n = 0
        search_n = 0
        max_dur_ms = 0.0
        cold_n = 0
        cold_max_ms = 0.0
        multiline_n = 0
        multiline_zero_hit_n = 0
        missing_occ_n = 0
        template_missing_n = 0

        for e in qevs:
            if e.search_source == "cache":
                cache_n += 1
            else:
                search_n += 1
            # E30-2: latency histograms/max cover warm events only; cold starts get
            # their own counters (they still count in events/hit_rate/etc).
            if e.cold_start:
                cold_n += 1
                cold_max_ms = max(cold_max_ms, float(e.duration_ms))
            else:
                if e.duration_ms > max_dur_ms:
                    max_dur_ms = float(e.duration_ms)
            is_tpl = model.is_template_shape(e.query_lines, e.query_trim)
            is_zero = e.outcome != "error" and e.count == 0 and e.candidates == 0
            if is_tpl:
                multiline_n += 1
                if is_zero:
                    multiline_zero_hit_n += 1
            for cm in e.corpus_missing or []:
                corpus_missing[str(cm)] += 1
            model.hist_add(count_hist, e.count, "count")
            if e.count > 0 and e.coverage_min is not None:
                model.hist_add(coverage_hist, e.coverage_min, "coverage")
            if not e.cold_start:
                model.hist_add(dur_hist, e.duration_ms, "dur")
                model.hist_add(search_dur_hist, e.search_ms, "dur")
            for t in e.tiers:
                name = str(t.get("tier") or "")
                agg = tier_funnel.setdefault(
                    name, {"searched": 0, "candidates": 0, "kept": 0, "dup": 0, "lowcov": 0,
                           "budget": 0, "carry_in": 0, "ms_sum": 0.0, "n": 0},
                )
                agg["searched"] += int(t.get("searched") or 0)
                agg["candidates"] += int(t.get("candidates") or 0)
                agg["kept"] += int(t.get("kept") or 0)
                agg["dup"] += int(t.get("dropped_duplicate") or 0)
                agg["lowcov"] += int(t.get("dropped_low_coverage") or 0)
                agg["budget"] += int(t.get("budget_cut") or 0)
                agg["carry_in"] += int(t.get("carry_in") or 0)
                agg["ms_sum"] = round(agg["ms_sum"] + float(t.get("duration_ms") or 0.0), 3)
                agg["n"] += 1
            for reason, cnt in model.drop_reasons(e).items():
                drop[reason] = drop.get(reason, 0) + int(cnt)
            for term in model.iter_terms(e):
                missing[term] += 1
                missing_occ_n += 1
                if is_tpl:
                    template_missing_n += 1
            queries[(e.query_hash, e.query_trim[:60])] += 1
            # v2.3 numerator semantics: eligible (not cleaned / not legacy) rows
            # only; the denominator needs raw detail and lives in report._r3_split.
            if model.r3_bucket(e) == "eligible" and model.r3_low_cov(e):
                long_low += 1
            key = (e.session_id, e.query_hash)
            if key in seen:
                repeat += 1
            else:
                seen.add(key)

        top_queries = [
            [h, trim, cnt]
            for (h, trim), cnt in sorted(queries.items(), key=lambda kv: (-kv[1], kv[0][0]))[:20]
        ]
        top_missing = [
            [term, cnt]
            for term, cnt in sorted(missing.items(), key=lambda kv: (-kv[1], kv[0]))[
                : model.MAX_DAILY_MISSING
            ]
        ]
        top_corpus_missing = [
            [term, cnt]
            for term, cnt in sorted(corpus_missing.items(), key=lambda kv: (-kv[1], kv[0]))[
                : model.MAX_DAILY_CORPUS_MISSING
            ]
        ]

        memory_day: dict[str, dict[str, Any]] = {}
        for e in evs:
            for it in e.items:
                mid = str(it.get("id") or "")
                if not mid:
                    continue
                rec = memory_day.setdefault(mid, {"injected_n": 0, "ref_n": 0, "last_tier": ""})
                rec["injected_n"] += 1
                rec["last_tier"] = str(it.get("tier") or rec["last_tier"] or "")
        for r in live_refs:
            mid = str(r.get("memory_id") or "")
            if not mid:
                continue
            rec = memory_day.setdefault(mid, {"injected_n": 0, "ref_n": 0, "last_tier": ""})
            rec["ref_n"] += 1

        return {
            "day": day,
            "schema_v": model.SCHEMA_VERSION,
            "events": n,
            "ok_n": ok_n,
            "empty_n": empty_n,
            "dedup_empty_n": dedup_empty_n,
            "error_n": error_n,
            "injected_n": injected_n,
            "hit_rate": _frac(hit_n, n),
            "zero_hit_rate": _frac(zero_hit_n, n),
            "count_hist": count_hist,
            "coverage_hist": coverage_hist,
            "dur_hist": dur_hist,
            "search_dur_hist": search_dur_hist,
            "tier_funnel": tier_funnel,
            "drop_reason": drop,
            "missing_terms": dict(top_missing),
            "top_queries": top_queries,
            "long_query_low_cov": long_low,
            "repeat_query_n": repeat,
            "ref_rows": len(live_refs),
            "ref_memories": len({str(r.get("memory_id") or "") for r in live_refs}),
            "cache_n": cache_n,
            "search_n": search_n,
            "max_dur_ms": round(max_dur_ms, 3),
            "multiline_n": multiline_n,
            "multiline_zero_hit_n": multiline_zero_hit_n,
            "missing_occ_n": missing_occ_n,
            "template_missing_n": template_missing_n,
            "ref_lexical_n": sum(1 for r in live_refs if r.get("signal") == "lexical_reuse"),
            "ref_searched_n": sum(1 for r in live_refs if r.get("signal") == "searched_again"),
            "corpus_missing_terms": dict(top_corpus_missing),
            "cold_n": cold_n,
            "cold_max_ms": round(cold_max_ms, 3),
            "delivery_json": delivery,
            "shortcircuit_n": shortcircuit_n,
            "shortcircuit_prefix": top_sc,
            "rollup_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "memory_day": memory_day,
        }


def _maybe_load(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def rollup_day(store: ObsStore, day: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Build and persist one day's rollup in its own transaction (E9 短事务)."""
    raw_events = store.raw_events_between(day, day, origins=("live",), channel="recall")
    raw_refs = store.raw_refs_between(day, day, origins=("live",))
    if not raw_events and store.daily_row(day) is None:
        return None
    daily = RollupDay.build(day, raw_events, raw_refs, now=now)
    memory_day = daily.pop("memory_day", {})
    with store.tx() as conn:
        seq = store.upsert_daily(daily)
        store.upsert_memory_day(day, memory_day)
        max_id = 0
        if raw_events:
            row = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM recall_event WHERE day = ?", (day,)
            ).fetchone()
            max_id = int(row[0]) if row else 0
        watermark = int(store.get_meta("rollup_watermark_id", "0") or 0)
        if max_id > watermark:
            conn.execute(
                "INSERT INTO obs_meta(key, value) VALUES ('rollup_watermark_id', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(max_id),),
            )
        # keep the string meta in sync without a second transaction
        conn.execute(
            "INSERT INTO obs_meta(key, value) VALUES ('last_rollup_day', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (day,),
        )
    daily["rollup_seq"] = seq
    daily["memory_day"] = memory_day
    return daily


def days_to_rollup(store: ObsStore, today: str) -> list[str]:
    """Complete days (< today) with live raw rows not yet reflected in obs_daily."""
    watermark = int(store.get_meta("rollup_watermark_id", "0") or 0)
    out: list[str] = []
    for day, _n, max_id in store.raw_days(origins=("live",)):
        if day >= today:
            continue
        if store.daily_row(day) is None or max_id > watermark:
            out.append(day)
    return out


def enforce_retention(
    store: ObsStore, today: str, *, cap_bytes: int | None = None
) -> dict[str, Any]:
    """14-day raw window, 180-day rollups, 20MB cap using LOGICAL occupancy (E19).

    ``logical = (page_count - freelist_count) * page_size`` because DELETE only
    frees pages into the freelist (page_count does not drop without VACUUM).
    Today's raw is never deleted by the cap; if only today is left and we are
    still over, ``obs_meta.cap_overflow`` is set to 1. VACUUM runs outside any
    transaction, at most twice.
    """
    cap = int(cap_bytes if cap_bytes is not None else
              int(store.get_meta("cap_bytes", str(model.CAP_BYTES)) or model.CAP_BYTES))
    raw_cutoff = model.add_days(today, -(model.RETENTION_DAYS - 1))
    daily_cutoff = model.add_days(today, -(model.DAILY_KEEP_DAYS - 1))
    deleted = 0
    deleted_raw_days: list[str] = []
    cap_dropped: list[str] = []
    vacuumed = 0

    # 1) 14-day raw window
    for day, _n, _m in store.raw_days(origins=None):
        if day < raw_cutoff:
            with store.tx():
                deleted += store.delete_raw_day(day)
            deleted_raw_days.append(day)

    # 2) 180-day rollup window
    with store.tx():
        deleted += store.delete_daily_before(daily_cutoff)

    def _drop_earliest_removable() -> str | None:
        """Delete the oldest raw day that is not today; roll it up first."""
        nonlocal deleted
        days = [d for d, _n, _m in store.raw_days(origins=None) if d < today]
        if not days:
            return None
        day = days[0]
        if store.daily_row(day) is None:
            rollup_day(store, day)
        with store.tx():
            deleted += store.delete_raw_day(day)
        cap_dropped.append(day)
        return day

    # 3) cap loop on logical occupancy: stop as soon as we fit
    while store.logical_bytes() > cap:
        if _drop_earliest_removable() is None:
            break

    # 4) physical file still over cap -> VACUUM (outside any tx), at most twice
    while store.page_bytes() > cap and vacuumed < 2:
        if store.logical_bytes() > cap and not [d for d, _n, _m in store.raw_days() if d < today]:
            break  # only today's raw left and it alone exceeds cap: compaction cannot help
        store.vacuum()
        vacuumed += 1
        if store.page_bytes() <= cap:
            break
        while store.logical_bytes() > cap:
            if _drop_earliest_removable() is None:
                break

    # 5) legacy trigger: a very large delete still compacts the file
    if deleted > model.VACUUM_MIN_DELETED and vacuumed == 0:
        store.vacuum()
        vacuumed += 1

    overflow = store.logical_bytes() > cap or store.page_bytes() > cap
    try:
        store.set_meta("cap_overflow", "1" if overflow else "0")
    except Exception:
        pass

    return {
        "raw_cutoff_day": raw_cutoff,
        "daily_cutoff_day": daily_cutoff,
        "deleted_rows": deleted,
        "expired_raw_days": deleted_raw_days,
        "cap_dropped_days": cap_dropped,
        "vacuumed": vacuumed,
        "logical_bytes": store.logical_bytes(),
        "page_bytes": store.page_bytes(),
        "cap_bytes": cap,
        "cap_overflow": overflow,
    }


def maintenance(store: ObsStore, *, now: datetime | None = None, cap_bytes: int | None = None) -> dict[str, Any]:
    """rollup pending days -> retention -> cap. Each step one short transaction."""
    now = now or store._now()
    today = model.local_day(now)
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    report: dict[str, Any] = {"today": today, "started_at": started, "rolled": [], "errors": []}

    for day in days_to_rollup(store, today):
        try:
            daily = rollup_day(store, day, now=now)
            if daily is not None:
                report["rolled"].append(
                    {"day": day, "events": daily["events"], "rollup_seq": daily["rollup_seq"]}
                )
        except Exception as exc:  # one bad day must not stop the rest (E9)
            report["errors"].append(f"rollup {day}: {type(exc).__name__}: {exc}")

    try:
        report["retention"] = enforce_retention(store, today, cap_bytes=cap_bytes)
    except Exception as exc:
        report["errors"].append(f"retention: {type(exc).__name__}: {exc}")

    report["cap_overflow"] = store.get_meta("cap_overflow", "0")
    report["last_rollup_day"] = store.get_meta("last_rollup_day", "")
    report["rollup_watermark_id"] = int(store.get_meta("rollup_watermark_id", "0") or 0)
    report["size_bytes"] = store.size_bytes()
    report["page_bytes"] = store.page_bytes()
    try:
        store.set_meta("last_cleanup_at", started)
        store.set_meta(
            "last_cleanup_error", "; ".join(report["errors"])[:200] if report["errors"] else ""
        )
    except Exception as exc:
        report["errors"].append(f"meta: {type(exc).__name__}: {exc}")
    return report


def env_cap_bytes() -> int | None:
    raw = os.environ.get("HERMES_MEMORY_OBS_CAP_BYTES", "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


__all__ = [
    "RollupDay",
    "days_to_rollup",
    "enforce_retention",
    "env_cap_bytes",
    "maintenance",
    "rollup_day",
]
