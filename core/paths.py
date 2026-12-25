"""Store path resolution.

One place decides where ``ledger.db`` lives, so tests and the archiver can be
redirected without touching code:

1. an explicit path passed by the caller;
2. ``HERMES_MEMORY_DB`` — full path to the database file (highest precedence,
   used by the test suite and by ad-hoc scratch runs);
3. ``HERMES_MEMORY_HOME`` — directory that holds ``ledger.db``;
4. the shared default ``%LOCALAPPDATA%\\hermes-memory\\ledger.db`` (POSIX
   fallback ``$XDG_DATA_HOME/hermes-memory`` / ``~/.local/share/hermes-memory``).

The default lives *outside* ``HERMES_HOME`` on purpose: the store is shared by
every profile on the machine (architecture §2), while a profile's HERMES_HOME is
per-profile.
"""

from __future__ import annotations

import os
from pathlib import Path

DB_FILENAME = "ledger.db"

ENV_DB = "HERMES_MEMORY_DB"
ENV_HOME = "HERMES_MEMORY_HOME"

SIDECAR_SUFFIXES = ("-wal", "-shm")


def default_home() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        return Path(local) / "hermes-memory"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "hermes-memory"


def resolve_db_path(explicit: str | Path | None = None) -> Path:
    """Return the database path for this process (see module docstring)."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit).expanduser()
    env_db = os.environ.get(ENV_DB, "").strip()
    if env_db:
        return Path(env_db).expanduser()
    env_home = os.environ.get(ENV_HOME, "").strip()
    if env_home:
        return Path(env_home).expanduser() / DB_FILENAME
    return default_home() / DB_FILENAME


def backup_paths(explicit: str | Path | None = None) -> list[str]:
    """Files ``hermes backup`` should carry: the db plus its WAL sidecars.

    Sidecars are listed only when they exist — backup tools must not be handed
    paths that are not there. Must work without initialize() or a live
    connection (MemoryProvider.backup_paths contract).
    """
    path = resolve_db_path(explicit)
    out = [str(path)]
    for suffix in SIDECAR_SUFFIXES:
        side = Path(str(path) + suffix)
        if side.exists():
            out.append(str(side))
    return out
