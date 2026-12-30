"""MemoryProvider adapter for the ledger store (architecture §4/§5/§7).

The only place that imports Hermes internals. Everything it stores comes from
``initialize()``'s kwargs on this instance (no module-level profile state: one
gateway process serves several profiles, each with its own provider instance).

Contract details that are easy to get wrong and are pinned by tests:

* ``agent_context`` is read in ``initialize`` and checked in ``sync_turn``: a
  non-primary turn writes nothing. Storing the value is what makes the gate work.
* ``resumed`` replay dedupe only applies to the first ``ceil(message_count/2)``
  ``sync_turn`` calls of a resumed session. Outside that window no turn is ever
  deduped — two identical confirmations in a new session are real turns.
  A resumed session without ``message_count`` (old gateway) falls back to
  whole-session content dedupe.
* Every read of memory content goes through the store's resolved row
  (``matched_memory_id`` -> supersede chain -> current row); nothing here formats
  a row that was superseded.
* ``RecallStatus.count`` always mirrors the *last* prefetch, zero included.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time as _time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Optional

from agent.memory_provider import MemoryProvider, RecallStatus

from adapter.topics import heuristic_topics, project_slug, resolve_project
from core import lifecycle
from core.models import Evidence, TieredResult
from core.obs import api as _obs_api
from core.obs.api import ObsRecorder
from core.obs.model import build_event as _build_obs_event
from core.paths import backup_paths as _backup_paths
from core.paths import resolve_db_path
from core.query_clean import (
    ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES,
    MAX_TOOL_QUERY_CHARS,
    clean_prefetch_query,
    match_template_prefix,
    parse_template_prefixes,
    truncate_text,
)

RAW_TURN_MAX_CHARS = 8000  # raw_turn storage cap (head 4000 + newline + tail 3999)
from core.store import (
    MAX_CONTENT_CHARS,
    DEFAULT_SEARCH_DEADLINE_MS,
    DEFAULT_WARM_WAIT_MS,
    ENV_SEARCH_DEADLINE_MS,
    ENV_WARM_WAIT_MS,
    LedgerStore,
    budget_cap,
    parse_deadline_ms,
    parse_search_deadline,
    parse_warm_wait_ms,
)
from core.taxonomy import TaxonomyError, build_tags, content_hash, normalize_tag

PROVIDER_LABEL = "ledger"

DEFAULT_BUDGETS = (2, 3, 2, 3)
DEFAULT_FINAL_LIMIT = 10
DEFAULT_PER_TIER_LIMIT = 8
MAX_ITEM_CHARS = 200  # D2: display snippet window; stored text/index tokens are never cut
DEFAULT_MIN_COVERAGE = 0.0  # D1 admission OFF by default (ruling 32); env can turn it on
ENV_MIN_COVERAGE = "LEDGER_MIN_COVERAGE"
DEFAULT_TOOL_DEADLINE_MS = 2000.0  # P1-1: memory_search loose deadline
ENV_TOOL_DEADLINE = "LEDGER_MEMORY_SEARCH_DEADLINE_MS"
MAX_PENDING_BATCHES = 8  # FIFO of unanchored recall batches per session
# V1 entry caps (issues/2026-12-27_entry-validation-and-rust-spike.md §1.1)
MAX_SYNC_USER_CHARS = 100_000
MAX_SYNC_ASSISTANT_CHARS = 100_000
MAX_SYNC_MESSAGES = 200
MAX_SYNC_MESSAGES_CHARS = 200_000
MAX_ON_MEMORY_WRITE_CHARS = 100_000
MAX_ID_CHARS = 128
MAX_DUPLICATE_GROUPS = 200
MAX_ANCHOR_IDS = 1000
MAX_ANCHOR_CARRIER_CHARS = 128
MAX_TOOL_ARGS_CHARS = 256_000
MAX_TOOL_TAGS = 1024
MAX_TAG_CHARS = 128
MAX_TOOL_KINDS = 32
# C2: at most this many active rows go into the compaction carry text.
CARRY_MAX_LINES = 20
ANCHOR_REF_BYTES = 4  # ref=<8 hex chars> in the recall header line
MAX_MISSING_TERMS = 10
LEDGER_RETENTION_DAYS = 7



def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _window_terms(query: str, branch: str | None = None) -> list[str]:
    """Query-side tokens for the display window (explicit branch, never the
    interpreter default: jieba presence must not silently switch vocabularies)."""
    try:
        from core import retrieval

        _index_fn, query_fn = retrieval.tokenizers(branch)
        return [t for t in query_fn(query or "") if t and t.strip()]
    except Exception:
        return []


def hit_window(text: str, query: str, limit: int = MAX_ITEM_CHARS, *, branch: str | None = None) -> str:
    """Display snippet: the ``limit``-char window with the densest query hits (D2).

    Ruling 30/32 (R3): positions are located **in the original text** with
    ``re.finditer(..., re.IGNORECASE)`` — never via ``text.lower()`` index
    arithmetic, because ``lower()`` does not preserve length (``İ`` becomes two
    code points) and every position after such a character would be shifted.
    Terms come from the tokenizer already lowercased; ``re.IGNORECASE`` does
    the folding without moving offsets.

    Density counts distinct hit positions (a position hit by several query
    terms counts once); scanning left to right replaces the best window only on
    a strictly greater count, so ties keep the leftmost window. The slice is
    taken from the original text (case preserved), the core is exactly
    ``limit`` chars and the ``…`` markers are extra. No hit → head cut.
    """
    if not text:
        return ""
    if len(text) <= limit:
        return text
    terms = list(dict.fromkeys(t.lower() for t in _window_terms(query, branch) if t and t.strip()))
    positions: set[int] = set()
    for term in terms:
        for hit in re.finditer(re.escape(term), text, re.IGNORECASE):
            positions.add(hit.start())
    if not positions:
        return text[:limit] + "…"
    ordered = sorted(positions)
    best_start, best_count = ordered[0], 0
    for i, pos in enumerate(ordered):
        end = pos + limit
        count = 0
        for later in ordered[i:]:
            if later < end:
                count += 1
            else:
                break
        if count > best_count:
            best_count, best_start = count, pos
    start = max(0, min(best_start, len(text) - limit))
    end = start + limit
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"

def _profile_from_home(hermes_home: str | None) -> str:
    """``.../profiles/<name>`` -> <name>; the default home -> 'default'."""
    if not hermes_home:
        return "default"
    p = Path(hermes_home)
    if p.parent.name == "profiles":
        return project_slug(p.name, "default")
    return "default"


def _project_from_cwd(cwd: str | None, hermes_home: str | None) -> str:
    """Project slug for live writes (D6).

    Hermes 1.0.6 passes ``agent_workspace`` as the constant ``"hermes"``
    (agent_init_memory_provider.py:167); the real working directory arrives as
    ``kwargs["cwd"]`` (agent.session_cwd). No cwd -> ``general`` rather than the
    meaningless ``project:hermes``.
    """
    return resolve_project(cwd=cwd or None, hermes_home=hermes_home or None)


def _truncate_chars(text: Any, limit: int) -> tuple[str, bool]:
    value = text if isinstance(text, str) else str(text or "")
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _trim_messages(
    messages: Any,
    max_count: int = MAX_SYNC_MESSAGES,
    max_chars: int = MAX_SYNC_MESSAGES_CHARS,
) -> tuple[Any, bool]:
    """Keep the last ``max_count`` messages within ``max_chars`` total text."""
    if not isinstance(messages, (list, tuple)):
        return messages, False
    msgs = list(messages)
    truncated = False
    if len(msgs) > max_count:
        msgs = msgs[-max_count:]
        truncated = True
    kept_rev: list[Any] = []
    total = 0
    for m in reversed(msgs):
        try:
            text = message_text(m) if isinstance(m, dict) else str(m)
        except Exception:
            text = ""
        text = text or ""
        if total + len(text) > max_chars:
            truncated = True
            continue
        kept_rev.append(m)
        total += len(text)
    if len(kept_rev) != len(msgs):
        truncated = True
    return list(reversed(kept_rev)), truncated


def _validate_tags_arg(raw_tags: Any, *, name: str = "tags") -> list[str]:
    if isinstance(raw_tags, str):
        raw_tags = [t for t in raw_tags.replace(",", " ").split() if t]
    if raw_tags is None:
        return []
    if not isinstance(raw_tags, (list, tuple)):
        raise ValueError(f"{name} must be a list of strings")
    tags = [str(t) for t in raw_tags]
    if len(tags) > MAX_TOOL_TAGS:
        raise ValueError(f"{name} has {len(tags)} entries, over {MAX_TOOL_TAGS}")
    for t in tags:
        if len(t) > MAX_TAG_CHARS:
            raise ValueError(f"{name} entry longer than {MAX_TAG_CHARS} chars")
    return tags


def _require_id(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} is required")
    if len(value) > MAX_ID_CHARS:
        raise ValueError(f"{key} is longer than {MAX_ID_CHARS} chars")
    return value


def _clamp_float(
    raw: Any, default: float, lo: float, hi: float, *, name: str, lo_open: bool = False, warnings: list[str]
) -> float:
    try:
        value = float(raw)
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("nan")
    except (TypeError, ValueError):
        warnings.append(f"{name}={raw!r} invalid, using default {default}")
        return default
    ok_lo = value > lo if lo_open else value >= lo
    if not (ok_lo and value <= hi):
        warnings.append(f"{name}={value!r} out of range, clamped")
        value = min(max(value, lo), hi)
        if lo_open and value == lo:
            value = default
    return value


def _turn_text(user_content: str, assistant_content: str) -> str:
    """Verbatim turn exchange: question first, answer second."""
    return f"{user_content or ''}\n{assistant_content or ''}"


def _as_kind_list(kind: Any) -> list[str] | None:
    if kind is None:
        return None
    if isinstance(kind, str):
        kind = [kind]
    return [str(k) for k in kind if str(k).strip()] or None


def message_text(msg: dict[str, Any]) -> str:
    """Text the host would actually show for a message: api_content sidecar first.

    ``api_content`` is the composed user content (clean text + injected recall)
    and may be a string or a list of content blocks.
    """
    for key in ("api_content", "content"):
        value = msg.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, list):
            parts = [
                str(block.get("text") or "")
                for block in value
                if isinstance(block, dict) and block.get("type") in (None, "text", "input_text")
            ]
            joined = "".join(parts)
            if joined:
                return joined
    return ""


def message_row_id(msg: dict[str, Any]) -> str | None:
    """The host row id of a live message dict, or None when it has not been stamped.

    Hermes stamps ``_row_id`` (int) on a message dict once its row exists
    (agent/turn_context.py, ``_stamp_api_content_sidecar``). ``id``/``message_id``
    are accepted for harness-shaped dicts. Anything non-numeric is ignored: a
    guess here would anchor to a carrier that does not exist.
    """
    for key in ("_row_id", "id", "message_id", "rowid"):
        value = msg.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return str(value)
        if isinstance(value, str) and value.strip().isdigit():
            return value.strip()
    return None


def parse_min_coverage(raw: Any) -> tuple[float, str | None]:
    """Parse ``LEDGER_MIN_COVERAGE``: unset -> 0 (admission off), bad -> 0 + warning.

    Ruling 32: the mechanism stays, the default is OFF. Under the corrected df
    definition (R1/R2) a 0.05 threshold dropped 2 gold queries on the live replay
    (retr 26->24/27) for 1.6pp of waste; any non-zero threshold must be
    calibrated on the frozen fixtures + e2e first.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_MIN_COVERAGE, None
    try:
        if isinstance(raw, bool):
            raise ValueError("bool")
        value = float(raw)
        if value != value or value in (float("inf"), float("-inf")) or value < 0.0:
            raise ValueError("out of range")
    except (TypeError, ValueError):
        return (
            DEFAULT_MIN_COVERAGE,
            f"invalid {ENV_MIN_COVERAGE} {raw!r}; using default {DEFAULT_MIN_COVERAGE:g}",
        )
    return value, None


def parse_tool_deadline(raw: Any) -> tuple[float, str | None]:
    """Parse ``LEDGER_MEMORY_SEARCH_DEADLINE_MS`` (default 2000ms, bad -> default + warning)."""
    return parse_deadline_ms(raw, default=DEFAULT_TOOL_DEADLINE_MS, env_name=ENV_TOOL_DEADLINE)


def _load_search_config() -> tuple[
    tuple[int, int, int, int], int, int, float, float, float, float, tuple[str, ...], str | None
]:
    """Tier budgets / limits / coverage admission / deadline from env.

    ``LEDGER_TIER_BUDGETS=2,3,2,3`` · ``LEDGER_FINAL_LIMIT=10`` · ``LEDGER_PER_TIER_LIMIT=8``
    · ``LEDGER_MIN_COVERAGE=0`` (default 0 = admission off; >0 enables it)
    · ``LEDGER_SEARCH_DEADLINE_MS=4000`` (internal tiered_search deadline;
    bad value -> default + config_warning, 0 disables)
    """
    raw = os.environ.get("LEDGER_TIER_BUDGETS", "").strip()
    budgets = DEFAULT_BUDGETS
    if raw:
        try:
            parts = [int(p) for p in raw.replace(" ", "").split(",") if p]
            if len(parts) == 4 and all(p >= 0 for p in parts):
                budgets = (parts[0], parts[1], parts[2], parts[3])
        except ValueError:
            pass
    try:
        final_limit = max(1, int(os.environ.get("LEDGER_FINAL_LIMIT", DEFAULT_FINAL_LIMIT)))
    except ValueError:
        final_limit = DEFAULT_FINAL_LIMIT
    try:
        per_tier = max(1, int(os.environ.get("LEDGER_PER_TIER_LIMIT", DEFAULT_PER_TIER_LIMIT)))
    except ValueError:
        per_tier = DEFAULT_PER_TIER_LIMIT
    min_coverage, warning = parse_min_coverage(os.environ.get(ENV_MIN_COVERAGE, ""))
    deadline_ms, deadline_warning = parse_search_deadline(
        os.environ.get(ENV_SEARCH_DEADLINE_MS, "")
    )
    tool_deadline_ms, tool_warning = parse_tool_deadline(
        os.environ.get(ENV_TOOL_DEADLINE, "")
    )
    warm_wait_ms, warm_warning = parse_warm_wait_ms(os.environ.get(ENV_WARM_WAIT_MS, ""))
    from core import retrieval as _retrieval

    _zh_on, zh_warning = _retrieval.parse_zh_stopwords(
        os.environ.get(_retrieval.ENV_ZH_STOPWORDS, "")
    )
    # Contract C1: the tokenizer branch is resolved through the single source
    # in core.retrieval (default bigram; jieba only when explicitly requested
    # and importable). Its warning joins the provider's config_warning list.
    _tb_branch, tokenizer_warning = _retrieval.resolve_tokenizer_branch(
        os.environ.get(_retrieval.TOKENIZER_BRANCH_ENV, "")
    )
    warnings = [
        w
        for w in (warning, deadline_warning, tool_warning, warm_warning, zh_warning,
                  tokenizer_warning)
        if w
    ]
    # issue #1 claim 1: operator-supplied template short-circuit prefixes.
    template_prefixes, tpl_warning = parse_template_prefixes(
        os.environ.get(ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES, "")
    )
    if tpl_warning:
        warnings.append(tpl_warning)
    cap = budget_cap(budgets, (True, True, True, True), True)
    if cap > final_limit:
        warnings.append(
            f"tier budgets can keep up to {cap} entries but final_limit is {final_limit};"
            f" recall will fail until LEDGER_TIER_BUDGETS / LEDGER_FINAL_LIMIT are fixed"
        )
    return budgets, final_limit, per_tier, min_coverage, deadline_ms, tool_deadline_ms, (
        warm_wait_ms
    ), template_prefixes, ("; ".join(warnings) if warnings else None)


class LedgerProvider(MemoryProvider):
    """Hermes MemoryProvider backed by the local ledger SQLite store."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._store: LedgerStore | None = None
        self._init_error = ""
        self._session_id = ""
        self._hermes_home = ""
        self._platform = ""
        self._agent_context = ""
        self._agent_identity: Any = None
        self._agent_workspace = ""
        self._cwd = ""
        self._parent_session_id = ""
        self._user_id = ""
        self._user_id_alt = ""
        self._resumed = False
        self._message_count: int | None = None
        self._notice_callback: Any = None
        self._project = "general"
        self._profile = "default"
        self._budgets = DEFAULT_BUDGETS
        self._final_limit = DEFAULT_FINAL_LIMIT
        self._per_tier_limit = DEFAULT_PER_TIER_LIMIT
        self._min_coverage = DEFAULT_MIN_COVERAGE
        self._deadline_ms = DEFAULT_SEARCH_DEADLINE_MS
        self._tool_deadline_ms = DEFAULT_TOOL_DEADLINE_MS
        self._warm_wait_ms = DEFAULT_WARM_WAIT_MS
        self._template_prefixes: tuple[str, ...] = ()
        self._config_warning: str | None = None
        self._prefetch_cache: dict[str, tuple[str, TieredResult]] = {}
        # Recall batches whose carrier message row is not known yet: sid -> FIFO list
        # of {"ref", "ids": [(memory_id, version), ...]}. Each injected batch carries a
        # one-shot ref token in its header; a later host message list binds a batch to
        # the message whose api_content holds that ref and a numeric _row_id.
        self._pending_anchor: dict[str, list[dict[str, Any]]] = {}
        self._anchor_stats: dict[str, int] = {
            "batches": 0,
            "anchored_batches": 0,
            "rows": 0,
            "anchored_rows": 0,
        }
        # C2 reconcile counters (reset with the anchor stats on initialize).
        self._reconcile_stats: dict[str, int] = {
            "alive_n": 0,
            "carried_n": 0,
            "gone_n": 0,
            "unbound_n": 0,
            "carried_unknown_n": 0,
            "released_n": 0,
        }
        self._memory_write_warning = ""
        self._last_recall: dict[str, Any] | None = None
        self._obs: ObsRecorder | None = None
        self._obs_df: dict[str, int] = {}
        self._obs_df_rows = 0
        self._obs_df_sync = 0
        self._obs_df_lock = threading.RLock()
        self._obs_df_thread: threading.Thread | None = None
        self._search_warm = False  # E30-2: first search in this process is a cold start
        self._seen: set[tuple[str, str]] = set()
        self._sync_calls = 0
        self._ledger_migrated = 0

    # -- identity / availability --------------------------------------------

    @property
    def name(self) -> str:
        return PROVIDER_LABEL

    def is_available(self) -> bool:
        try:
            path = resolve_db_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            # B09: one unique probe name per call -- a shared ``.ledger-probe``
            # races between threads/providers (one unlinks while the other reads)
            # and produced false "not writable" answers in a multi-profile gateway.
            probe = path.parent / (
                f".ledger-probe-{os.getpid()}-{threading.get_ident()}-{secrets.token_hex(4)}"
            )
            try:
                probe.write_text("", encoding="utf-8")
            finally:
                try:
                    probe.unlink()
                except FileNotFoundError:
                    pass
            self._init_error = ""
            return True
        except OSError as exc:
            self._init_error = f"ledger store not writable: {exc}"
            return False

    def unavailable_reason(self) -> str:
        if not self._init_error:
            return ""
        return f"ledger: {self._init_error} (store path: {resolve_db_path()})"

    def backup_paths(self) -> list[str]:
        """Works without initialize(): computed from the path rules alone."""
        return _backup_paths(self._store.path if self._store is not None else None)

    def system_prompt_block(self) -> str:
        return ""

    # -- lifecycle -----------------------------------------------------------

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        with self._lock:
            self._session_id = session_id or ""
            self._hermes_home = str(kwargs.get("hermes_home") or "")
            self._platform = str(kwargs.get("platform") or "")
            self._agent_context = str(kwargs.get("agent_context") or "primary").strip() or "primary"
            self._agent_identity = kwargs.get("agent_identity")
            self._agent_workspace = str(kwargs.get("agent_workspace") or "")
            self._cwd = str(kwargs.get("cwd") or "")
            self._parent_session_id = str(kwargs.get("parent_session_id") or "")
            self._user_id = str(kwargs.get("user_id") or "")
            self._user_id_alt = str(kwargs.get("user_id_alt") or "")
            self._resumed = bool(kwargs.get("resumed") or False)
            raw_count = kwargs.get("message_count")
            self._message_count = (
                int(raw_count) if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool) else None
            )
            self._notice_callback = kwargs.get("notice_callback")
            self._project = _project_from_cwd(self._cwd, self._hermes_home)
            self._profile = _profile_from_home(self._hermes_home)
            (
                self._budgets,
                self._final_limit,
                self._per_tier_limit,
                self._min_coverage,
                self._deadline_ms,
                self._tool_deadline_ms,
                self._warm_wait_ms,
                self._template_prefixes,
                self._config_warning,
            ) = _load_search_config()
            self._prefetch_cache = {}
            self._pending_anchor = {}
            self._anchor_stats = {"batches": 0, "anchored_batches": 0, "rows": 0, "anchored_rows": 0}
            self._reconcile_stats = {"alive_n": 0, "carried_n": 0, "gone_n": 0, "unbound_n": 0, "carried_unknown_n": 0, "released_n": 0}
            self._last_recall = None
            self._obs_df = {}
            self._obs_df_rows = 0
            self._obs_df_sync = 0
            self._search_warm = False
            self._sync_calls = 0
            self._ledger_migrated = 0
            self._memory_write_warning = ""
            self._seen = set()
            if self._store is None:
                try:
                    self._store = LedgerStore()
                    self._init_error = ""
                except Exception as exc:  # keep the host alive; report via unavailable_reason
                    self._init_error = f"{type(exc).__name__}: {exc}"
                    self._store = None
            self._init_obs()
            self._start_prewarm()
            # df build is serialized AFTER the index prewarm (see _obs_df_worker):
            # both retokenise the whole corpus; df only feeds rare-term proxies
            # and must never steal the GIL from the recall prewarm.
            self._refresh_obs_df_async()

    def _start_prewarm(self) -> None:
        """Kick the store's background single-flight index prewarm (P0-3).

        Fail-open: a prewarm fault must never break initialize; the first
        search then simply builds synchronously as before.
        """
        store = self._store
        if store is None:
            return
        try:
            scopes: list[tuple[list[str] | None, None]] = []
            if self._session_id:
                scopes.append(([normalize_tag(f"session:{self._session_id}")], None))
            if self._project:
                scopes.append(([normalize_tag(f"project:{self._project}")], None))
            if self._profile:
                scopes.append(([normalize_tag(f"profile:{self._profile}")], None))
            store.start_prewarm(scopes)
        except Exception:
            pass

    def shutdown(self) -> None:
        with self._lock:
            if self._store is not None:
                try:
                    self._store.close()
                finally:
                    self._store = None
            self._prefetch_cache = {}
            self._pending_anchor = {}
            self._anchor_stats = {"batches": 0, "anchored_batches": 0, "rows": 0, "anchored_rows": 0}
            self._reconcile_stats = {"alive_n": 0, "carried_n": 0, "gone_n": 0, "unbound_n": 0, "carried_unknown_n": 0, "released_n": 0}
            self._last_recall = None
            self._obs_df = {}
            self._obs_df_rows = 0
            self._search_warm = False
            obs, self._obs = self._obs, None
            if obs is not None:
                obs.close()

    def on_session_switch(
        self, new_session_id: str, *, parent_session_id: str = "", reset: bool = False,
        rewound: bool = False, reason: str = "", **kwargs: Any,
    ) -> None:
        """Rebind per-session state. A compression rotation (``reason="compression"``)
        moves the old session's *active* injection-ledger rows to the new session
        (released rows stay behind as history). D13: the move is not a promise of
        "no re-injection" -- migrated rows have no carrier and are settled on the
        new transcript's next reconciliation (carrier_line found -> re-bound, not
        found -> released -> claimable again, so re-injection is allowed)."""
        with self._lock:
            old_sid = self._session_id
            target = new_session_id or ""
            if (
                reason == "compression"
                and not reset
                and old_sid
                and target
                and old_sid != target
                and self._store is not None
            ):
                try:
                    moved = self._store.migrate_ledger(old_sid, target)
                except Exception:
                    moved = 0
                self._ledger_migrated += moved
                self._pending_anchor.pop(old_sid, None)
            self._session_id = target
            if parent_session_id:
                self._parent_session_id = parent_session_id
            if reset:
                self._resumed = False
                self._message_count = None
                self._sync_calls = 0
                self._seen = set()
                # B06: a reset discards every unanchored batch, not only the new sid's
                self._pending_anchor.clear()
                self._anchor_stats = {"batches": 0, "anchored_batches": 0, "rows": 0, "anchored_rows": 0}
                self._reconcile_stats = {"alive_n": 0, "carried_n": 0, "gone_n": 0, "unbound_n": 0, "carried_unknown_n": 0, "released_n": 0}
                self._last_recall = None
            self._prefetch_cache = {}

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        with self._lock:
            store = self._store
            if store is not None:
                store.prune_ledger(days=LEDGER_RETENTION_DAYS)
                try:
                    # raw_turn retention window (7d / 200 per session / 2MB /
                    # global 5000) rides the same session-end hook; fail-open.
                    store.trim_raw_turns()
                except Exception:
                    pass
            self._pending_anchor.pop(self._session_id, None)
            self._prefetch_cache = {}

    # -- recall --------------------------------------------------------------

    def _scope_kwargs(self, session_id: str) -> dict[str, Any]:
        return {
            "session_id": session_id or self._session_id,
            "project": self._project,
            "profile": self._profile,
        }

    def _run_search(self, query: str, session_id: str, *,
                    entry_budget_ms: float | None = None) -> TieredResult:
        assert self._store is not None
        cold = not self._search_warm
        self._search_warm = True
        result = self._store.tiered_search(
            query,
            **self._scope_kwargs(session_id),
            budgets=self._budgets,
            per_tier_limit=self._per_tier_limit,
            final_limit=self._final_limit,
            min_coverage=self._min_coverage,
            deadline_ms=self._deadline_ms,
            warm_wait_ms=self._warm_wait_ms,
            entry_budget_ms=entry_budget_ms,
        )
        try:
            result.cold_start = cold  # E30-2 diagnostic: first search builds the index
        except Exception:
            pass
        return result

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """Background warm-up: runs the tiered search, prefetch() consumes it.

        P0-B: the query is cleaned here (same pure function as ``prefetch``) and
        the used text is both the search input and the cache key.
        """
        sid = session_id or self._session_id
        # issue #1 claim 1: byte-exact template/notification match runs BEFORE
        # cleaning; a hit never searches and drops any warmed cache for sid.
        if match_template_prefix(query, self._template_prefixes) is not None:
            with self._lock:
                self._prefetch_cache.pop(sid, None)
            return
        used = clean_prefetch_query(query).text
        if not used:
            return
        store = self._store
        if store is None:
            return
        try:
            result = self._run_search(used, sid)
        except Exception:
            return
        with self._lock:
            if len(self._prefetch_cache) > 8:
                self._prefetch_cache.clear()
            self._prefetch_cache[sid] = (used, result)

    def _take_cached(self, query: str, session_id: str) -> TieredResult | None:
        with self._lock:
            entry = self._prefetch_cache.pop(session_id, None)
        if entry is None:
            return None
        cached_query, result = entry
        return result if cached_query == query else None

    def prefetch(self, query: str, *, session_id: str = "", budget_ms: int | None = None,
                 service_budget: bool = False) -> str:
        """Prefetch. ``budget_ms`` (contract 3 §3.2, additive, service transport):
        client remaining wall clock; effective entry budget =
        min(ENTRY_BUDGET_MS, budget_ms - 200), clamped to 0 (= degrade at once).
        ``service_budget=True`` records the two additive phase keys even when no
        client budget was sent (``budget_source="default"``)."""
        sid = session_id or self._session_id
        store = self._store
        entry_budget: float | None = None
        phase_extra: dict[str, Any] | None = None
        if budget_ms is not None or service_budget:
            from core.store import ENTRY_BUDGET_MS

            if budget_ms is not None:
                b = int(budget_ms)
                eff = min(ENTRY_BUDGET_MS, b - 200)
                # store-level entry_budget_ms <= 0 means DISABLED (no wall clock),
                # never "degrade now": the adapter/service layer must never emit
                # 0 or a negative budget. budget_ms - 200 <= 0 -> 1.0ms (minimal
                # positive -> _entry_bounds expires at once -> degraded).
                entry_budget = float(eff) if eff > 0 else 1.0
                phase_extra = {"budget_source": "client", "client_budget_ms": max(0, b)}
            else:
                phase_extra = {"budget_source": "default", "client_budget_ms": 0}
        prefix = match_template_prefix(query, self._template_prefixes)
        if prefix is not None:
            # issue #1 §3.3: a template/notification head never touches the
            # store (no cache take, no claim, no index/prewarm); one
            # recall_event with matched_prefix is recorded and "" returned.
            # skip_prefetch() is NOT called: short-circuits DO produce a row.
            started_sc = _time.perf_counter()
            self._remember_recall(sid, query, [], None)
            self._record_obs(
                sid, query, [], None, started_sc,
                used_query="", used_flags=(), matched_prefix=prefix,
            )
            return ""
        cleaned = clean_prefetch_query(query)
        used = cleaned.text
        used_flags = cleaned.flags
        if store is None or not used:
            # No search runs on this path, so it never becomes a recall_event
            # (keeps zero_hit_rate free of calls that never hit the pipeline).
            self._remember_recall(sid, used, [], None)
            if self._obs is not None:
                self._obs.skip_prefetch()
            return ""
        started = _time.perf_counter()
        result: TieredResult | None = None
        selected: list[Evidence] = []
        cached = False
        try:
            cached_result = self._take_cached(used, sid)
            if cached_result is not None:
                result, cached = cached_result, True
            else:
                result = self._run_search(used, sid, entry_budget_ms=entry_budget)
            if phase_extra is not None and result is not None:
                result.phase = {**(result.phase or {}), **phase_extra}
            # Render every candidate line BEFORE the ledger write: a formatting error
            # must leave no ledger row behind (P1-7).
            line_for = {ev.memory_id: self._evidence_line(ev, used) for ev in result.evidence}
            # P1-2: claim atomically (filter + record in one transaction) so two
            # concurrent prefetches of the same session can never both deliver a row.
            claimed = store.claim_injections(
                sid,
                [(ev.memory_id, ev.version) for ev in result.evidence],
                carrier_lines=line_for,
            )
            by_id = {ev.memory_id: ev for ev in result.evidence}
            selected = [by_id[mid] for mid, _ver, _carrier in claimed if mid in by_id]
            ref = secrets.token_hex(ANCHOR_REF_BYTES)
            text = self._assemble(selected, line_for, result, sid, ref) if selected else ""
        except Exception as exc:  # recall must never break a turn
            err = f"{type(exc).__name__}: {exc}"
            self._remember_recall(sid, used, [], None, error=err)
            self._record_obs(
                sid,
                query,
                [],
                None,
                started,
                error=err,
                cached=cached,
                used_query=used,
                used_flags=used_flags,
            )
            return ""
        # Observed segment ends before _remember_recall (design §3.1: _run_search
        # + claim + assemble); ledger/status bookkeeping is not recall latency.
        elapsed_ms = (_time.perf_counter() - started) * 1000.0
        self._remember_recall(sid, used, selected, result)
        row_id = self._record_obs(
            sid,
            query,
            selected,
            result,
            started,
            elapsed_ms=elapsed_ms,
            cached=cached,
            used_query=used,
            used_flags=used_flags,
        )
        if selected:
            # The anchor batch carries the obs row id so the delivery segment
            # (C3) can be stamped when the host actually binds the carrier.
            with self._lock:
                queue = self._pending_anchor.setdefault(sid, [])
                queue.append(
                    {
                        "ref": ref,
                        "ids": [(ev.memory_id, ev.version) for ev in selected],
                        "event_id": row_id,
                    }
                )
                del queue[:-MAX_PENDING_BATCHES]  # keep the newest batches
                self._anchor_stats["batches"] += 1
                self._anchor_stats["rows"] += len(selected)
        return text

    def _init_obs(self) -> None:
        """(Re)create the obs facade. Fail-open: obs must never block recall."""
        old, self._obs = self._obs, None
        if old is not None:
            old.close()
        try:
            self._obs = ObsRecorder()
        except Exception:
            self._obs = None

    OBS_DF_SYNC_ROWS = 200  # <= rows: inline df build; larger: background thread

    def _refresh_obs_df(self) -> None:
        """Build the df table once per initialize / refresh (E4); fail-open."""
        obs = self._obs
        store = self._store
        if obs is None or not obs.enabled or store is None:
            return
        with self._obs_df_lock:
            try:
                branch = getattr(store, "branch", None)
                rows = store.live_rows()
                df = _obs_api.build_df_from_store(store, branch=branch)
                self._obs_df = df
                self._obs_df_rows = len(rows)
            except Exception:  # cache miss -> no proxy signals, never a failed turn
                self._obs_df = {}
                self._obs_df_rows = 0

    def _obs_df_worker(self) -> None:
        """Background df build: wait for the index prewarm to finish first.

        Serialization (designer ruling): prewarm on a 1x/2x store is the recall
        critical path (2.1s/7-9s); the df retokenisation is ~30s of pure CPU on
        the same GIL. Running both at once stretched prewarm from 2.1s to >40s
        and the first prefetch degraded to an empty result. So this thread
        blocks on wait_warm() first, and only then builds the df table.
        """
        store = self._store
        try:
            if store is not None:
                store.wait_warm(timeout=180.0)
        except Exception:
            pass
        self._refresh_obs_df()

    def _refresh_obs_df_async(self, *, only_if_empty: bool = False) -> bool:
        """Background df refresh: initialize/first recall never block on 30s of
        tokenisation (6274 rows ~33s); the table fills in on a daemon thread
        and rare-term proxies resume once it lands. Single-flight per provider.
        """
        obs = self._obs
        if obs is None or not obs.enabled or self._store is None:
            return False
        with self._obs_df_lock:
            if only_if_empty and self._obs_df:
                return False
            try:
                limit = int(self.OBS_DF_SYNC_ROWS)
                small = limit > 0 and self._store.count() <= limit
            except Exception:
                small = False
            if small:
                # tiny stores: build inline (milliseconds, deterministic for tests)
                self._refresh_obs_df()
                return True
            if self._obs_df_thread is not None and self._obs_df_thread.is_alive():
                return True
            t = threading.Thread(
                target=self._obs_df_worker,
                name=_obs_api.DF_BACKGROUND_NAME,
                daemon=True,
            )
            self._obs_df_thread = t
            t.start()
            return True

    def _record_obs(
        self,
        sid: str,
        query: str,
        selected: list[Evidence],
        result: TieredResult | None,
        started: float,
        *,
        error: str = "",
        cached: bool = False,
        elapsed_ms: float | None = None,
        used_query: str | None = None,
        used_flags: Sequence[str] = (),
        matched_prefix: str = "",
    ) -> int | None:
        """Write one obs recall event; runs outside ``self._lock`` (design §2.2).

        Event is fully built before the write so a builder fault is one
        suppressed counter increment, never a partial row or a raised call.
        Returns the inserted row id (None when obs is off or the write failed)
        so the delivery segment can stamp ``delivered_at`` on the same row.
        """
        obs = self._obs
        if obs is None or not obs.enabled:
            return None
        try:
            observed = elapsed_ms if elapsed_ms is not None else (_time.perf_counter() - started) * 1000.0
            timings = {
                "duration_ms": observed,
                "search_ms": result.duration_ms if result is not None else 0.0,
                # A warm prefetch consumed a result searched earlier (queue_prefetch);
                # its measured search_ms travels on the result, the source is recorded
                # so reports never mistake the warm path for a 0 ms search.
                "source": "cache" if cached else "search",
            }
            event = _build_obs_event(
                obs.now(),
                sid,
                query,
                selected,
                result,
                timings,
                error,
                profile=self._profile,
                project=self._project,
                cold_start=bool(getattr(result, "cold_start", False)),
                used_query=used_query,
                used_flags=used_flags,
                deadline_hit=bool(getattr(result, "deadline_hit", False)),
                warm_ready=bool(getattr(result, "warm_ready", True)),
                build_ms=float(getattr(result, "build_ms", 0.0) or 0.0),
                phase=getattr(result, "phase", None),
                matched_prefix=matched_prefix,
                # contract C3: the branch serving this recall; build_event
                # forces '' for template short-circuit events.
                tokenizer_branch=getattr(self._store, "branch", "") or "",
            )
            row_id = obs.record_recall(event)
            # E4: rare-word sets for the batch come from the cached df table; an
            # empty cache is rebuilt once here (0 rows = one cheap scan), and a
            # still-missing cache simply produces no proxy signal.
            if selected and not self._obs_df:
                # background build only: request path never blocks on df
                self._refresh_obs_df_async(only_if_empty=True)
            if row_id is not None and selected and self._obs_df:
                try:
                    items = {
                        ev.memory_id: _obs_api.rare_terms(
                            ev.content or "", self._obs_df, _obs_api.RARE_TERMS_PER_MEMORY,
                            branch=getattr(self._store, "branch", None),
                        )
                        for ev in selected[:30]
                    }
                    obs.remember_batch(sid, row_id, event.query_hash, items)
                except Exception:
                    pass
        except Exception as exc:  # fail-open, surfaced through memory_stats.obs
            obs.note_suppressed(f"{type(exc).__name__}: {exc}")
            return None
        return row_id

    def _observe_turn(self, sid: str, text: str) -> None:
        """lexical_reuse proxy on sync_turn with a bounded df refresh (E4)."""
        obs = self._obs
        if obs is None or not obs.enabled:
            return
        try:
            obs.on_turn_text(sid, text)
            self._obs_df_sync += 1
            store = self._store
            if store is not None:
                rows = store.count()  # cheap indexed count; never a full scan
                base = max(self._obs_df_rows, 1)
                grew = abs(rows - self._obs_df_rows) > (_obs_api.DF_REFRESH_ROW_DELTA * base)
                due = self._obs_df_sync >= _obs_api.DF_REFRESH_SYNC_TURNS
                if due or grew or (not self._obs_df and rows):
                    if due:
                        self._obs_df_sync = 0
                    self._refresh_obs_df_async()
        except Exception:
            pass

    def _observe_search(self, args: dict[str, Any], out: Any) -> None:
        """searched_again proxy for the memory_search tool (design §3.3)."""
        obs = self._obs
        if obs is None or not obs.enabled or not isinstance(out, dict):
            return
        try:
            ids = [
                str(r.get("memory_id"))
                for r in (out.get("results") or [])
                if isinstance(r, dict) and r.get("memory_id")
            ]
            obs.on_search(self._session_id or "", str(args.get("query") or ""), ids)
        except Exception:
            pass

    def _remember_recall(
        self,
        session_id: str,
        query: str,
        selected: list[Evidence],
        result: TieredResult | None,
        *,
        error: str = "",
    ) -> None:
        with self._lock:
            self._last_recall = {
                "session_id": session_id,
                "query": query,
                "count": len(selected),
                "deadline_hit": bool(getattr(result, "deadline_hit", False)),
                "warm_ready": bool(getattr(result, "warm_ready", True)),
                "injected_ids": [ev.memory_id for ev in selected],
                "items": [
                    {
                        "memory_id": ev.memory_id,
                        "version": ev.version,
                        "tier": ev.tier or "",
                        "score": float(ev.score),
                        "coverage": float(ev.coverage),
                        "missing_terms": list(ev.missing_terms),
                    }
                    for ev in selected
                ],
                "candidates": (
                    sum(int(t.kept) for t in result.tiers) if result is not None else 0
                ),
                "skipped_injected": (
                    (len(result.evidence) - len(selected)) if result is not None else 0
                ),
                "tiers": (
                    [
                        {
                            "tier": t.tier,
                            "budget": t.budget,
                            "effective_budget": t.effective_budget,
                            "searched": t.searched,
                            "candidates": t.candidates,
                            "kept": t.kept,
                            "dropped_duplicate": t.dropped_duplicate,
                            "dropped_low_coverage": t.dropped_low_coverage,
                            "matched_ids": list(t.matched_ids),
                        }
                        for t in result.tiers
                    ]
                    if result is not None
                    else []
                ),
                "error": error,
                "at": _now(),
            }

    def recall_status(self) -> Optional[RecallStatus]:
        with self._lock:
            last = self._last_recall
        if last is None:
            return None
        return RecallStatus(provider_label=PROVIDER_LABEL, count=int(last["count"]))

    def _author_label(self, ev: Evidence, tier: str) -> str:
        """``[作者:x]`` for another profile's rows surfaced at project/global (D7).

        session/profile tiers are one's own scope; a row without a ``profile:``
        tag is not guessed at.
        """
        if tier not in ("project", "global"):
            return ""
        # A row may carry several profile: tags (build_tags adds the writer's own
        # profile, caller-supplied tags add more): any author that is not me counts.
        authors = sorted({
            t.split(":", 1)[1] for t in ev.tags if t.startswith("profile:") and t.split(":", 1)[1]
        })
        others = [a for a in authors if a != self._profile]
        if not others:
            return ""
        return f"[作者:{others[0]}] "

    def _evidence_line(self, ev: Evidence, query: str = "") -> str:
        tier = ev.tier or "global"
        text = hit_window(
            ev.content, query,
            branch=getattr(self._store, "branch", None) if self._store is not None else None,
        )
        # #5: only mirrored agent notes carry the marker; it sits after the
        # author label and before the text. turn/archive/tool rows stay
        # byte-identical to the pre-#5 rendering.
        note = "[agent-note] " if (ev.source or "") == "memory_mirror" else ""
        return f"- [{tier}] ({ev.kind}) {self._author_label(ev, tier)}{note}{text}"

    def _assemble(
        self,
        selected: list[Evidence],
        line_for: dict[str, str],
        result: TieredResult | None,
        session_id: str,
        ref: str = "",
    ) -> str:
        if not selected:
            return ""
        header = f"## ledger recall (session={session_id or '-'}, count={len(selected)}"
        header += f", ref={ref})" if ref else ")"
        lines = [
            header,
            "Recalled memory — use only if relevant to the current turn.",
        ]
        for ev in selected:
            lines.append(line_for.get(ev.memory_id) or self._evidence_line(ev))
        # D9: only terms with df == 0 in the WHOLE store are "corpus missing";
        # per-hit missing_terms stay diagnostics in last_recall.items.
        corpus_missing = tuple(getattr(result, "corpus_missing", ()) or ()) if result is not None else ()
        if corpus_missing:
            lines.append("corpus missing terms: " + ", ".join(corpus_missing[:MAX_MISSING_TERMS]))
        return "\n".join(lines)

    def _format(
        self, selected: list[Evidence], result: TieredResult, session_id: str, ref: str = "",
        query: str = "",
    ) -> str:
        return self._assemble(
            selected,
            {ev.memory_id: self._evidence_line(ev, query) for ev in selected},
            result,
            session_id,
            ref,
        )

    # -- capture -------------------------------------------------------------

    def _anchor_from_messages(self, session_id: str, messages: Any) -> int:
        """Bind pending recall batches to the host message rows that carry them.

        The host composes ``api_content`` = user text + injected recall and stamps
        ``_row_id`` on the live message dict. Each injected batch has its own
        one-shot ``ref=<token>`` in the recall header, so a batch is matched by that
        token — never by the header text (two batches in one session share the same
        header otherwise, and an old transcript message would swallow the new
        batch's anchor). One message carries at most one batch.

        No row id -> nothing is written and the batch stays pending: an unanchored
        row is safe (``on_pre_compress`` leaves it alone), a wrong one would claim
        the text is visible when it is not.
        """
        if not session_id:
            return 0
        with self._lock:
            queue = list(self._pending_anchor.get(session_id) or [])
        if not queue:
            return 0
        store = self._store
        if store is None:
            return 0
        msgs = [m for m in (messages or []) if isinstance(m, dict)]
        used: set[int] = set()
        remaining: list[dict[str, Any]] = []
        bound = 0
        for entry in queue:
            token = f"ref={entry['ref']}"
            done = False
            for idx, msg in enumerate(msgs):
                if idx in used or token not in message_text(msg):
                    continue
                row_id = message_row_id(msg)
                if row_id is None:
                    continue  # ref seen but the row is not stamped yet: keep waiting
                try:
                    n = store.record_injections(
                        session_id,
                        [(mid, int(ver), row_id) for mid, ver in entry["ids"]],
                    )
                except Exception:
                    continue
                # C3 deliver segment: the host has stamped the carrier row, so
                # this recall event's delivery fact can be stamped once (no-op
                # if the obs row was trimmed by retention).
                ev_id = entry.get("event_id")
                obs = self._obs
                if ev_id is not None and obs is not None:
                    try:
                        obs.record_delivery(
                            int(ev_id),
                            injected_ids=[str(mid) for mid, _ver in entry["ids"]],
                        )
                    except Exception:
                        pass
                used.add(idx)
                bound += n
                with self._lock:
                    self._anchor_stats["anchored_batches"] += 1
                    self._anchor_stats["anchored_rows"] += n
                done = True
                break
            if not done:
                remaining.append(entry)
        with self._lock:
            current = self._pending_anchor.get(session_id) or []
            # keep any batch appended while we were scanning
            added = [e for e in current if all(e is not old for old in queue)]
            merged = remaining + added
            if merged:
                self._pending_anchor[session_id] = merged[-MAX_PENDING_BATCHES:]
            else:
                self._pending_anchor.pop(session_id, None)
        return bound

    def _anchor_snapshot(self) -> dict[str, int]:
        """Read-only anchor diagnostics (not a gate): batches/rows bound vs pending."""
        with self._lock:
            snap = dict(self._anchor_stats)
            current = self._pending_anchor.get(self._session_id) or []
            snap["pending_batches"] = len(current)
            snap["pending_rows"] = sum(len(e["ids"]) for e in current)
            snap["all_pending_batches"] = sum(len(v) for v in self._pending_anchor.values())
        return snap

    def _should_dedupe(self, session_id: str, text: str) -> bool:
        """Resumed-replay dedupe, bounded to the replayed prefix (architecture §5)."""
        key = (session_id, content_hash(text))
        if not self._resumed:
            return False
        store = self._store
        already = key in self._seen or (
            store is not None and store.has_session_content(session_id, text)
        )
        if self._message_count is None:
            # Legacy gateway: no count, fall back to whole-session dedupe.
            return already
        # D11 / P0-1: message_count may include the in-flight prompt (odd 2N+1),
        # so the replayed prefix is floor(count / 2) turns — ceil() swallowed the
        # first new turn after a restart when it repeated the last prefix turn.
        window = self._message_count // 2
        return self._sync_calls <= window and already

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: Optional[list[dict[str, Any]]] = None,
        turn_author: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._lock:
            self._sync_calls += 1
            if self._agent_context != "primary":
                return
            store = self._store
            if store is None:
                return
            sid = session_id or self._session_id
            warn_notes: list[str] = []
            if messages:
                messages, msgs_trunc = _trim_messages(messages)
                if msgs_trunc:
                    warn_notes.append(
                        f"sync_turn messages truncated (last {MAX_SYNC_MESSAGES} / <={MAX_SYNC_MESSAGES_CHARS} chars)"
                    )
                self._anchor_from_messages(sid, messages)
                # C2: reconcile only when the transcript carries a compression
                # summary (the gate itself checks that and is a no-op otherwise).
                self._reconcile_after_compression(sid, messages)
            user_text, user_tr = _truncate_chars(user_content, MAX_SYNC_USER_CHARS)
            asst_text, asst_tr = _truncate_chars(assistant_content, MAX_SYNC_ASSISTANT_CHARS)
            if user_tr or asst_tr:
                warn_notes.append("sync_turn content truncated to per-field cap")
            text = _turn_text(user_text, asst_text)
            text, text_tr = _truncate_chars(text, MAX_CONTENT_CHARS)
            if text_tr:
                warn_notes.append(f"sync_turn turn text truncated to {MAX_CONTENT_CHARS} chars")
            if warn_notes:
                self._warn_memory_write("; ".join(warn_notes))
            if not text.strip():
                return
            if self._should_dedupe(sid, text):
                return
            tags = build_tags(
                project=self._project,
                profile=self._profile,
                session=sid or None,
                topics=heuristic_topics(user_text),
            )
            raw_body = text
            if len(raw_body) > RAW_TURN_MAX_CHARS:
                # P0 raw_turn cap (designer): head 4000 + newline + tail 3999 = 8000.
                raw_body = raw_body[:4000] + chr(10) + raw_body[-3999:]
                self._warn_memory_write(
                    f"raw_turn truncated {len(text)} -> {RAW_TURN_MAX_CHARS} chars"
                )
            try:
                store.add(
                    kind="raw_turn",
                    tags=tags,
                    text=raw_body,
                    project=self._project,
                    profile=self._profile,
                    session_id=sid or None,
                    source="turn",
                )
            except Exception as exc:  # never break the turn, but don't hide it either
                self._warn_memory_write(f"sync_turn write failed: {type(exc).__name__}: {exc}")
                return
            self._seen.add((sid, content_hash(text)))
            self._observe_turn(sid, text)

    def on_memory_write(
        self, action: str, target: str, content: str, metadata: Optional[dict[str, Any]] = None
    ) -> None:
        """Mirror built-in memory tool writes into the store (audit bridge)."""
        with self._lock:
            store = self._store
            if store is None or self._agent_context not in ("", "primary"):
                return
            meta = metadata or {}
            content, content_tr = _truncate_chars(content, MAX_ON_MEMORY_WRITE_CHARS)
            if content_tr:
                self._warn_memory_write(
                    f"on_memory_write content truncated to {MAX_ON_MEMORY_WRITE_CHARS} chars"
                )
            action = (action or "").strip().lower()
            kind = "preference" if target == "user" else "fact"
            # Ruling 32: mirror rows carry the same project scope as memory_add
            # (no session tag) so a default project-filtered memory_search finds them.
            tags = build_tags(
                project=self._project,
                profile=self._profile,
                extra=["scope:builtin", f"target:{target or 'memory'}"],
            )
            previous = meta.get("previous_content")
            if isinstance(previous, str) and len(previous) > MAX_ON_MEMORY_WRITE_CHARS:
                previous, _pt = _truncate_chars(previous, MAX_ON_MEMORY_WRITE_CHARS)
            try:
                if action == "add":
                    store.add(kind=kind, tags=tags, text=content, source="memory_mirror",
                              profile=self._profile, project=self._project)
                elif action == "replace":
                    has_prev = isinstance(previous, str) and bool(previous.strip())
                    old = (
                        store.find_live_by_content(previous, profile=self._profile)
                        if has_prev
                        else None
                    )
                    if old is not None and str(old.text).strip() == str(content).strip():
                        pass  # B05: already the desired live row -- no duplicate
                    else:
                        new = store.add(kind=kind, tags=tags, text=content, source="memory_mirror",
                                        profile=self._profile, project=self._project)
                        if old is not None and old.id != new.id:
                            lifecycle.supersede(store, old.id, new.id)
                        elif has_prev and old is None:
                            self._warn_memory_write(
                                f"replace: previous_content not found; added {new.id} without supersede"
                            )
                elif action == "remove":
                    # remove carries the entry in metadata["previous_content"]; its
                    # own `content` may legitimately be empty -- never short-circuit on it.
                    if isinstance(previous, str) and previous.strip():
                        old = store.find_live_by_content(previous, profile=self._profile)
                        if old is not None:
                            lifecycle.delete(store, old.id, reason="memory_tool_remove")
                        else:
                            self._warn_memory_write("remove: previous_content not found; nothing deleted")
            except Exception as exc:
                self._warn_memory_write(f"memory_write mirror failed: {type(exc).__name__}: {exc}")
                return

    def _warn_memory_write(self, message: str) -> None:
        """Degrade, don't drop: log + surface the last mirror warning in stats (P0-2)."""
        self._memory_write_warning = message
        logging.getLogger("ledger.provider").warning("memory_write mirror: %s", message)

    # -- compression ---------------------------------------------------------

    def anchor_carrier(self, memory_ids: list[str], carrier_message_id: str) -> int:
        """Re-anchor ledger rows to the message row that carries the injection text."""
        store = self._store
        if store is None or not self._session_id:
            return 0
        ids = [
            str(mid) for mid in list(memory_ids or [])[:MAX_ANCHOR_IDS]
            if isinstance(mid, str) and 0 < len(mid) <= MAX_ID_CHARS
        ]
        carrier = _truncate_chars(carrier_message_id or "", MAX_ANCHOR_CARRIER_CHARS)[0]
        versions = store.ledger_versions(self._session_id)
        items = [
            (mid, versions[mid], carrier)
            for mid in ids
            if mid in versions
        ]
        if not items:
            return 0
        return store.record_injections(self._session_id, items)

    def _tier_label(self, mem: Any) -> str:
        """Best tier label for a row rendered outside tiered_search (restored lines)."""
        tags = set(getattr(mem, "tags", ()) or ())
        if self._session_id and normalize_tag(f"session:{self._session_id}") in tags:
            return "session"
        if self._project and normalize_tag(f"project:{self._project}") in tags:
            return "project"
        if self._profile and normalize_tag(f"profile:{self._profile}") in tags:
            return "profile"
        return "global"

    def on_pre_compress(self, messages: list[dict[str, Any]]) -> str:
        """Produce the carry text for a compaction (C2): carry-only, no re-injection.

        Runs ``_anchor_from_messages`` first (it writes carrier ids and the C3
        ``delivered_at`` stamp -- that is its own job). Then every *active* ledger
        row of this session that has a carrier, is not a still-pending anchor
        batch, and carries a ``carrier_line`` becomes one line:
        ``{carrier_line} (ledger:{memory_id} v{version})``. Ordering: newest
        ``CARRY_MAX_LINES`` by ``seq`` descending (``injected_at`` is second
        precision), printed in ascending ``seq``. Never claims, never releases,
        never injects -- release and re-injection eligibility are settled by
        ``_reconcile_after_compression`` on the next ``sync_turn(messages=...)``.
        """
        store = self._store
        if store is None or not self._session_id:
            return ""
        self._anchor_from_messages(self._session_id, messages)
        try:
            rows = store.ledger_rows(self._session_id)
        except Exception:
            return ""
        # Anchored rows only (carrier set): an unbound row has no proof it ever
        # reached the transcript, so it is not advertised in the carry text.
        carry = [
            r
            for r in rows
            if r.get("carrier_message_id") is not None and r.get("carrier_line")
        ]
        if not carry:
            return ""
        carry = carry[-CARRY_MAX_LINES:]
        lines = ["## ledger carry (pre-compression)"]
        for r in carry:
            lines.append(
                f"{r['carrier_line']} (ledger:{r['memory_id']} v{int(r['content_version'])})"
            )
        return "\n".join(lines)

    def _reconcile_after_compression(self, sid: str, messages: Any) -> None:
        """Settle ledger states against a post-compaction transcript (C2).

        Gate: only runs when ``messages`` carries at least one ``_compressed_summary``
        row (no folding evidence -> no ledger change). Release-only: the one write
        besides ``release_injection`` is the unbound branch re-binding a carrier
        when its ``carrier_line`` is literally found in a surviving non-summary
        message. Idempotent: released rows are filtered out by ``ledger_rows()``,
        alive rows are not counted, counters move only on a successful CAS release.
        Never raises into ``sync_turn``.
        """
        if not sid or not messages:
            return
        store = self._store
        if store is None:
            return
        try:
            msgs = [m for m in messages if isinstance(m, dict)]
            if not any(m.get("_compressed_summary") for m in msgs):
                return
            summary_text = "\n".join(
                message_text(m) for m in msgs if m.get("_compressed_summary")
            )
            alive_ids: set[str] = set()
            live_texts: list[tuple[str | None, str]] = []
            for m in msgs:
                if m.get("_compressed_summary"):
                    continue
                rid = message_row_id(m)
                if rid is not None:
                    alive_ids.add(str(rid))
                txt = message_text(m)
                if txt:
                    live_texts.append((rid, txt))
            pending_ids: set[str] = set()
            with self._lock:
                for entry in self._pending_anchor.get(sid) or []:
                    pending_ids.update(str(mid) for mid, _ver in entry.get("ids") or [])
            stats = self._reconcile_stats
            for row in store.ledger_rows(sid):
                mid = str(row.get("memory_id") or "")
                if not mid:
                    continue
                carrier = row.get("carrier_message_id")
                carrier_s = str(carrier) if carrier is not None else None
                cline = str(row.get("carrier_line") or "")
                if carrier_s is not None:
                    if carrier_s in alive_ids:
                        stats["alive_n"] += 1
                        continue
                    if cline and cline in summary_text:
                        if store.release_injection(sid, mid, carrier_s):
                            stats["carried_n"] += 1
                            stats["released_n"] += 1
                        continue
                    if not cline:
                        stats["carried_unknown_n"] += 1
                    if store.release_injection(sid, mid, carrier_s):
                        stats["gone_n"] += 1
                        stats["released_n"] += 1
                    continue
                # unbound: claimed but never anchored; a still-pending batch is
                # waiting for its turn and must not be released.
                if mid in pending_ids:
                    continue
                hit_rid: str | None = None
                if cline:
                    for rid, txt in live_texts:
                        if rid is not None and cline in txt:
                            hit_rid = rid  # later message = newer row id
                if hit_rid is not None:
                    # re-bind only; event_id is unknown here (the batch may be
                    # gone) so no delivered_at is fabricated.
                    store.record_injections(
                        sid, [(mid, int(row.get("content_version") or 0), hit_rid)]
                    )
                    continue
                if store.release_injection(sid, mid, None):
                    stats["unbound_n"] += 1
                    stats["released_n"] += 1
        except Exception:
            pass

    # -- tools ---------------------------------------------------------------

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "memory_search",
                "description": "Search the ledger memory store (scope-filtered BM25; no embeddings).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "What to look for. Queries over 2000 characters are head/tail truncated.",
                        },
                        "project": {"type": "string", "description": "Project scope; '*' searches every project."},
                        "tags": {"type": "array", "items": {"type": "string"}, "description": "Extra tag filter (OR)."},
                        "kind": {"type": ["string", "array"], "description": "Restrict to one or more kinds."},
                        "include_superseded": {"type": "boolean", "default": False},
                        "tiers": {"type": "boolean", "default": False, "description": "Use the four-tier search."},
                        "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "memory_add",
                "description": "Store one memory. kind and tags are required and have no defaults.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["decision", "fact", "preference", "procedure", "entity", "raw_turn"],
                        },
                        "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                        "text": {"type": "string"},
                        "project": {"type": "string"},
                    },
                    "required": ["kind", "tags", "text"],
                },
            },
            {
                "name": "memory_supersede",
                "description": "Redirect an outdated memory to its replacement (keeps the old row indexed).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "old_id": {"type": "string"},
                        "new_id": {"type": "string"},
                    },
                    "required": ["old_id", "new_id"],
                },
            },
            {
                "name": "memory_delete",
                "description": "Archive a memory to the graveyard (restorable).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "string"},
                        "reason": {"type": "string", "default": "manual"},
                    },
                    "required": ["memory_id"],
                },
            },
            {
                "name": "memory_restore",
                "description": "Restore one memory from the graveyard (by id, or newest of a session).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "string"},
                        "session_id": {"type": "string"},
                    },
                },
            },
            {
                "name": "memory_duplicates",
                "description": "Report exact-duplicate groups (never merges).",
                "parameters": {
                    "type": "object",
                    "properties": {"min_size": {"type": "integer", "default": 2, "minimum": 2}},
                },
            },
            {
                "name": "memory_decay",
                "description": "Decay weights and prune under-weighted rows (guarded; dry_run defaults to true).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "dry_run": {"type": "boolean", "default": True},
                        "factor": {"type": "number", "default": 0.95},
                        "floor": {"type": "number", "default": 0.2},
                        "max_fraction": {"type": "number", "default": 0.5},
                    },
                },
            },
            {
                "name": "memory_stats",
                "description": "Store counts, ledger size, disk bytes, tokenizer branch and last recall details.",
                "parameters": {"type": "object", "properties": {}},
            },
        ]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        args = args if isinstance(args, dict) else {}
        try:
            if len(_dumps(args)) > MAX_TOOL_ARGS_CHARS:
                return _dumps({
                    "error": f"ValueError: tool args JSON over {MAX_TOOL_ARGS_CHARS} chars"
                })
        except Exception:
            return _dumps({"error": "ValueError: tool args not serialisable"})
        try:
            result = self._handle_tool(tool_name, args)
        except TaxonomyError as exc:
            return _dumps({"error": str(exc)})
        except Exception as exc:  # tool calls answer with an error object, never raise
            return _dumps({"error": f"{type(exc).__name__}: {exc}"})
        return _dumps(result)

    def _handle_tool(self, tool_name: str, args: dict[str, Any]) -> Any:
        store = self._store
        if store is None:
            raise RuntimeError("ledger store is not initialized")
        if tool_name == "memory_search":
            out = self._tool_search(store, args)
            self._observe_search(args, out)
            return out
        if tool_name == "memory_add":
            return self._tool_add(store, args)
        if tool_name == "memory_supersede":
            old_id = _require_id(args, "old_id")
            new_id = _require_id(args, "new_id")
            changed = lifecycle.supersede(store, old_id, new_id)
            return {"ok": True, "changed": changed}
        if tool_name == "memory_delete":
            memory_id = _require_id(args, "memory_id")
            ok = lifecycle.delete(store, memory_id, reason=str(args.get("reason") or "manual"))
            return {"ok": ok}
        if tool_name == "memory_restore":
            memory_id = _require_id(args, "memory_id")
            restored = lifecycle.restore(
                store,
                memory_id=memory_id,
                session_id=args.get("session_id"),
            )
            return {"ok": restored > 0, "restored": restored}
        if tool_name == "memory_duplicates":
            min_size = int(args.get("min_size") or 2)
            if min_size < 2:
                raise ValueError(f"min_size must be >= 2, got {min_size}")
            groups = lifecycle.duplicates(store, min_size=min_size)
            total = len(groups)
            capped = groups[:MAX_DUPLICATE_GROUPS]
            out = {"groups": capped, "count": total, "returned": len(capped),
                   "truncated": total > len(capped)}
            return out
        if tool_name == "memory_decay":
            dry_run = bool(args.get("dry_run", True))
            warnings: list[str] = []
            factor = _clamp_float(
                args.get("factor", 0.95), 0.95, 0.0, 1.0, name="factor",
                lo_open=True, warnings=warnings,
            )
            floor = _clamp_float(
                args.get("floor", 0.2), 0.2, 0.0, 1.0, name="floor", warnings=warnings,
            )
            if floor >= 1.0:
                warnings.append("floor=1.0 clamped to default")
                floor = 0.2
            max_fraction = _clamp_float(
                args.get("max_fraction", 0.5), 0.5, 0.0, 1.0, name="max_fraction",
                lo_open=True, warnings=warnings,
            )
            decay_out = lifecycle.decay(store, factor=factor, dry_run=dry_run)
            prune_out = lifecycle.prune(
                store, floor=floor, dry_run=dry_run, max_fraction=max_fraction
            )
            return {
                "decay": decay_out,
                "prune": prune_out,
                "config_warning": "; ".join(warnings) if warnings else None,
            }
        if tool_name == "memory_stats":
            stats = store.stats()
            stats["anchor"] = self._anchor_snapshot()
            with self._lock:
                carrier = dict(self._reconcile_stats)
            try:
                carrier.update(store.carrier_stats(self._session_id or None))
            except Exception:
                pass
            stats["carrier"] = carrier
            with self._lock:
                stats["min_coverage"] = self._min_coverage
                stats["config_warning"] = self._config_warning
                stats["ledger_migrated"] = self._ledger_migrated
                stats["last_memory_write_warning"] = self._memory_write_warning
            with self._lock:
                stats["last_recall"] = dict(self._last_recall) if self._last_recall else None
                stats["session_id"] = self._session_id
                stats["project"] = self._project
                stats["profile"] = self._profile
                stats["agent_context"] = self._agent_context
                # contract C2: branch-switch job visibility -> stats()["retokenize"]
                try:
                    stats["retokenize"] = store.retokenize_status()
                except Exception:  # noqa: BLE001 - stats must never raise
                    stats["retokenize"] = None
            obs = self._obs or ObsRecorder(enabled=False)
            try:
                stats["obs"] = obs.stats_block(stats.get("anchor"))
            except Exception:  # obs must never break memory_stats
                stats["obs"] = {
                    "window": "24h", "enabled": False, "degraded": True,
                    "suppressed_writes": 0, "size_bytes": 0, "last_rollup_day": "",
                    "last_write_ms": 0.0,
                }
            return stats
        raise ValueError(f"unknown tool {tool_name!r}")

    def _tool_search(self, store: LedgerStore, args: dict[str, Any]) -> dict[str, Any]:
        raw_query = str(args.get("query") or "").strip()
        if not raw_query:
            raise ValueError("query is required")
        # P1-1: the tool query is explicit agent input: deterministic head/tail
        # truncation only (never the prefetch cleaner's role/code-block rules).
        query, query_truncated = truncate_text(raw_query, MAX_TOOL_QUERY_CHARS)
        limit = max(1, min(int(args.get("limit") or 10), 50))
        kinds = _as_kind_list(args.get("kind"))
        if kinds is not None and len(kinds) > MAX_TOOL_KINDS:
            raise ValueError(f"kind has {len(kinds)} entries, over {MAX_TOOL_KINDS}")
        raw_tags = _validate_tags_arg(args.get("tags") or [])
        user_tags = [normalize_tag(t) for t in raw_tags]
        project = args.get("project", self._project)
        if project is None or str(project).strip() == "":
            project = self._project  # an omitted/empty project means this session's project
        include_superseded = bool(args.get("include_superseded", False))
        if bool(args.get("tiers")):
            tier_project = None if project == "*" else str(project)
            result = store.tiered_search(
                query,
                session_id=self._session_id or None,
                project=tier_project,
                profile=self._profile,
                budgets=self._budgets,
                kind=kinds,
                per_tier_limit=self._per_tier_limit,
                final_limit=limit,
                min_coverage=self._min_coverage,
                deadline_ms=self._tool_deadline_ms,
                warm_wait_ms=self._tool_deadline_ms,
            )
            evidence = list(result.evidence)
            # B01: user tags are an ADDITIONAL (OR-among-themselves) filter on top
            # of the hard scope, never a replacement for it.
            if user_tags:
                evidence = [ev for ev in evidence if set(user_tags) & set(ev.tags)]
            return {
                "query": query,
                "count": len(evidence),
                "results": [_evidence_json(ev) for ev in evidence],
                "query_used_len": len(query),
                "query_truncated": query_truncated,
                "deadline_hit": bool(result.deadline_hit),
                "build_ms": round(float(getattr(result, "build_ms", 0.0) or 0.0), 3),
                "tiers": [
                    {
                        "tier": t.tier,
                        "budget": t.budget,
                        "effective_budget": t.effective_budget,
                        "searched": t.searched,
                        "candidates": t.candidates,
                        "kept": t.kept,
                        "dropped_duplicate": t.dropped_duplicate,
                        "dropped_low_coverage": t.dropped_low_coverage,
                        "matched_ids": list(t.matched_ids),
                    }
                    for t in result.tiers
                ],
            }
        project_tag = None
        if project != "*":
            project_tag = f"project:{normalize_tag(str(project))}"
        scope_tags = [project_tag] if project_tag else None
        fetch = limit if not user_tags else max(limit * 5, 50)
        res = store.search(
            query,
            tags=scope_tags,
            kinds=kinds,
            limit=fetch,
            include_superseded=include_superseded,
            deadline_ms=self._tool_deadline_ms,
            warm_wait_ms=self._tool_deadline_ms,
        )
        evidence = list(res.evidence)
        if user_tags:
            evidence = [ev for ev in evidence if set(user_tags) & set(ev.tags)][:limit]
        else:
            evidence = evidence[:limit]
        return {
            "query": query,
            "count": len(evidence),
            "results": [_evidence_json(ev) for ev in evidence],
            "query_used_len": len(query),
            "query_truncated": query_truncated,
            "deadline_hit": bool(getattr(res, "deadline_hit", False)),
            "build_ms": round(float(getattr(res, "build_ms", 0.0) or 0.0), 3),
        }

    def _tool_add(self, store: LedgerStore, args: dict[str, Any]) -> dict[str, Any]:
        if "kind" not in args or "tags" not in args:
            raise TaxonomyError("memory_add requires both kind and tags (no defaults)")
        text = args.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("memory_add requires a non-empty string 'text' (B07)")
        extra = args["tags"]
        if isinstance(extra, str):
            extra = [t for t in extra.replace(",", " ").split() if t]
        if not isinstance(extra, (list, tuple)):
            raise TaxonomyError("tags must be a list of strings")
        extra = _validate_tags_arg(list(extra))
        project = args.get("project", self._project)
        project_slug_arg = None if project in (None, "", "*") else str(project)
        # B02: tool-written rows carry the same scope tags as every other write
        # (project/profile/session), otherwise the default project-scoped search
        # and the project tier can never see them.
        # Scope tags: project + profile (a memory_add row is a durable memory, not a
        # session turn; the session tier is for sync_turn rows). No session tag here:
        # D7 reserves it for the session's own turn scope and G15 expects tool-added
        # facts to surface at the project tier with [作者:x] attribution.
        tags = build_tags(
            project=project_slug_arg,
            profile=self._profile,
            extra=[str(t) for t in extra],
        )
        mem = store.add(
            kind=args["kind"],
            tags=tags,
            text=text,
            source="tool",
            project=project_slug_arg,
            profile=self._profile,
            session_id=self._session_id or None,
        )
        return {
            "ok": True,
            "memory_id": mem.id,
            "kind": mem.kind,
            "tags": list(mem.tags),
            "version": mem.version,
        }


def _evidence_json(ev: Evidence) -> dict[str, Any]:
    return {
        "memory_id": ev.memory_id,
        "matched_memory_id": ev.matched_memory_id,
        "score": ev.score,
        "kind": ev.kind,
        "tags": list(ev.tags),
        "version": ev.version,
        "text": ev.content,
        "coverage": ev.coverage,
        "missing_terms": list(ev.missing_terms),
        # #5: appended at the end so existing key order stays stable; same
        # whitelist as memories.source (inproc + service tool.call share this).
        "source": ev.source or "",
    }


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
