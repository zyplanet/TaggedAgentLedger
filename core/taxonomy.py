"""Taxonomy: the write-time gate on ``kind`` and ``tags``.

Both are mandatory with **no default**. A row with no tag is visible to every
scope query and would eat the whole scope-tier benefit; a row with a free-form
kind cannot be filtered on. So the gate lives at the store's write path, not in
a caller convention.

Tags are stored space-separated (one TEXT column) — the B4A convention the
retrieval side filters on. Anything that matches a tag in SQL therefore has to
use the 4-way boundary form in ``tag_clause``/``tag_clause_params``; a bare
``LIKE '%session:x%'`` mis-matches prefix-related ids (``sess-short`` inside
``sess-short-extension``).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Sequence

KINDS: tuple[str, ...] = (
    "decision",
    "fact",
    "preference",
    "procedure",
    "entity",
    "raw_turn",
)

SOURCES: tuple[str, ...] = ("turn", "archive", "tool", "memory_mirror")

_WS = re.compile(r"\s+")


class TaxonomyError(ValueError):
    """Raised when a write violates the kind/tag contract."""


def normalize_kind(kind: str | None) -> str:
    if not isinstance(kind, str) or not kind.strip():
        raise TaxonomyError(
            "kind is required and has no default; expected one of " + ", ".join(KINDS)
        )
    norm = kind.strip().lower()
    if norm not in KINDS:
        raise TaxonomyError(
            f"unknown kind {kind!r}; expected one of " + ", ".join(KINDS)
        )
    return norm


def normalize_tag(tag: str) -> str:
    """Lowercase, trim, whitespace runs become ``-``. Rejects empty tags."""
    if not isinstance(tag, str):
        raise TaxonomyError(f"tag must be a string, got {type(tag).__name__}")
    norm = _WS.sub("-", unicodedata.normalize("NFKC", tag).strip().lower())
    if not norm:
        raise TaxonomyError("tag must not be empty")
    return norm


def normalize_tags(tags: Iterable[str] | str | None) -> tuple[str, ...]:
    """Validate + normalize a tag collection. One tag. No defaults, no empty list."""
    if tags is None:
        raise TaxonomyError(
            "tags is required (>= 1 scope tag) and has no default"
        )
    if isinstance(tags, str):
        tags = tags.replace(",", " ").split()
    out: list[str] = []
    for tag in tags:
        norm = normalize_tag(tag)
        if norm not in out:
            out.append(norm)
    if not out:
        raise TaxonomyError(
            "tags is required (>= 1 scope tag) and has no default"
        )
    return tuple(out)


def build_tags(
    *,
    project: str | None = None,
    profile: str | None = None,
    session: str | None = None,
    topics: Sequence[str] = (),
    extra: Sequence[str] = (),
) -> tuple[str, ...]:
    """Deterministic tag assembly for writes (no model involved)."""
    raw: list[str] = []
    if project:
        raw.append(f"project:{normalize_tag(project)}")
    if profile:
        raw.append(f"profile:{normalize_tag(profile)}")
    if session:
        raw.append(f"session:{normalize_tag(session)}")
    raw.extend(topics)
    raw.extend(extra)
    return normalize_tags(raw)


def tag_string(tags: Iterable[str]) -> str:
    return " ".join(normalize_tags(tags))


def match_tag(tags: str | Sequence[str], token: str) -> bool:
    """Exact-token membership on a space-separated tag string."""
    if isinstance(tags, str):
        parts = tags.split()
    else:
        parts = list(tags)
    return token in parts


def tag_clause(column: str = "tags") -> str:
    """SQL predicate for 'carries this tag token', 4-way boundary form.

    Caller binds four parameters from ``tag_clause_params``.
    """
    return (
        f"({column} = ? OR {column} LIKE ? ESCAPE '\\' OR "
        f"{column} LIKE ? ESCAPE '\\' OR {column} LIKE ? ESCAPE '\\')"
    )


def _escape_like(token: str) -> str:
    return token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def tag_clause_params(token: str) -> tuple[str, str, str, str]:
    tok = token.strip()
    if not tok or any(ch.isspace() for ch in tok):
        raise TaxonomyError(f"tag token must be one non-empty word, got {token!r}")
    esc = _escape_like(tok)
    return (tok, f"{esc} %", f"% {esc}", f"% {esc} %")


def content_hash(text: str) -> str:
    """Exact-dedup key: NFKC, collapsed whitespace, lowercase, sha256 hex."""
    norm = _WS.sub(" ", unicodedata.normalize("NFKC", text)).strip().lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()
