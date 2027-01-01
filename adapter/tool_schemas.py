"""Single static source of the ledger memory tool schemas (issue #6).

Both adapters read this module:
  * ``adapter/provider.py`` (in-proc): ``get_tool_schemas()`` returns a
    fresh copy;
  * ``adapter/service_provider.py``: must return this NON-EMPTY static list
    BEFORE ``initialize()`` because the host snapshots ``get_tool_schemas()``
    when it registers the provider (``add_provider``) and only then builds
    the tool routing table; ``initialize()`` later merges the service's own
    ``tool_schemas`` on top.

No core/vendor/agent imports here: the service adapter stays thin.
"""
from __future__ import annotations

import copy
from typing import Any

TOOL_SCHEMAS: list[dict[str, Any]] = [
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


def tool_schemas() -> list[dict[str, Any]]:
    """Fresh deep copy of the static ledger tool schemas (callers may mutate)."""
    return copy.deepcopy(TOOL_SCHEMAS)
