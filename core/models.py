"""Row and result types shared by core modules (no Hermes imports)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Memory:
    id: str
    kind: str
    text: str
    tags: tuple[str, ...]
    source: str
    known_from: str
    content_hash: str
    version: int = 1
    index_text: str | None = None
    project: str | None = None
    cwd: str | None = None
    profile: str | None = None
    session_id: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None
    known_to: str | None = None
    superseded_by: str | None = None
    weight: float = 0.5
    access_count: int = 0

    @property
    def tag_string(self) -> str:
        return " ".join(self.tags)


@dataclass(frozen=True, slots=True)
class Evidence:
    """One retrieval hit.

    Contract: ``memory_id`` is the *current* row after following the supersede
    chain; ``matched_memory_id`` is the row whose terms actually scored. Readers
    must use ``memory_id`` and never assume ``matched_memory_id == memory_id``.
    """

    memory_id: str
    matched_memory_id: str
    score: float
    content: str
    kind: str
    tags: tuple[str, ...]
    version: int
    coverage: float = 0.0
    missing_terms: tuple[str, ...] = ()
    # Set only by tiered_search (session/project/profile/global); single-scope
    # search() leaves it "". The tier fact belongs to the merge layer in core,
    # adapters must not recompute it (D7).
    tier: str = ""
    # Provenance of the row, copied from ``memories.source``: one of
    # "turn" / "archive" / "tool" / "memory_mirror" (same whitelist as the
    # CHECK constraint); "" for Evidence literals constructed without a row.
    source: str = ""


@dataclass(slots=True)
class SearchResult:
    query: str
    evidence: list[Evidence] = field(default_factory=list)
    searched: int = 0
    redirected: int = 0
    # P1-1: True when the single-scope deadline (or the entry wall-clock
    # budget, ENTRY_BUDGET_MS) cut the candidate loop short; partial results
    # are returned. ``deadline_ms <= 0`` disables only the search deadline.
    deadline_hit: bool = False
    # Additive (designer 2026-12-27): synchronous index build ms in this call
    # (same meaning as TieredResult.build_ms; 0.0 when the index was ready).
    build_ms: float = 0.0
    # Diagnostic (in-memory only, NOT recall_event/tiers_json DDL):
    # candidate_cap > 0 = degraded exit scored only top_k=candidate_cap
    # candidates (0 = untruncated); deadline_cut = candidates left unscored
    # because the deadline tripped.
    candidate_cap: int = 0
    deadline_cut: int = 0
    # Additive (issue #3): scoring implementation that produced these scores
    # (frozen IMPLS value: ''|python|rust|fallback-import|fallback-abi|
    # fallback-error). '' when no scoring ran (deadline exit before score).
    impl: str = ""


@dataclass(slots=True)
class TierTrace:
    tier: str
    budget: int
    effective_budget: int
    # Candidates actually scored (batch2c; was len(index) before): deadline
    # truncated candidates are counted in ``deadline_cut``, not here.
    searched: int
    candidates: int
    kept: int
    dropped_duplicate: int
    dropped_low_coverage: int = 0
    matched_ids: list[str] = field(default_factory=list)
    # Pure diagnostic (obs): wall time spent in this tier. Never scored, never
    # compared in golden fixtures (they exclude this field; see obs design §5.3).
    duration_ms: float = 0.0
    # Candidates dropped because this tier's effective budget was already full
    # (counted in the admit loop, never derived from the other counters).
    budget_cut: int = 0
    # Diagnostic (in-memory only, NOT recall_event DDL / ADDITIVE_COLUMNS):
    # candidate_cap > 0 means the degraded exit scored only top_k=candidate_cap
    # candidates (0 = untruncated); deadline_cut = candidates left unscored by
    # the deadline. ``searched`` is the number of candidates actually scored.
    candidate_cap: int = 0
    deadline_cut: int = 0


@dataclass(slots=True)
class TieredResult:
    query: str
    evidence: list[Evidence] = field(default_factory=list)
    tiers: list[TierTrace] = field(default_factory=list)
    corpus_missing: tuple[str, ...] = ()
    # Pure diagnostic (obs): wall time of the whole tiered_search call, so a
    # cached result carries the real search cost instead of a warm-path 0 ms.
    duration_ms: float = 0.0
    # Pure diagnostic (obs, E30-2): True when this search was the first one in
    # the process for this store (index build / cold start).
    cold_start: bool = False
    # Pure diagnostic (obs): True when the internal deadline cut this tiered
    # search short (remaining tiers returned partial/empty results).
    deadline_hit: bool = False
    # Additive (designer 2026-12-27): True when every index needed for this
    # search was ready before scoring started; False on degraded returns.
    # Invariant: deadline_hit == False implies warm_ready == True.
    # ``warm_ready=1 with deadline_hit=1`` is a LEGAL combination (all indexes
    # ready, only the entry wall-clock budget tripped; global-only fallback);
    # the reverse does not hold (do not assume deadline_hit=1 => warm_ready=0).
    # Zero evidence is returned ONLY when the global index itself is not
    # installed (global_ready=False); otherwise global evidence is returned.
    warm_ready: bool = True
    # Pure diagnostic (obs, P0-1): synchronous index build/rebuild time inside
    # this call (incremental maintenance included; prewarm time excluded).
    build_ms: float = 0.0
    # Phase attribution (obs phase_json, frozen keys): prepare_ms / lock_wait_ms
    # / tiers_ms / other_ms / sync (clean|incremental|full) / dirty
    # (none|local|external|both).
    phase: dict = field(default_factory=dict)
    # Additive (issue #3): scoring implementation for this tiered search —
    # one frozen IMPLS value, never 'rust' unless every scored tier used it.
    # '' when nothing was scored (degraded/deadline exit without scoring).
    impl: str = ""
