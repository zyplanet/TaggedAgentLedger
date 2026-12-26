"""ledger memory provider plugin (Hermes ``MemoryProvider``).

Installed as ``$HERMES_HOME/plugins/ledger/``: this ``__init__.py`` plus copies
of the repo's ``core/``, ``adapter/``, ``cron/`` and ``vendor/`` packages. The
loader imports this module and calls ``register(ctx)``; the AST check also sees
the ``MemoryProvider`` contract here (``register_memory_provider`` call +
subclass import), so discovery works even without the text heuristic.

Namespace guard (ruling 10)
---------------------------
This plugin exposes generic top-level package names (``core``, ``adapter``,
``brain4agent``) on the Hermes process's ``sys.path``. Before doing that it
checks that none of them is already loaded from somewhere else or would be
resolved from an earlier ``sys.path`` entry. A conflict refuses the load with a
clear message instead of silently shadowing another plugin's ``core`` (or being
shadowed by it).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Top-level modules this plugin puts on sys.path / imports from its own tree.
OWNED_TOP_LEVEL = ("core", "adapter", "brain4agent", "service")


def _find_root() -> Path:
    """Directory holding ``core/store.py`` and ``adapter/provider.py``.

    Works in both layouts: the repo (``plugin/ledger/__init__.py`` -> repo root)
    and an installed copy (``$HERMES_HOME/plugins/ledger/core/...``).
    """
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "core" / "store.py").is_file() and (
            candidate / "adapter" / "provider.py"
        ).is_file():
            return candidate
    raise RuntimeError(
        "ledger plugin cannot locate its core/adapter packages next to "
        f"{here} — reinstall the plugin (core/, adapter/, vendor/ must sit in the plugin dir)"
    )


def _same_tree(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _module_origin(module) -> Path | None:
    """File or namespace-package directory a loaded module came from."""
    filename = getattr(module, "__file__", None)
    if filename:
        return Path(filename)
    paths = getattr(module, "__path__", None)
    if paths:
        try:
            first = list(paths)[0]
        except (TypeError, IndexError):
            return None
        return Path(first)
    return None


def _owned(name: str, origin: Path, root: Path) -> bool:
    owned = (root / _package_dir(name, root)).resolve()
    try:
        resolved = origin.resolve()
    except OSError:
        return False
    return resolved == owned or owned in resolved.parents


def namespace_conflict(root: Path) -> str | None:
    """Reason string when a generic top-level name would collide, else None.

    Two ways a collision shows up:
    * the module is already in ``sys.modules`` and comes from another tree;
    * an earlier ``sys.path`` entry provides that name from another tree.
    """
    for name in OWNED_TOP_LEVEL:
        loaded = sys.modules.get(name)
        if loaded is not None:
            origin = _module_origin(loaded)
            if origin is None or not _owned(name, origin, root):
                return f"top-level module {name!r} is already loaded from {origin!r}"
            continue
        for entry in sys.path:
            base = Path(entry or ".")
            pkg_dir = base / name
            mod_file = base / f"{name}.py"
            if pkg_dir.is_dir():
                if _same_tree(pkg_dir, root / _package_dir(name, root)):
                    break  # resolves to our own tree
                return f"top-level module {name!r} would resolve to {base}"
            if mod_file.is_file():
                return f"top-level module {name!r} would resolve to {mod_file}"
    return None


def _package_dir(name: str, root: Path) -> Path:
    """Where this plugin keeps ``name`` inside its own tree."""
    if name == "core":
        return Path("core")
    if name == "adapter":
        return Path("adapter")
    if name == "service":
        return Path("service")
    return Path("vendor") / "brain4agent"


_ROOT = _find_root()
_CONFLICT = namespace_conflict(_ROOT)
if _CONFLICT:
    raise ImportError(
        f"ledger plugin refused to load (namespace guard): {_CONFLICT}; "
        "remove the conflicting module or reinstall the plugin in its own home"
    )
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapter.provider import LedgerProvider  # noqa: E402
from adapter.service_provider import ServiceLedgerProvider  # noqa: E402


def _transport() -> str:
    return (os.environ.get("LEDGER_TRANSPORT", "inproc") or "inproc").strip().lower()


def register(ctx) -> None:
    """Loader entry point: one fresh provider; ``LEDGER_TRANSPORT=service`` picks the thin client."""
    if _transport() == "service":
        ctx.register_memory_provider(ServiceLedgerProvider())
    else:
        ctx.register_memory_provider(LedgerProvider())
