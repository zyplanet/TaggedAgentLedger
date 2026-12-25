"""Deterministic topic tagging for captured turns and archived messages.

No model, no stopword list: ASCII identifiers in the text (``TPOT``, ``vllm``,
``WAL``) are the cheapest stable signal for "what is this about", and they are
exactly what future queries will search for. Longest-lived rule: the tag set
must be reproducible from the text alone.
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

_ASCII_TOPIC = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,}")


def project_slug(value: str | None, default: str = "general") -> str:
    """One project naming rule for both write paths (ruling 26).

    ``sync_turn`` captures the agent workspace basename; the archiver reads the
    session's ``cwd``. Both must yield the same ``project:`` tag for the same
    project, otherwise archived rows land in a different project namespace than
    live rows and the project tier (a hard tag filter) can never see them.

    Takes a path or a bare name: the last path segment (``/`` or ``\\``),
    lowercased, runs of anything outside ``[0-9A-Za-z_-]`` and CJK collapsed to
    ``-``, trimmed. Empty / all-punctuation falls back to ``default``.
    """
    if not value:
        return default
    text = str(value).strip().replace("\\", "/").rstrip("/")
    name = text.rsplit("/", 1)[-1]
    cleaned = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff_-]+", "-", name.lower()).strip("-")
    return cleaned or default


# -- project mapping via projects.db (D6) ------------------------------------

_PROJECT_MAP_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def hermes_root_of(hermes_home: str | Path | None) -> Path | None:
    """``.../profiles/<name>`` -> its parent's parent; otherwise the home itself."""
    if not hermes_home:
        return None
    p = Path(str(hermes_home))
    if p.parent.name == "profiles":
        return p.parent.parent
    return p


def _norm_dir(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/").lower()


def _read_projects_db(path: Path) -> dict[str, Any] | None:
    """id -> slug, slug -> folder list, from one projects.db. None on any failure."""
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        cached = _PROJECT_MAP_CACHE.get(str(path))
        if cached is not None and cached[0] == stamp:
            return cached[1]
        uri = f"file:{path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            conn.row_factory = sqlite3.Row
            ids: dict[str, str] = {}
            folders: list[tuple[str, str]] = []  # (normalised folder path, project_id)
            for row in conn.execute("SELECT id, slug FROM projects").fetchall():
                if row["slug"]:
                    ids[str(row["id"])] = str(row["slug"])
            try:
                for row in conn.execute(
                    "SELECT project_id, path FROM project_folders"
                ).fetchall():
                    if row["path"]:
                        folders.append((_norm_dir(row["path"]), str(row["project_id"])))
            except sqlite3.Error:
                pass  # table absent: id mapping still usable
        finally:
            conn.close()
        mapping = {"ids": ids, "folders": folders}
        _PROJECT_MAP_CACHE[str(path)] = (stamp, mapping)
        return mapping
    except Exception:  # missing / corrupt / locked: fail-open, caller falls back
        return None


def load_project_map(hermes_home: str | Path | None) -> dict[str, Any]:
    """Merge ``<root>/projects.db`` with the profile's own db (profile wins on id)."""
    root = hermes_root_of(hermes_home)
    merged: dict[str, Any] = {"ids": {}, "folders": []}
    candidates: list[Path] = []
    if root is not None:
        candidates.append(root / "projects.db")
        home = Path(str(hermes_home))
        if home != root:
            candidates.append(home / "projects.db")
    seen: set[str] = set()
    for db in candidates:
        key = str(db.resolve())
        if key in seen:
            continue
        seen.add(key)
        mapping = _read_projects_db(db)
        if not mapping:
            continue
        merged["ids"].update(mapping["ids"])
        folders = [f for f in merged["folders"] if f[0] not in {m[0] for m in mapping["folders"]}]
        merged["folders"] = folders + mapping["folders"]
    # Resolve folder -> slug AFTER the id overlay, so a profile that overrides a
    # project's slug (or re-folders it) also changes what cwd resolves to.
    resolved: list[tuple[str, str]] = []
    for folder, pid in merged["folders"]:
        slug = merged["ids"].get(pid)
        if slug:
            resolved.append((folder, slug))
    return {"ids": merged["ids"], "folders": resolved}


def resolve_project(
    *,
    project_id: str | None = None,
    cwd: str | None = None,
    hermes_home: str | Path | None = None,
    default: str = "general",
) -> str:
    """Project slug for a session/message (D6; live and archive share this).

    Order: ``project_id`` -> ``projects.slug``; ``cwd`` longest prefix match on
    ``project_folders.path`` (case-insensitive, both separators, segment
    boundary: ``C:\\work\\vllm`` must not match ``C:\\work\\vllm-ascend``);
    ``cwd`` basename slug; ``default`` (``general``). A missing or unreadable
    projects.db fails open to the basename rule.
    """
    mapping = load_project_map(hermes_home)
    if project_id:
        slug = mapping["ids"].get(str(project_id))
        if slug:
            return project_slug(slug, default)
    if cwd:
        norm = _norm_dir(cwd)
        best: tuple[int, str] | None = None
        for folder, slug in mapping["folders"]:
            if not folder:
                continue
            if norm == folder or norm.startswith(folder + "/"):
                if best is None or len(folder) > best[0]:
                    best = (len(folder), slug)
        if best is not None:
            return project_slug(best[1], default)
        return project_slug(cwd, default)
    return default


def heuristic_topics(text: str | None, limit: int = 2) -> list[str]:
    """Top ``limit`` ASCII identifiers as ``topic:<word>`` tags (deterministic)."""
    counts = Counter(
        m.group(0).lower()
        for m in _ASCII_TOPIC.finditer(text or "")
        if not m.group(0).isdigit()
    )
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
    return [f"topic:{word}" for word, _ in ranked[:limit]]
