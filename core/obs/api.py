"""ObsRecorder — the only facade the adapter is allowed to call.

Every method is fail-open: nothing here may raise into prefetch/sync_turn.
Suppressed writes are counted in-process and surfaced through memory_stats.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import model
from .store import ENV_OBS, ENV_OBS_DB, ObsStore, resolve_obs_path

RARE_TERMS_PER_MEMORY = 8
RARE_REUSE_MIN = 2
MAX_BATCH_CACHE = 64
DF_REFRESH_SYNC_TURNS = 200
DF_REFRESH_ROW_DELTA = 0.10
DF_BUILD_YIELD_EVERY = 64
DF_BACKGROUND_NAME = "ledger-obs-df"

_WORD = re.compile(r"[0-9a-z_]+|\w")


def _doc_tokens(text: str, branch: str | None = None) -> list[str]:
    """Document tokens for an explicit tokenizer branch (lowercased, deduped).

    The branch must come from the store (single source of truth); never rely
    on the interpreter default (jieba presence changes it silently).
    """
    try:
        from core import retrieval

        index_fn, _query_fn = retrieval.tokenizers(branch)
        raw = [str(t).lower() for t in index_fn(text or "") if str(t).strip()]
    except Exception:
        raw = [str(t).lower() for t in (text or "").split() if str(t).strip()]
    return list(dict.fromkeys(raw))


def build_df(texts: Iterable[str], *, branch: str | None = None) -> dict[str, int]:
    """Document frequency table over live memory texts (one pass, no index build).

    Yields the GIL every DF_BUILD_YIELD_EVERY documents so a background build
    on a large store never stalls the host event loop for seconds.
    """
    import time as _time

    df: dict[str, int] = {}
    for n, text in enumerate(texts):
        for token in _doc_tokens(text, branch):
            df[token] = df.get(token, 0) + 1
        if (n + 1) % DF_BUILD_YIELD_EVERY == 0:
            _time.sleep(0)
    return df


def build_df_from_store(store: Any, *, branch: str | None = None) -> dict[str, int]:
    """df table reusing the stored ``tokens`` column when row-compatible.

    Per-row rule (designer): reuse only when ``token_branch == branch`` and
    ``index_text`` is empty (tokens were index_fn(text)); otherwise fall back
    to ``_doc_tokens(text, branch)``. Keys must match build_df() exactly.
    """
    branch = branch if branch is not None else getattr(store, "branch", None)
    df: dict[str, int] = {}
    rows = store.live_rows_exact() if hasattr(store, "live_rows_exact") else None
    if rows is None:
        with store._conn_lock:
            rows = store.conn.execute(
                "SELECT text, tokens, token_branch, index_text FROM memories"
            ).fetchall()
    for r in rows:
        tokens_raw = r["tokens"] if isinstance(r, dict) or hasattr(r, "keys") else None
        if r["token_branch"] == branch and not (r["index_text"] or "").strip() and (r["tokens"] or "").strip():
            toks = list(dict.fromkeys(str(r["tokens"]).split()))
        else:
            toks = _doc_tokens(r["text"], branch)
        for t in toks:
            df[t] = df.get(t, 0) + 1
    return df


def rare_terms(text: str, df: Mapping[str, int], n: int = RARE_TERMS_PER_MEMORY, *, branch: str | None = None) -> list[str]:
    """Top-n rarest tokens by idf (E4); unknown tokens count as df=0."""
    import math

    total = len(df) if df else 0
    scored: list[tuple[float, str]] = []
    for token in _doc_tokens(text, branch):
        d = int(df.get(token, 0))
        idf = math.log(1.0 + (max(total, 1) - d + 0.5) / (d + 0.5))
        scored.append((idf, token))
    scored.sort(key=lambda kv: (-kv[0], kv[1]))
    return [tok for _idf, tok in scored[:n]]


def rare_terms_from_main(main_store: Any, text: str, n: int = RARE_TERMS_PER_MEMORY, *, branch: str | None = None) -> list[str]:
    """Ad-hoc rare terms for report traces (builds a df table from the main store)."""
    b = branch if branch is not None else getattr(main_store, "branch", None)
    rows = main_store.live_rows()
    df = build_df((row.text for row in rows), branch=b)
    return rare_terms(text, df, n, branch=b)


def obs_enabled(env: dict[str, str] | None = None) -> bool:
    raw = (env if env is not None else os.environ).get(ENV_OBS, "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


class ObsRecorder:
    """Adapter-facing facade. Disabled -> no-op shell, no file touched (C4)."""

    def __init__(
        self,
        path: str | os.PathLike[str] | None = None,
        *,
        enabled: bool | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.enabled = obs_enabled() if enabled is None else bool(enabled)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._stat_lock = threading.Lock()
        self.suppressed = 0  # E24-2: write failures only (lost events)
        self.last_error = ""
        self._degraded = False  # any failure, read or write
        self.write_ms_last = 0.0
        self.skipped_prefetch = 0
        self._batches: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._store: ObsStore | None = None
        if self.enabled:
            try:
                self._store = ObsStore(path if path is not None else resolve_obs_path(), now=self._now)
            except Exception as exc:  # pragma: no cover - path resolution fault
                self._degrade(exc)

    # -- clock (design §5.2) ------------------------------------------------

    def now(self) -> datetime:
        """The injected clock: events, rollup and reports all read time from here."""
        return self._now()

    # -- introspection ------------------------------------------------------

    @property
    def degraded(self) -> bool:
        return (
            self._degraded
            or self.suppressed > 0
            or bool(self._store and self._store.open_error)
        )

    def _degrade(self, exc: BaseException | str, *, counts_as_loss: bool = True) -> None:
        """Record a failure. Only write-path failures increment ``suppressed`` (E24-2)."""
        msg = f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) else str(exc)
        with self._stat_lock:
            self._degraded = True
            if counts_as_loss:
                self.suppressed += 1
            self.last_error = msg[: model.MAX_ERROR_CHARS]

    def note_suppressed(self, why: str = "") -> None:
        """Count a failure that happened outside the recorder (e.g. build_event)."""
        with self._stat_lock:
            self._degraded = True
            self.suppressed += 1
            if why:
                self.last_error = why[: model.MAX_ERROR_CHARS]

    # -- writes -------------------------------------------------------------

    def record_recall(self, event: model.RecallEvent) -> int | None:
        if not self.enabled or self._store is None:
            return None
        t0 = time.perf_counter()
        try:
            row_id = self._store.insert_event(event)
            self.write_ms_last = (time.perf_counter() - t0) * 1000.0
            return row_id
        except Exception as exc:
            self._degrade(exc)
            return None

    def record_ref(
        self,
        *,
        session_id: str,
        memory_id: str,
        signal: str,
        event_id: int | None = None,
        overlap_n: int = 0,
        origin: str = "live",
    ) -> int | None:
        if not self.enabled or self._store is None:
            return None
        try:
            return self._store.insert_ref(
                session_id=session_id,
                memory_id=memory_id,
                signal=signal,
                event_id=event_id,
                overlap_n=overlap_n,
                origin=origin,
            )
        except Exception as exc:
            self._degrade(exc)
            return None

    def record_delivery(
        self,
        event_id: int,
        injected_ids: Sequence[str] | None = None,
    ) -> bool:
        """C3 deliver segment: fail-open stamp of delivery detail (idempotent)."""
        if not self.enabled or self._store is None:
            return False
        try:
            return bool(
                self._store.record_delivery(
                    int(event_id), injected_ids=injected_ids, at=self._now()
                )
            )
        except Exception as exc:
            self._degrade(exc)
            return False

    # -- early-exit counter (E2) -------------------------------------------

    def skip_prefetch(self) -> None:
        """Count a prefetch that never ran a search (no event, no denominator)."""
        if not self.enabled:
            return
        with self._stat_lock:
            self.skipped_prefetch += 1

    # -- proxy reference signals (design §3.3 / E4) ------------------------

    def remember_batch(
        self,
        session_id: str,
        event_id: int | None,
        query_hash: str,
        items: Mapping[str, Sequence[str]],
    ) -> None:
        """Cache the last injected batch (rare words per memory), LRU <= 64 (E4)."""
        if not self.enabled:
            return
        with self._stat_lock:
            self._batches[session_id] = {
                "event_id": event_id,
                "query_hash": query_hash,
                "items": {str(mid): set(str(t) for t in terms) for mid, terms in items.items()},
            }
            self._batches.move_to_end(session_id)
            while len(self._batches) > MAX_BATCH_CACHE:
                self._batches.popitem(last=False)

    def _batch(self, session_id: str) -> dict[str, Any] | None:
        with self._stat_lock:
            batch = self._batches.get(session_id)
            if batch is not None:
                self._batches.move_to_end(session_id)
            return batch

    def on_turn_text(self, session_id: str, text: str) -> int:
        """``lexical_reuse`` proxy: new turn text reuses >=2 rare words of an injected item."""
        if not self.enabled or not text:
            return 0
        try:
            batch = self._batch(session_id)
            if batch is None:
                return 0
            tokens = set(_doc_tokens(text))
            n = 0
            for mid, rare in batch["items"].items():
                overlap = len(rare & tokens)
                if overlap >= RARE_REUSE_MIN:
                    if self.record_ref(
                        session_id=session_id, memory_id=mid, signal="lexical_reuse",
                        event_id=batch.get("event_id"), overlap_n=overlap,
                    ) is not None:
                        n += 1
            return n
        except Exception as exc:
            self._degrade(exc, counts_as_loss=False)
            return 0

    def on_search(self, session_id: str, query: str, result_ids: Sequence[str]) -> int:
        """``searched_again`` proxy: just-injected memory searched again (or same query)."""
        if not self.enabled or not query:
            return 0
        try:
            batch = self._batch(session_id)
            if batch is None:
                return 0
            hit_ids = [str(m) for m in result_ids if str(m) in batch["items"]]
            n = 0
            for mid in hit_ids[:5]:
                if self.record_ref(
                    session_id=session_id, memory_id=mid, signal="searched_again",
                    event_id=batch.get("event_id"), overlap_n=1,
                ) is not None:
                    n += 1
            if not hit_ids and model.query_hash(model.norm_query(query)) == batch.get("query_hash"):
                first_mid = next(iter(batch["items"]), None)
                if first_mid and self.record_ref(
                    session_id=session_id, memory_id=first_mid, signal="searched_again",
                    event_id=batch.get("event_id"), overlap_n=0,
                ) is not None:
                    n += 1
            return n
        except Exception as exc:
            self._degrade(exc, counts_as_loss=False)
            return 0

    # -- maintenance (cron) -------------------------------------------------

    def maintenance(self) -> dict[str, Any]:
        """rollup + retention; called from the existing 3h cron after archiving."""
        if not self.enabled or self._store is None:
            return {"skipped": True, "enabled": bool(self.enabled)}
        from . import rollup

        try:
            return rollup.maintenance(self._store, now=self._now())
        except Exception as exc:
            self._degrade(exc, counts_as_loss=False)
            return {"error": f"{type(exc).__name__}: {exc}"}

    # -- stats --------------------------------------------------------------

    def stats_block(self, anchor: dict[str, int] | None = None) -> dict[str, Any]:
        """``memory_stats["obs"]`` core block (design §4.5).

        Window metrics (hit_rate / p95_est / flags) are added by the report
        layer once rollup+report land; this block always answers
        "is obs alive, is it degrading, how big is it".
        """
        size = 0
        last_rollup = ""
        if self.enabled and self._store is not None:
            try:
                size = self._store.size_bytes()
                last_rollup = self._store.get_meta("last_rollup_day", "") or ""
            except Exception as exc:  # read path: degrade, never count as a lost event
                self._degrade(exc, counts_as_loss=False)
        out: dict[str, Any] = {
            "window": "24h",
            "enabled": bool(self.enabled),
            "degraded": self.degraded,
            "suppressed_writes": self.suppressed,
            "skipped_prefetch": self.skipped_prefetch,
            "size_bytes": size,
            "last_rollup_day": last_rollup,
            "last_write_ms": round(self.write_ms_last, 3),
        }
        if self.enabled and self._store is not None:
            try:
                from . import report

                out.update(report.summary_block(self._store, now=self._now()))
            except Exception as exc:  # summary is best-effort, never breaks memory_stats
                self._degrade(exc, counts_as_loss=False)
                out["degraded"] = True
        if anchor is not None:
            out["anchor"] = {
                "batches": anchor.get("batches", 0),
                "rows": anchor.get("rows", 0),
                "anchored_batches": anchor.get("anchored_batches", 0),
                "anchored_rows": anchor.get("anchored_rows", 0),
                "pending_rows": anchor.get("pending_rows", 0),
            }
        return out

    def close(self) -> None:
        store, self._store = self._store, None
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


__all__ = [
    "ENV_OBS",
    "ENV_OBS_DB",
    "ObsRecorder",
    "build_df",
    "obs_enabled",
    "rare_terms",
    "rare_terms_from_main",
    "resolve_obs_path",
]
