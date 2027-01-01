"""obs data model: frozen constants, RecallEvent, pure projection helpers.

No sqlite, no adapter imports — ``build_event`` is a pure function so tests can
pin ``now`` and replay fixtures without a database (design §5.1).

Quantile vocabulary (issue #2, frozen):

* ``HISTS['dur']`` buckets are ``0-1, 1-2, 2-5, 5-10, 10-20, 20-50, 50-100,
  100-200, 200-500, 500-1000, 1000-2000, 2000-5000, 5000-10000, 10000-20000,
  20000-60000, 60000-120000, >120000 ms`` (17 buckets, last one open-ended).
* ``hist_percentile`` is a **bucket estimate** (linear inside the bucket with
  ``target = max(1, q * total)``); it is NOT the linear order-statistic
  definition ``k = q * (n - 1)``, so every field derived from it carries the
  ``_est`` suffix and is never called an exact quantile.
* Exact quantiles are computed only from raw values with
  ``linear_quantile`` (``k = q * (n - 1)``, linear interpolation).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 1

# -- bounded payload limits (design C3) -------------------------------------
MAX_QUERY_TRIM = 200
MAX_ITEMS = 30
MAX_MISSING_PER_ITEM = 5
MAX_MATCHED_IDS = 10
MAX_ERROR_CHARS = 200
MAX_CORPUS_MISSING = 10  # E19: per-event df==0 query terms
MAX_MISSED_TERMS = 10  # E19: per-event missing terms of non-injected candidates
MAX_DAILY_MISSING = 30  # obs_daily.missing_terms top-N
MAX_DAILY_CORPUS_MISSING = 20  # obs_daily.corpus_missing_terms top-N

OUTCOMES = ("ok", "empty", "error")
REASONS = ("duplicate", "low_coverage", "budget", "already_injected")
SIGNALS = ("lexical_reuse", "searched_again")
ORIGINS = ("live", "replay", "fixture")
SEARCH_SOURCES = ("search", "cache")

# -- scoring implementation path (issue #3, frozen value domain) -------------
# Written to recall_event.impl; '' = old row / no scoring ran (short-circuit).
IMPL_PYTHON = "python"
IMPL_RUST = "rust"
IMPL_FALLBACK_IMPORT = "fallback-import"
IMPL_FALLBACK_ABI = "fallback-abi"
IMPL_FALLBACK_ERROR = "fallback-error"
IMPLS = ("", IMPL_PYTHON, IMPL_RUST, IMPL_FALLBACK_IMPORT, IMPL_FALLBACK_ABI, IMPL_FALLBACK_ERROR)
IMPL_MAX_CHARS = 18  # 'fallback-import' / 'fallback-error' = 15, 'fallback-abi' = 12

# -- tokenizer branch (issue #1 claim 2 / contract C3, frozen value domain) --
TOKENIZER_BRANCHES = ("", "bigram", "jieba")
TOKENIZER_BRANCH_MAX_CHARS = 16


def normalize_impl(value, *, default: str = "") -> str:
    """Single gate for ``recall_event.impl`` (contract A5).

    Bounded to ``IMPL_MAX_CHARS`` and restricted to ``IMPLS``; anything else
    becomes ``default``. Applied at every write point (``build_event``,
    ``RecallEvent.to_row``, ``ObsStore.insert_event``) so a hand-built event
    with a garbage value still lands in the column as ``''``.
    """
    text = str(value or "")[:IMPL_MAX_CHARS]
    return text if text in IMPLS else default


def normalize_tokenizer_branch(value, *, default: str = "") -> str:
    """Single gate for ``recall_event.tokenizer_branch`` (contract C3, same shape)."""
    text = str(value or "")[:TOKENIZER_BRANCH_MAX_CHARS]
    return text if text in TOKENIZER_BRANCHES else default

# -- retention / capacity (design §3.5) -------------------------------------
RETENTION_DAYS = 14
CAP_BYTES = 20 * 1024 * 1024
DAILY_KEEP_DAYS = 180
VACUUM_MIN_DELETED = 5000

# -- fixed histogram buckets (design §3.4) ----------------------------------
# Each entry is the inclusive upper bound of a bucket; the last bucket is open.
HISTS: dict[str, list[float]] = {
    "count": [0, 1, 3, 6, 10],  # [0],[1],[2-3],[4-6],[7-10],[11+]
    "coverage": [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9],  # 10 buckets [0,.1)..[.9,1.0]
    # E29-1: real recall latency is seconds (1.1-6.7s measured), so 15 buckets
    # up to 20s; the last bucket is open-ended and its quantile estimate is the
    # lower edge (reported with *_open=True).
    "dur": [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000,
            60000, 120000],  # E30-1: 17 buckets up to 120s
}

# -- R1..R9 advice thresholds (design §4.4, frozen v1) ----------------------
THRESHOLDS: dict[str, float] = {
    "min_events": 30,  # E11: every rule R1-R9 stays silent below this
    "r1_budget_cut_rate": 0.10,
    "r1_concentration": 0.50,  # one tier carries >= half of the budget cuts
    "r2_low_cov_rate": 0.05,
    "r2_template_top10_ratio": 0.30,
    "r2_zero_df_top10_min": 3,
    "r3_long_query_low_cov": 0.10,
    "r3_multiline_zero_hit": 0.40,
    "r4_repeat_query_rate": 0.10,
    "r4_zero_hit_split": 0.40,  # repeat bucket zero_hit >= this -> recall problem
    "r5_dup_rate": 0.15,
    "r6_injected_min": 30,
    "r6_ref_ratio": 0.05,
    "r6_zero_hit_max": 0.10,
    "r7_ratio": 2.0,  # E11: p95_est >= r7_ratio * baseline_p50
    "r7_min_events": 30,
    "r6_dedup_empty_note": 0.30,  # E6: note when dedup_empty_n / events >= this
    "r8_dead_min": 30,
    "r8_dead_ratio": 0.20,
    "r8_grace_days": 3,  # v2.3: rows younger than this are never dead candidates
    "r9_injected_min": 5,
    "r9_redundant_min": 10,
    "low_coverage_flag": 0.40,
    "long_query_chars": 200,
    "template_lines": 3,
}

ENV_R7_MS = "HERMES_MEMORY_OBS_R7_MS"

# window name -> length in hours (design §4)
WINDOWS: dict[str, float] = {"24h": 24.0, "7d": 168.0, "30d": 720.0}

# coverage buckets that count as "low" in health: coverage_min < 0.4
LOW_COVERAGE_EDGE_INDEX = 4  # buckets [0,.1) [.1,.2) [.2,.3) [.3,.4)""

_WS = re.compile(r"\s+")


def norm_query(query: str) -> str:
    """Normalisation frozen in design §3.1: strip + collapse whitespace + lower."""
    return _WS.sub(" ", (query or "").strip()).lower()


def query_hash(normalized: str) -> str:
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]


def _maybe_json(payload: Any) -> dict[str, Any]:
    return json.loads(payload) if isinstance(payload, str) else dict(payload)


@dataclass(slots=True)
class RecallEvent:
    """One prefetch event; mirrors ``recall_event`` columns one-to-one.

    Delivery columns (written only by ``ObsStore.record_delivery``; read-only
    on this dataclass, never in ``ROW_COLUMNS``/``to_row``):

    - ``delivered_at IS NULL`` -> ``undelivered``;
    - ``delivered_at IS NOT NULL AND injected IS NULL`` -> ``injected_missing``
      (legacy call shape, never backfilled, never read as 0);
    - ``injected IS NOT NULL`` -> ``recorded`` (``0`` = delivered with zero
      injected memories).
    """

    ts: str
    day: str
    session_id: str
    profile: str = ""
    project: str = ""
    query_hash: str = ""
    query_trim: str = ""
    query_len: int = 0
    query_terms: int = 0
    query_lines: int = 1
    count: int = 0
    candidates: int = 0
    skipped_ledger: int = 0
    coverage_min: float | None = None
    coverage_max: float | None = None
    outcome: str = "empty"
    error: str = ""
    duration_ms: float = 0.0
    search_ms: float = 0.0
    search_source: str = "search"
    tiers: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    corpus_missing: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    cold_start: int = 0
    origin: str = "live"
    # Incremental columns (additive, schema_version stays 1): what was actually
    # sent to retrieval after prefetch-entry cleaning; '' / 0 = not recorded
    # (old rows -> equivalent to query_trim / query_len).
    query_used_trim: str = ""
    query_used_len: int = 0
    query_used_flags: str = ""
    # 1 = tiered_search hit its internal deadline; 0 = not observed / not hit.
    deadline_hit: int = 0
    # Additive: 1 = every index needed was ready before scoring; 0 = degraded
    # return or old row (not observed). deadline_hit == 0 requires warm_ready == 1.
    warm_ready: int = 0
    # P0-1 additive column: synchronous index build/rebuild ms inside the
    # recall (incremental maintenance included; prewarm thread excluded);
    # 0 on old rows = not recorded.
    build_ms: float = 0.0
    # Additive column phase_json (frozen keys: prepare_ms, lock_wait_ms,
    # tiers_ms, other_ms, sync, dirty); {} on old rows = not recorded.
    phase: dict[str, Any] = field(default_factory=dict)
    # Additive deliver detail (written only by ObsStore.record_delivery, never
    # by insert_event): None = not delivered / legacy call, 0 + [] = delivered
    # with zero injected memories. Delivery states (issue #2, frozen):
    #   delivered_at IS NULL                        -> "undelivered"
    #   delivered_at IS NOT NULL AND injected NULL  -> "injected_missing" (legacy, never backfilled, never 0)
    #   injected IS NOT NULL                        -> "recorded" (0 = delivered with zero injected)
    injected: int | None = None
    injected_ids: list[str] = field(default_factory=list)
    # Read-only (issue #2): written only by record_delivery; never in
    # ROW_COLUMNS / to_row. NULL when the event never reached the deliver segment.
    delivered_at: str | None = None
    # Read-only: recall_event.id when the row was loaded from the sidecar
    # (None for events built in memory) — used by join-claims samples.
    event_id: int | None = None
    # Additive column (issue #1 claim 1): the matched template/notification
    # prefix literal for a short-circuited query; "" = normal search / old row.
    # Short-circuit identity is ``matched_prefix != ""`` (outcome stays "empty").
    matched_prefix: str = ""
    # Additive column (issue #3): which scoring implementation produced this
    # event's scores — one of IMPLS; "" = old row / no scoring ran.
    impl: str = ""
    # Additive column (issue #1 claim 2, contract C3): tokenizer branch serving
    # this recall — one of TOKENIZER_BRANCHES (''|bigram|jieba); "" = old row /
    # template short-circuit (no tokenisation ran).
    tokenizer_branch: str = ""

    def to_row(self) -> tuple[Any, ...]:
        return (
            self.ts,
            self.day,
            self.session_id,
            self.profile or None,
            self.project or None,
            self.query_hash,
            self.query_trim,
            self.query_len,
            self.query_terms,
            self.query_lines,
            self.count,
            self.candidates,
            self.skipped_ledger,
            self.coverage_min,
            self.coverage_max,
            self.outcome,
            self.error,
            self.duration_ms,
            self.search_ms,
            self.search_source,
            json.dumps(self.tiers, ensure_ascii=False, separators=(",", ":")),
            json.dumps(self.items, ensure_ascii=False, separators=(",", ":")),
            json.dumps(self.corpus_missing, ensure_ascii=False, separators=(",", ":")),
            json.dumps(self.missed, ensure_ascii=False, separators=(",", ":")),
            int(self.cold_start or 0),
            self.origin,
            self.query_used_trim,
            int(self.query_used_len or 0),
            self.query_used_flags,
            int(self.deadline_hit or 0),
            round(float(self.build_ms or 0.0), 3),
            int(self.warm_ready or 0),
            (
                json.dumps(self.phase, ensure_ascii=False, separators=(",", ":"))
                if self.phase
                else ""
            ),
            str(self.matched_prefix or "")[:64],
            normalize_impl(self.impl),
            normalize_tokenizer_branch(self.tokenizer_branch),
        )


ROW_COLUMNS = (
    "ts", "day", "session_id", "profile", "project", "query_hash", "query_trim",
    "query_len", "query_terms", "query_lines", "count", "candidates", "skipped_ledger",
    "coverage_min", "coverage_max", "outcome", "error", "duration_ms",
    "search_ms", "search_source", "tiers_json", "items_json",
    "corpus_missing_json", "missed_json", "cold_start", "origin",
    "query_used_trim", "query_used_len", "query_used_flags", "deadline_hit",
    "build_ms", "warm_ready", "phase_json", "matched_prefix", "impl",
    "tokenizer_branch",
)


def _safe_get(get: Any, key: str, default: Any) -> Any:
    """Row lookup tolerant of a missing column (pre-migration dict fixtures)."""
    try:
        value = get(key)
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def _parse_injected_ids(raw: Any) -> list[str]:
    """Read-side JSON array of injected memory ids; NULL/missing/corrupt -> []."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw]
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(x) for x in value]


def row_to_event(row: Any) -> RecallEvent:
    """db row (sqlite3.Row or mapping) -> RecallEvent (inverse of to_row)."""
    get = (lambda k: row[k]) if not isinstance(row, dict) else row.get
    return RecallEvent(
        ts=get("ts"),
        day=get("day"),
        session_id=get("session_id"),
        profile=get("profile") or "",
        project=get("project") or "",
        query_hash=get("query_hash"),
        query_trim=get("query_trim"),
        query_len=int(get("query_len")),
        query_terms=int(get("query_terms")),
        query_lines=int(get("query_lines") if get("query_lines") is not None else 1),
        count=int(get("count")),
        candidates=int(get("candidates")),
        skipped_ledger=int(get("skipped_ledger")),
        coverage_min=get("coverage_min"),
        coverage_max=get("coverage_max"),
        outcome=get("outcome"),
        error=get("error") or "",
        duration_ms=float(get("duration_ms")),
        search_ms=float(get("search_ms")),
        search_source=get("search_source") or "search",
        tiers=list(_maybe_json(get("tiers_json"))),
        items=list(_maybe_json(get("items_json"))),
        corpus_missing=list(_maybe_json(get("corpus_missing_json") or "[]")),
        missed=list(_maybe_json(get("missed_json") or "[]")),
        cold_start=int(get("cold_start") or 0) if get("cold_start") is not None else 0,
        origin=get("origin") or "live",
        query_used_trim=_safe_get(get, "query_used_trim", ""),
        query_used_len=int(_safe_get(get, "query_used_len", 0)),
        query_used_flags=_safe_get(get, "query_used_flags", ""),
        deadline_hit=int(_safe_get(get, "deadline_hit", 0)),
        warm_ready=int(_safe_get(get, "warm_ready", 0)),
        build_ms=float(_safe_get(get, "build_ms", 0.0)),
        phase=(
            _maybe_json(_safe_get(get, "phase_json", ""))
            if _safe_get(get, "phase_json", "")
            else {}
        ),
        injected=_safe_get(get, "injected", None),
        injected_ids=_parse_injected_ids(_safe_get(get, "injected_ids", None)),
        delivered_at=_safe_get(get, "delivered_at", None),
        event_id=(
            int(_safe_get(get, "id", None))
            if _safe_get(get, "id", None) is not None
            else None
        ),
        matched_prefix=str(_safe_get(get, "matched_prefix", "") or "")[:64],
        impl=normalize_impl(_safe_get(get, "impl", "")),
        tokenizer_branch=normalize_tokenizer_branch(_safe_get(get, "tokenizer_branch", "")),
    )


DELIVERY_STATES = ("undelivered", "injected_missing", "recorded")


def delivery_state(event: Any) -> str:
    """Three-state delivery classification (issue #2, frozen).

    ``undelivered`` (delivered_at NULL), ``injected_missing`` (delivered_at set
    but injected NULL: legacy rows / old call shape; must never be read as 0),
    ``recorded`` (injected NOT NULL, including 0 = delivered with zero injected
    memories). Never coerce NULL to 0 anywhere.
    """
    if not getattr(event, "delivered_at", None):
        return "undelivered"
    if getattr(event, "injected", None) is None:
        return "injected_missing"
    return "recorded"


def parse_utc_ts(value: Any) -> datetime | None:
    """Parse an obs/ledger timestamp into an aware UTC datetime; None on failure.

    Accepts ``...Z``, ``...+00:00`` and any ISO-8601 offset; a naive value is
    read as UTC (obs timestamps are written in UTC). Never raises (read path).
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _query_terms(query: str) -> int:
    """Raw token count from the active tokenizer (deduped, pre-expansion).

    Best-effort: diagnostic only, so a tokenizer failure must not lose the event.
    """
    try:
        from core import retrieval

        _index_fn, query_fn = retrieval.tokenizers()
        raw = [t for t in query_fn(query or "") if t]
        return len(dict.fromkeys(raw))
    except Exception:
        return len([t for t in (query or "").split() if t])


PHASE_KEYS = ("prepare_ms", "lock_wait_ms", "tiers_ms", "other_ms", "sync", "dirty")
_PHASE_SYNC = frozenset({"clean", "incremental", "full"})
_PHASE_DIRTY = frozenset({"none", "local", "external", "both"})
_MAX_PHASE_STR = 64
MAX_TIERS_JSON_CHARS = 8192


def phase_projection(phase: Any) -> dict[str, Any]:
    """Freeze phase_json to the six timing keys, fixed shapes, bounded strings.

    Contract 3 (service transport): when the caller recorded them, the two
    additive budget keys ``budget_source`` ("client"|"default") and
    ``client_budget_ms`` (>=0 int) are kept as well; inproc rows without them
    still produce exactly the six frozen keys."""
    if not phase:
        return {}
    out: dict[str, Any] = {}
    for key in PHASE_KEYS:
        value = phase.get(key) if isinstance(phase, Mapping) else getattr(phase, key, None)
        if key == "sync":
            s = str(value or "clean")
            out[key] = (s if s in _PHASE_SYNC else "clean")[:_MAX_PHASE_STR]
        elif key == "dirty":
            s = str(value or "none")
            out[key] = (s if s in _PHASE_DIRTY else "none")[:_MAX_PHASE_STR]
        else:
            try:
                out[key] = round(float(value or 0.0), 3)
            except (TypeError, ValueError):
                out[key] = 0.0
    if isinstance(phase, Mapping) and "budget_source" in phase:
        src = str(phase.get("budget_source") or "default")
        out["budget_source"] = src if src in ("client", "default") else "default"
        try:
            out["client_budget_ms"] = max(0, int(phase.get("client_budget_ms") or 0))
        except (TypeError, ValueError):
            out["client_budget_ms"] = 0
    return out


def cap_tiers_json(tiers: list[dict[str, Any]], limit: int = MAX_TIERS_JSON_CHARS) -> list[dict[str, Any]]:
    """Keep one event's tiers_json <= limit chars by trimming matched_ids tail-first."""
    payload = json.dumps(tiers, ensure_ascii=False, separators=(",", ":"))
    if len(payload) <= limit:
        return tiers
    out = [dict(t) for t in tiers]
    for t in reversed(out):
        ids = list(t.get("matched_ids") or [])
        while ids and len(payload) > limit:
            ids.pop()
            t["matched_ids"] = ids
            payload = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(payload) <= limit:
            break
    return out


def tier_projection(trace: Any) -> dict[str, Any]:
    """TierTrace -> frozen tiers_json element (design §3.2).

    ``budget_cut`` is the tier's own counter from the admit loop (it is never
    derived from the other three counters, so ``candidates == kept + dup + low
    + budget_cut`` is a real invariant); ``carry_in`` is derived, clamped
    non-negative; ``matched_ids`` is capped and carries ``matched_total`` when
    truncated.
    """
    candidates = int(trace.candidates)
    kept = int(trace.kept)
    dup = int(trace.dropped_duplicate)
    low = int(trace.dropped_low_coverage)
    budget_cut = max(0, int(getattr(trace, "budget_cut", 0) or 0))
    matched = [str(m) for m in list(trace.matched_ids)[:MAX_MATCHED_IDS]]
    total = len(trace.matched_ids)
    out: dict[str, Any] = {
        "tier": trace.tier,
        "budget": int(trace.budget),
        "effective_budget": int(trace.effective_budget),
        "carry_in": int(trace.effective_budget) - int(trace.budget),
        "searched": int(trace.searched),
        "candidates": candidates,
        "kept": kept,
        "dropped_duplicate": dup,
        "dropped_low_coverage": low,
        "budget_cut": budget_cut,
        "duration_ms": round(float(getattr(trace, "duration_ms", 0.0) or 0.0), 3),
        "matched_ids": matched,
    }
    if total > len(matched):
        out["matched_total"] = total
    return out


def item_projection(ev: Any) -> dict[str, Any]:
    """Evidence -> frozen items_json element (design §3.2)."""
    return {
        "id": str(ev.memory_id),
        "ver": int(ev.version),
        "tier": str(ev.tier or ""),
        "score": round(float(ev.score), 6),
        "coverage": round(float(ev.coverage), 6),
        "missing": [str(t) for t in tuple(ev.missing_terms)[:MAX_MISSING_PER_ITEM]],
    }


def _assert_warm_invariant(deadline_hit: bool, warm_ready: bool) -> None:
    if not deadline_hit and not warm_ready:
        raise AssertionError("recall_event invariant violated: deadline_hit=0 requires warm_ready=1")


def build_event(
    now: datetime,
    session: str,
    query: str,
    selected: Sequence[Any],
    result: Any | None,
    timings: dict[str, Any] | None = None,
    error: str = "",
    *,
    origin: str = "live",
    profile: str = "",
    project: str = "",
    cold_start: bool = False,
    used_query: str | None = None,
    used_flags: Sequence[str] = (),
    deadline_hit: bool = False,
    build_ms: float = 0.0,
    phase: Mapping[str, Any] | None = None,
    warm_ready: bool = True,
    matched_prefix: str = "",
    impl: str = "",
    tokenizer_branch: str = "",
) -> RecallEvent:
    _assert_warm_invariant(bool(deadline_hit), bool(warm_ready))
    """Pure builder: one prefetch -> one RecallEvent (design §5.1).

    ``selected`` is the list of Evidence actually injected; ``result`` is the
    TieredResult (None on the error path). ``timings`` keys:
    ``duration_ms`` (observed segment), ``search_ms``, ``source`` ('search'|'cache').

    ``query_*`` always describe the RAW host query (``why-query`` replay and
    cross-version comparison stay stable). ``used_query`` / ``used_flags``
    describe the text actually sent to retrieval after prefetch-entry cleaning
    (``None`` -> same as raw, so existing callers/tests are unchanged).
    ``deadline_hit`` is True when the tiered search hit its internal deadline.
    """
    timings = timings or {}
    raw_query = query or ""
    normalized = norm_query(raw_query)
    evidence = list(getattr(result, "evidence", None) or []) if result is not None else []
    injected = list(selected or [])
    count = len(injected)
    tier_traces = list(getattr(result, "tiers", None) or []) if result is not None else []
    # C1: candidates is the pre-admit count — the sum of per-tier kept (each
    # tier's post-dedup contribution), never ``len(evidence)`` (evidence is the
    # post-claim survivor set). Error path (result is None) keeps 0.
    candidates = sum(int(getattr(t, "kept", 0) or 0) for t in tier_traces)
    # skipped_ledger comes from its own source (admitted minus claimed), not
    # from candidates.
    skipped_ledger = max(0, len(evidence) - count)
    injected_ids = {str(ev.memory_id) for ev in injected}
    missed_counter: "Counter[str]" = Counter()
    for ev in evidence:
        if str(ev.memory_id) in injected_ids:
            continue
        for term in tuple(ev.missing_terms or ()):
            missed_counter[str(term)] += 1
    missed = [
        term for term, _n in sorted(missed_counter.items(), key=lambda kv: (-kv[1], kv[0]))[
            :MAX_MISSED_TERMS
        ]
    ]
    corpus_missing = [
        str(t) for t in (getattr(result, "corpus_missing", None) or ())[:MAX_CORPUS_MISSING]
    ]
    covs = [float(ev.coverage) for ev in injected]
    err = (error or "")[:MAX_ERROR_CHARS]
    outcome = "error" if err else ("empty" if count == 0 else "ok")
    source = str(timings.get("source") or "search")
    if source not in SEARCH_SOURCES:
        source = "search"
    if origin not in ORIGINS:
        origin = "live"
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone()
    ts = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{now.microsecond // 1000:03d}Z"
    )
    sc_prefix = str(matched_prefix or "")[:64]
    # issue #3: `impl` comes off the search result (SearchResult / TieredResult
    # carry it) unless the caller passes it explicitly; the value domain is
    # frozen (contract A5: normalize_impl), anything else is recorded as ''.
    impl_value = normalize_impl(impl or getattr(result, "impl", "") or "")
    # C3: the branch serving this recall (store.branch); short-circuit -> ''.
    tb_value = normalize_tokenizer_branch(tokenizer_branch)
    if sc_prefix:
        # Template short-circuit event (issue #1 §3.4, frozen shape): no search
        # ran. Identity is ``matched_prefix != ""``; ``outcome`` stays the
        # literal "empty" (the CHECK constraint is frozen). No tokenizer call
        # (query_terms = 0), no phase, no tiers/items; duration_ms is the
        # measured elapsed time, search_ms/build_ms are 0.
        count = 0
        candidates = 0
        skipped_ledger = 0
        coverage_min = None
        coverage_max = None
        outcome = "empty"
        err = ""
        tiers_payload: list[dict[str, Any]] = []
        items_payload: list[dict[str, Any]] = []
        corpus_missing = []
        missed = []
        query_terms_value = 0
        search_ms_value = 0.0
        source = "search"
        cold_flag = 0
        query_used_trim = ""
        query_used_len = 0
        query_used_flags = ""
        deadline_flag = 0
        warm_ready_flag = 1
        build_ms_value = 0.0
        phase_value: dict[str, Any] = {}
        impl_value = ""  # short-circuit: no scoring ran
        tb_value = ""  # short-circuit: no tokenisation ran
    else:
        tiers_payload = cap_tiers_json([tier_projection(t) for t in tier_traces])
        items_payload = [item_projection(ev) for ev in injected[:MAX_ITEMS]]
        query_terms_value = _query_terms(raw_query)
        coverage_min = min(covs) if covs else None
        coverage_max = max(covs) if covs else None
        search_ms_value = round(float(timings.get("search_ms") or 0.0), 3)
        cold_flag = 1 if cold_start else 0
        query_used_trim = norm_query(raw_query if used_query is None else used_query)[
            :MAX_QUERY_TRIM
        ]
        query_used_len = len(raw_query if used_query is None else used_query)
        query_used_flags = ",".join(str(f) for f in (used_flags or ()) if str(f))
        deadline_flag = 1 if deadline_hit else 0
        warm_ready_flag = 1 if warm_ready else 0
        build_ms_value = round(float(build_ms or 0.0), 3)
        phase_value = phase_projection(phase if phase is not None else getattr(result, "phase", None))
    return RecallEvent(
        ts=ts,
        day=local.strftime("%Y-%m-%d"),
        session_id=session or "",
        profile=profile or "",
        project=project or "",
        query_hash=query_hash(normalized),
        query_trim=normalized[:MAX_QUERY_TRIM],
        query_len=len(raw_query),
        query_terms=query_terms_value,
        # query_trim collapses whitespace (frozen §3.1), so line structure for
        # Q3's template dimension must be captured here (errata E15).
        query_lines=max(1, len([ln for ln in raw_query.splitlines() if ln.strip()])),
        count=count,
        candidates=candidates,
        skipped_ledger=skipped_ledger,
        coverage_min=coverage_min,
        coverage_max=coverage_max,
        outcome=outcome,
        error=err,
        duration_ms=round(float(timings.get("duration_ms") or 0.0), 3),
        search_ms=search_ms_value,
        search_source=source,
        tiers=tiers_payload,
        items=items_payload,
        corpus_missing=corpus_missing,
        missed=missed,
        cold_start=cold_flag,
        origin=origin,
        query_used_trim=query_used_trim,
        query_used_len=query_used_len,
        query_used_flags=query_used_flags,
        deadline_hit=deadline_flag,
        warm_ready=warm_ready_flag,
        build_ms=build_ms_value,
        phase=phase_value,
        matched_prefix=sc_prefix,
        impl=impl_value,
        tokenizer_branch=tb_value,
    )


def drop_reasons(event: RecallEvent) -> dict[str, int]:
    """Frozen drop-reason attribution for one event (design §2.2)."""
    dup = low = budget = 0
    for t in event.tiers:
        dup += int(t.get("dropped_duplicate") or 0)
        low += int(t.get("dropped_low_coverage") or 0)
        budget += int(t.get("budget_cut") or 0)
    return {
        "duplicate": dup,
        "low_coverage": low,
        "budget": budget,
        "already_injected": max(0, int(event.skipped_ledger)),
    }


def hist_bucket(value: float, name: str) -> int:
    """Index of the fixed bucket for ``value``; guards unknown bucket names."""
    edges = HISTS.get(name)
    if not edges:
        return 0
    for i, edge in enumerate(edges):
        if value <= edge:
            return i
    return len(edges)


def empty_hist(name: str) -> list[int]:
    return [0] * (len(HISTS[name]) + 1)


def hist_add(hist: Sequence[int], value: float, name: str) -> None:
    """Accumulate one value into a fixed histogram list (in place)."""
    idx = hist_bucket(value, name)
    if 0 <= idx < len(hist):
        hist[idx] += 1


def hist_percentile(hist: Sequence[int], name: str, q: float) -> tuple[float | None, bool]:
    """Estimate a quantile from a fixed-bucket histogram (linear in bucket).

    Bucket **estimate**, NOT the ``k = q * (n - 1)`` exact quantile definition
    (use ``linear_quantile`` on raw values for exact quantiles). The target is
    ``max(1, q * total)`` inside the bucket that crosses it; the open-ended last
    bucket returns its lower edge.

    Returns ``(value, is_open)``: None for an empty histogram; when the quantile
    falls in the open-ended last bucket the value is that bucket's lower edge
    and ``is_open`` is True (E29-1: reports print ``>=<boundary>``).
    """
    edges = HISTS.get(name) or []
    total = sum(int(n) for n in hist)
    if total <= 0:
        return None, False
    target = max(1.0, q * total)
    cum = 0
    for i, n in enumerate(hist):
        n = int(n)
        if n <= 0:
            continue
        if cum + n >= target:
            frac = (target - cum) / float(n)
            lower = 0.0 if i == 0 else float(edges[i - 1])
            if i >= len(edges):
                return lower, True  # open-ended bucket: no honest upper edge
            upper = float(edges[i])
            return lower + (upper - lower) * frac, False
        cum += n
    return (float(edges[-1]) if edges else None), False


def hist_percentile_est(hist: Sequence[int], name: str, q: float) -> float | None:
    """Value-only convenience wrapper (see ``hist_percentile``)."""
    value, _is_open = hist_percentile(hist, name, q)
    return value


def linear_quantile(values: Sequence[float], q: float) -> float | None:
    """Exact sample quantile by linear interpolation on sorted raw values.

    Frozen formula (issue #2): ``k = q * (n - 1)``, ``f = floor(k)``,
    ``c = min(f + 1, n - 1)`` -> ``v[f] + (v[c] - v[f]) * (k - f)``.
    Returns the **unrounded** float; ``None`` for an empty sequence;
    ``ValueError`` when ``q`` is outside ``[0, 1]``. The input is not mutated.
    """
    qf = float(q)
    if not (0.0 <= qf <= 1.0):
        raise ValueError(f"q must be within [0, 1], got {q!r}")
    vals = sorted(float(v) for v in values)
    n = len(vals)
    if n == 0:
        return None
    k = qf * (n - 1)
    f = int(math.floor(k))
    c = min(f + 1, n - 1)
    if f == c:
        return vals[f]
    return vals[f] + (vals[c] - vals[f]) * (k - f)


def hist_max_upper(hist: Sequence[int], name: str) -> float | None:
    """Upper edge of the highest non-empty bucket (a lower bound for true max)."""
    edges = HISTS.get(name) or []
    for i in range(len(hist) - 1, -1, -1):
        if int(hist[i]) > 0:
            if i < len(edges):
                return float(edges[i])
            return float(edges[-1]) if edges else None
    return None


def hist_sum(a: Sequence[int], b: Sequence[int]) -> list[int]:
    n = max(len(a), len(b))
    return [int(a[i] if i < len(a) else 0) + int(b[i] if i < len(b) else 0) for i in range(n)]


def local_day(now: datetime) -> str:
    dt = now.astimezone() if now.tzinfo else now
    return dt.strftime("%Y-%m-%d")


def day_range(day_from: str, day_to: str) -> list[str]:
    """Inclusive list of local days between two 'YYYY-MM-DD' strings."""
    d0 = datetime.strptime(day_from, "%Y-%m-%d").date()
    d1 = datetime.strptime(day_to, "%Y-%m-%d").date()
    out: list[str] = []
    while d0 <= d1:
        out.append(d0.isoformat())
        d0 += timedelta(days=1)
    return out


def add_days(day: str, delta: int) -> str:
    return (datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=delta)).isoformat()


def is_template_shape(query_lines: int, query_trim: str) -> bool:
    """Frozen §4.3 template proxy: >= THRESHOLDS['template_lines'] non-empty lines."""
    need = int(THRESHOLDS["template_lines"])
    if int(query_lines or 0) >= need:
        return True
    return len([ln for ln in (query_trim or "").splitlines() if ln.strip()]) >= need


# -- obs rules v2.3: R3 grouping + R8 dead-memory eligibility --------------- #
# Frozen order, mirrors core.query_clean.QUERY_USED_FLAG_ORDER (a unit test pins
# the two tuples equal). A flag here means the query text actually searched
# differs from the raw user query in a *semantic* way (last user turn kept, code
# block stripped, truncation) -- whitespace-only tidy sets no flag.
USED_FLAG_ORDER = (FLAG_LAST_USER, FLAG_CODE_BLOCK, FLAG_TRUNCATED, FLAG_RAW_TRUNCATED) = (
    "last_user", "code_block", "truncated", "raw_truncated",
)
_KNOWN_USED_FLAGS = frozenset(USED_FLAG_ORDER)


def used_flags(event: Any) -> frozenset[str]:
    """Parse ``query_used_flags`` (CSV) into a flag set; unknown values ignored.

    The single parser for R3 cleaned/legacy decisions and the cleaned INFO flag
    distribution -- never split the string inline elsewhere.
    """
    raw = getattr(event, "query_used_flags", "") or ""
    return frozenset(f.strip() for f in raw.split(",") if f.strip() in _KNOWN_USED_FLAGS)


def is_long_or_multiline(event: Any) -> bool:
    """R3 population predicate: long query OR template-shaped (multiline)."""
    return (
        int(getattr(event, "query_len", 0) or 0) > THRESHOLDS["long_query_chars"]
        or is_template_shape(event.query_lines, event.query_trim)
    )


def r3_bucket(event: Any) -> str:
    """R3 classification of one event: ``cleaned`` / ``legacy`` / ``eligible`` / ``other``.

    * ``other``    -- not long and not multiline (never part of R3);
    * ``cleaned``  -- carries a semantic used flag -> cleaned INFO group, out of the R3 rate;
    * ``legacy``   -- old row (``query_len > 0 and query_used_len <= 0 and no flags``)
      -> neither cleaned nor in the R3 rate, counted as ``legacy_events``;
    * ``eligible`` -- the R3 rate numerator/denominator population.
    """
    if not is_long_or_multiline(event):
        return "other"
    if used_flags(event):
        return "cleaned"
    if int(getattr(event, "query_len", 0) or 0) > 0 and int(getattr(event, "query_used_len", 0) or 0) <= 0:
        return "legacy"
    return "eligible"


def r3_low_cov(event: Any) -> bool:
    """R3 low-coverage predicate (unchanged): zero hits or coverage below the flag edge."""
    return bool(
        int(getattr(event, "count", 0) or 0) == 0
        or (
            event.coverage_max is not None
            and event.coverage_max < THRESHOLDS["low_coverage_flag"]
        )
    )


def window_bounds(now: datetime, window: str) -> tuple[str, str, float]:
    """(first_day, last_day, hours) for a window ending 'now' (local days)."""
    hours = WINDOWS.get(window, 24.0)
    last = local_day(now)
    first = local_day(now - timedelta(hours=hours))
    return first, last, hours


def parse_r7_env_override() -> float | None:
    raw = os.environ.get(ENV_R7_MS, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def iter_terms(event: RecallEvent) -> Iterable[str]:
    """Frozen (E19): injected items' residual missing terms + missed_json.

    Deliberately excludes ``corpus_missing`` (df==0 query terms live in their
    own histogram so they cannot skew R2/R3 shares).
    """
    for item in event.items:
        for term in item.get("missing") or []:
            yield str(term)
    for term in event.missed or []:
        yield str(term)


__all__ = [
    "CAP_BYTES",
    "ENV_R7_MS",
    "DAILY_KEEP_DAYS",
    "HISTS",
    "MAX_CORPUS_MISSING",
    "MAX_DAILY_CORPUS_MISSING",
    "MAX_DAILY_MISSING",
    "MAX_ERROR_CHARS",
    "MAX_ITEMS",
    "MAX_MISSED_TERMS",
    "MAX_MATCHED_IDS",
    "MAX_MISSING_PER_ITEM",
    "MAX_QUERY_TRIM",
    "ORIGINS",
    "OUTCOMES",
    "REASONS",
    "RETENTION_DAYS",
    "ROW_COLUMNS",
    "RecallEvent",
    "SCHEMA_VERSION",
    "SEARCH_SOURCES",
    "SIGNALS",
    "THRESHOLDS",
    "VACUUM_MIN_DELETED",
    "LOW_COVERAGE_EDGE_INDEX",
    "WINDOWS",
    "add_days",
    "build_event",
    "day_range",
    "delivery_state",
    "DELIVERY_STATES",
    "drop_reasons",
    "empty_hist",
    "hist_add",
    "hist_bucket",
    "hist_max_upper",
    "hist_percentile",
    "hist_percentile_est",
    "hist_sum",
    "is_template_shape",
    "linear_quantile",
    "local_day",
    "parse_r7_env_override",
    "parse_utc_ts",
    "window_bounds",
    "item_projection",
    "iter_terms",
    "norm_query",
    "query_hash",
    "row_to_event",
    "tier_projection",
]
