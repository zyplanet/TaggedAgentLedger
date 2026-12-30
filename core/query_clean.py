"""Deterministic prefetch query cleaning (P0-B).

Pure module: no I/O, no env, no tokenizer, no Hermes imports. Only
``adapter.provider`` calls it (``queue_prefetch`` / ``prefetch`` entries);
``core`` search functions and the ``memory_search`` tool keep the caller's raw
query so the frozen retrieval goldens compare core behaviour bit for bit.

Rules (frozen order): newline normalise -> fenced code block strip -> last-user
block -> whitespace tidy -> truncate to ``MAX_PREFETCH_QUERY_CHARS`` with a
deterministic word-boundary backoff. Flags: ``last_user``, ``code_block``,
``truncated`` (always emitted in that order).

Invariant: ``_last_user_block`` only ever sees fence-free text — code fences are
opaque and a role-looking line inside a fenced block must never count as a role
header.

Fixed point: a single rule pass (C strip fences -> U last-user block -> W
whitespace tidy -> T truncate) is the fixed point for ordinary inputs, but not
for every adversarial one — truncation's head/tail seam inserts ``\n`` and can
push a mid-line ``User:`` / fence marker to a line start, and W's outer strip
can expose a role header that was indented past the ``^\\s{0,3}`` pattern.
``clean_prefetch_query`` therefore runs the pass until the text no longer
changes. Termination is structural, not a magic iteration cap: every rule
either leaves the text untouched or makes it strictly shorter (C drops lines, U
keeps a stripped suffix after a header, W only strips/collapses, T only fires
above the limit and returns <= 800 chars), with newline normalisation the one
length-neutral step that settles after one pass — so ``len(text)`` decreases
monotonically after that and the loop is bounded by the input length. ``flags``
accumulate across passes and describe what happened relative to the raw input;
a second ``clean`` of the result is always a no-op with empty flags.

Short-circuit matching (issue #1 claim 1, frozen): ``match_template_prefix`` is
a byte-exact, index-0 ``str.startswith`` check against the known template /
notification prefix families (plus operator-supplied prefixes from
``LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES``, parsed by
``parse_template_prefixes``). It must run BEFORE ``clean_prefetch_query``:
cleaning rewrites the head (last-user block, whitespace tidy), so a matcher
placed after it would never see the raw prefix. No stripping, no casefolding,
no regex, no generic ``[xxx:`` rule — anything unrecognised keeps searching.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

MAX_PREFETCH_QUERY_CHARS = 800
HEAD_CHARS = 400
TAIL_CHARS = 399
WORD_BACKOFF_CHARS = 40
# memory_search tool query limit (separate from the prefetch constant above;
# the tool only truncates, it never strips role headers or code blocks).
MAX_TOOL_QUERY_CHARS = 2000
# V1 entry guard: the raw prefetch query is capped BEFORE any regex/clean work
# (64KB chars; keep the tail -- the last user turn lives at the end).
MAX_RAW_QUERY_CHARS = 65536

FLAG_LAST_USER = "last_user"
FLAG_CODE_BLOCK = "code_block"
FLAG_TRUNCATED = "truncated"
FLAG_RAW_TRUNCATED = "raw_truncated"
# Frozen order of query_used_flags values (raw_truncated appended last so the
# existing three keep their relative order).
QUERY_USED_FLAG_ORDER = (
    FLAG_LAST_USER, FLAG_CODE_BLOCK, FLAG_TRUNCATED, FLAG_RAW_TRUNCATED,
)

_ROLE_HEADER = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?(?:\[)?"
    r"(user|human|用户|assistant|ai|助手|system|系统|tool|工具)"
    r"(?:\])?\s*[:：]",
    re.IGNORECASE,
)
_USER_ROLES = frozenset({"user", "human", "用户"})
_FENCE_MARKERS = ("```", "~~~")


@dataclass(frozen=True, slots=True)
class CleanedQuery:
    """One cleaned prefetch query plus the flags that explain what changed."""

    text: str
    raw_len: int
    used_len: int
    flags: tuple[str, ...] = ()

    @property
    def flags_csv(self) -> str:
        """Comma-joined flags in frozen order (the ``query_used_flags`` value)."""
        return ",".join(self.flags)


def _role_at(line: str) -> tuple[str, int] | None:
    match = _ROLE_HEADER.match(line)
    return (match.group(1).lower(), match.end()) if match else None


def _last_user_block(text: str, flags: set[str]) -> str:
    """Keep the last user block when the text carries a multi-role transcript.

    Contract: ``text`` is fence-free (``_strip_code_blocks`` runs first), so
    role headers are only recognised outside code fences.

    Applies only when there are >= 2 role-header lines AND at least one of them
    is a user-class role. Takes the block after the LAST user header (the rest
    of that header line plus the following lines) up to the next non-user role
    header (or EOF); an empty block keeps the text as is. A plain message that
    merely starts with ``User:`` (single header) is untouched.
    """
    lines = text.split("\n")
    headers = [(i, role, end) for i, got in ((i, _role_at(ln)) for i, ln in enumerate(lines)) if got
               for role, end in (got,)]
    if len(headers) < 2 or not any(role in _USER_ROLES for _i, role, _end in headers):
        return text
    last_idx, _role, last_end = max(
        (h for h in headers if h[1] in _USER_ROLES), key=lambda h: h[0]
    )
    end = len(lines)
    for i, role, _off in headers:
        if i > last_idx and role not in _USER_ROLES:
            end = i
            break
    tail = [lines[last_idx][last_end:], *lines[last_idx + 1 : end]]
    block = "\n".join(tail).strip()
    if not block:
        return text
    flags.add(FLAG_LAST_USER)
    return block


def _strip_code_blocks(text: str, flags: set[str]) -> str:
    """Drop fenced code blocks (``` / ~~~; unclosed runs to EOF).

    If only code was present the text is kept unchanged (a question that is
    nothing but a code block must not turn into an empty query). Inline
    backticks are untouched.
    """
    lines = text.split("\n")
    kept: list[str] = []
    removed = False
    i = 0
    while i < len(lines):
        stripped = lines[i].lstrip()
        marker = next((m for m in _FENCE_MARKERS if stripped.startswith(m)), None)
        if marker is None:
            kept.append(lines[i])
            i += 1
            continue
        removed = True
        i += 1
        while i < len(lines) and not lines[i].lstrip().startswith(marker):
            i += 1
        if i < len(lines):
            i += 1  # closing fence line is removed too
    if not removed:
        return text
    out = "\n".join(kept)
    if not out.strip():
        return text
    flags.add(FLAG_CODE_BLOCK)
    return out


def _tidy_whitespace(text: str) -> str:
    """Strip outer whitespace and collapse runs of blank lines to one."""
    out: list[str] = []
    blank = False
    for line in text.strip().split("\n"):
        if line.strip() == "":
            if not blank:
                out.append("")
            blank = True
        else:
            out.append(line)
            blank = False
    return "\n".join(out).strip()


def _last_space(text: str, lo: int, hi: int) -> int | None:
    for i in range(hi - 1, lo - 1, -1):
        if text[i].isspace():
            return i
    return None


def _first_space(text: str, lo: int, hi: int) -> int | None:
    for i in range(lo, hi):
        if text[i].isspace():
            return i
    return None


def truncate_text(text: str, limit: int = MAX_PREFETCH_QUERY_CHARS) -> tuple[str, bool]:
    """Deterministic head + tail window with a word-boundary backoff.

    Returns ``(result, truncated)``; ``result`` never exceeds ``limit`` chars
    (``head = limit // 2``, ``tail = limit - head - 1``, joined by ``"\\n"``).
    Shared by the prefetch cleaner (``limit=800``) and the memory_search tool
    (``limit=2000``), so the boundary rule lives in exactly one place.
    """
    if limit < 3:
        raise ValueError(f"limit is too small: {limit}")
    if len(text) <= limit:
        return text, False
    head_chars = limit // 2
    tail_chars = limit - head_chars - 1
    head_end = head_chars
    cut = _last_space(text, max(0, head_end - WORD_BACKOFF_CHARS), head_end)
    if cut is not None:
        head_end = cut
    tail_start = len(text) - tail_chars
    cut_tail = _first_space(text, tail_start, min(len(text), tail_start + WORD_BACKOFF_CHARS))
    if cut_tail is not None:
        tail_start = cut_tail + 1
    return text[:head_end] + "\n" + text[tail_start:], True


def _truncate(text: str, flags: set[str]) -> str:
    """Head + tail window (<= 800 chars) with deterministic word-boundary backoff."""
    out, truncated = truncate_text(text, MAX_PREFETCH_QUERY_CHARS)
    if truncated:
        flags.add(FLAG_TRUNCATED)
    return out


def _clean_once(text: str, flags: set[str]) -> str:
    """One deterministic pass of the frozen rules (order: C -> U -> W -> T)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _strip_code_blocks(text, flags)
    text = _last_user_block(text, flags)
    text = _tidy_whitespace(text)
    text = _truncate(text, flags)
    return text


ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES = "LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES"
# Frozen literal whitelist (order is the match order): (literal, family)
TEMPLATE_PREFIX_FAMILIES = (
    ("[discussion:", "discussion"),
    ("[internal notification", "internal_notification"),
    ("[important:", "important"),
    ("[async delegation batch complete", "async_delegation_batch"),
    ("@url:", "url"),
)
# "[important:" is a compound family: only the machine notification head counts
# (trailing space = word boundary). "[important: 用户正文]" and
# "[member-quoted important: ...]" both keep searching.
IMPORTANT_MACHINE_HEADS = ("background process ",)
MAX_TEMPLATE_PREFIX_ENTRIES = 16
MIN_TEMPLATE_PREFIX_LEN = 4
MAX_TEMPLATE_PREFIX_LEN = 64
_TPL_SPLIT = re.compile(r"[\n;]")


def match_template_prefix(raw: str | None, extra: Sequence[str] = ()) -> str | None:
    """Byte-exact index-0 template/notification prefix match (issue #1).

    ``extra`` entries (operator env prefixes, literal startswith only) are
    tried first in input order, then the built-in families in tuple order.
    Returns the matched literal itself (built-in literal or env entry) or None.
    No strip / casefold / norm / regex; empty or None input -> None.
    """
    if not raw:
        return None
    for entry in extra or ():
        if entry and raw.startswith(entry):
            return entry
    for literal, family in TEMPLATE_PREFIX_FAMILIES:
        if not raw.startswith(literal):
            continue
        if family == "important":
            rest = raw[len(literal):]
            head = rest[1:] if rest.startswith(" ") else rest
            if any(head.startswith(h) for h in IMPORTANT_MACHINE_HEADS):
                return literal
            continue
        return literal
    return None


def parse_template_prefixes(raw: str | None) -> tuple[tuple[str, ...], str | None]:
    """Parse ``LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES`` (pure; no env read).

    Separators: newline or ``;`` (a comma is NOT a separator — entries may
    contain commas). Each entry: 4..64 chars, no control characters, not made
    only of ``[``/whitespace; duplicates keep the first; at most 16 entries
    (extra entries dropped with a warning). Invalid entries are skipped with
    the frozen warning text. Returns ``(entries, first_warning_or_None)``.
    """
    if raw is None or not str(raw).strip():
        return (), None
    entries: list[str] = []
    seen: set[str] = set()
    warning: str | None = None
    for part in _TPL_SPLIT.split(str(raw)):
        entry = part.strip()
        if not entry:
            continue
        bad = (
            len(entry) < MIN_TEMPLATE_PREFIX_LEN
            or len(entry) > MAX_TEMPLATE_PREFIX_LEN
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in entry)
            or all(ch == "[" or ch.isspace() for ch in entry)
        )
        if bad:
            if warning is None:
                warning = (
                    f"invalid {ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES} entry {entry!r}; ignored"
                )
            continue
        if entry in seen:
            continue
        if len(entries) >= MAX_TEMPLATE_PREFIX_ENTRIES:
            if warning is None:
                warning = (
                    f"{ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES} keeps only the first "
                    f"{MAX_TEMPLATE_PREFIX_ENTRIES} entries; extra entries ignored"
                )
            continue
        seen.add(entry)
        entries.append(entry)
    return tuple(entries), warning


def clean_prefetch_query(raw: str | None) -> CleanedQuery:
    """Clean one raw prefetch query (deterministic, idempotent).

    Runs the rule pass until the text is a fixed point. One pass already is a
    fixed point for ordinary inputs; the loop covers adversarial text where
    truncation's seam or outer-whitespace stripping exposes a new line-initial
    role header or fence marker (see module docstring for the termination
    argument and the ``flags`` contract). The loop only exits on
    ``nxt == text``, so the returned text is always its own fixed point.
    """
    raw_text = raw or ""
    raw_len = len(raw_text)
    if not raw_text.strip():
        return CleanedQuery(text="", raw_len=raw_len, used_len=0, flags=())
    flags: set[str] = set()
    if raw_len > MAX_RAW_QUERY_CHARS:
        # V1: bound the raw input before the regex/clean passes; the tail is
        # kept because the last user turn sits at the end of a transcript.
        raw_text = raw_text[-MAX_RAW_QUERY_CHARS:]
        flags.add(FLAG_RAW_TRUNCATED)
    text = raw_text
    while True:
        nxt = _clean_once(text, flags)
        if nxt == text:
            break
        text = nxt
    ordered = tuple(f for f in QUERY_USED_FLAG_ORDER if f in flags)
    return CleanedQuery(text=text, raw_len=raw_len, used_len=len(text), flags=ordered)


__all__ = [
    "CleanedQuery",
    "ENV_TEMPLATE_SHORTCIRCUIT_PREFIXES",
    "FLAG_CODE_BLOCK",
    "FLAG_LAST_USER",
    "FLAG_RAW_TRUNCATED",
    "FLAG_TRUNCATED",
    "HEAD_CHARS",
    "IMPORTANT_MACHINE_HEADS",
    "MAX_PREFETCH_QUERY_CHARS",
    "MAX_RAW_QUERY_CHARS",
    "MAX_TEMPLATE_PREFIX_ENTRIES",
    "MAX_TOOL_QUERY_CHARS",
    "QUERY_USED_FLAG_ORDER",
    "TAIL_CHARS",
    "TEMPLATE_PREFIX_FAMILIES",
    "WORD_BACKOFF_CHARS",
    "clean_prefetch_query",
    "match_template_prefix",
    "parse_template_prefixes",
    "truncate_text",
]
