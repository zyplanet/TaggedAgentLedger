"""Facade-level score hygiene (grepgraph delta 2026-12-18 §2).

Scope of the switch is deliberately narrow: ``LEDGER_HYGIENE`` controls **only**
this facade layer. It does NOT control the tokenizer's query-side filtering
(interrogatives / English stopwords / stemming) or the phrase and proximity
bonuses, which belong to the scoring path itself. A/B measurement must keep that
boundary clear, or it measures the base scorer rather than this layer.

Only one hygiene item survived the grepGraph 2026-12-18 review: coverage boost,
and it ships **off**. When switched on it is the log-damped form grieGraph
itself moved to — ``1 + beta * log1p(coverage)`` — never the old linear ×3.
"""

from __future__ import annotations

import math
import os

COVERAGE_BETA = 0.10
COVERAGE_BOOST_DEFAULT = False


def _read_env() -> bool:
    return os.environ.get("LEDGER_HYGIENE", "1").strip() != "0"


# Read at import time on purpose (design: the switch is a process-level A/B knob).
HYGIENE_ENABLED = _read_env()


def hygiene_enabled() -> bool:
    return HYGIENE_ENABLED


def apply_coverage_boost(
    score: float,
    coverage: float,
    *,
    beta: float = COVERAGE_BETA,
    coverage_boost: bool = COVERAGE_BOOST_DEFAULT,
    enabled: bool | None = None,
) -> float:
    """Multiply ``score`` by ``1 + beta * log1p(coverage)`` when switched on."""
    on = HYGIENE_ENABLED if enabled is None else enabled
    if not on or not coverage_boost or coverage <= 0.0:
        return score
    return score * (1.0 + beta * math.log1p(coverage))
