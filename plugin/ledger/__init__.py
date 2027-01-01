"""ledger memory provider plugin (Hermes ``MemoryProvider``).

Installed as ``$HERMES_HOME/plugins/ledger/``: this ``__init__.py`` plus copies
of the repo's ``core/``, ``adapter/``, ``cron/`` and ``vendor/`` packages. The
loader imports this module and calls ``register(ctx)``; the AST check also sees
the ``MemoryProvider`` contract here (``register_memory_provider`` call), so
discovery works even without the text heuristic.

Transports (``LEDGER_TRANSPORT``)
---------------------------------
``service`` (recommended for the multiplexed gateway)
    The plugin only loads the thin loopback client (``ServiceLedgerProvider``)
    from inside its own package namespace (relative imports). It puts NOTHING
    on ``sys.path`` and never occupies the generic top-level names ``core`` /
    ``adapter`` / ``service`` / ``brain4agent`` / ``vendor`` — so one plugin
    copy per profile home (default + ``profiles/<name>``) can be imported and
    registered in the SAME Hermes process, each getting its own
    ``ServiceLedgerProvider`` pointing at the shared loopback service.

``inproc`` (default; single-copy in-process store)
    The plugin exposes its own top-level packages on ``sys.path`` and imports
    ``LedgerProvider`` (which pulls in ``core``). Namespace guard (ruling 10)
    below refuses the load when any of those generic top-level names is
    already loaded from another tree or resolves from an earlier ``sys.path``
    entry, instead of silently shadowing / being shadowed.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import sys
import types
from pathlib import Path

# Top-level modules this plugin puts on sys.path / imports from its own tree
# (inproc transport only; the service transport owns none of them).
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


def _transport() -> str:
    return (os.environ.get("LEDGER_TRANSPORT", "inproc") or "inproc").strip().lower()


def _load_inproc_classes():
    """In-process transport: guard, expose the plugin tree on ``sys.path`` and
    import the store-backed provider (pulls in ``core``). Raises ImportError
    when a generic top-level name collides (ruling 10 namespace guard)."""
    global _ROOT, _CONFLICT
    root = _find_root()
    _ROOT = root
    _CONFLICT = namespace_conflict(root)
    if _CONFLICT:
        raise ImportError(
            f"ledger plugin refused to load (namespace guard): {_CONFLICT}; "
            "remove the conflicting module or reinstall the plugin in its own home"
        )
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from adapter.provider import LedgerProvider  # noqa: E402
    from adapter.service_provider import ServiceLedgerProvider  # noqa: E402

    return LedgerProvider, ServiceLedgerProvider


def _load_thin_service_provider(here: Path):
    """Service transport: load the thin loopback client strictly inside this
    plugin's own package namespace.

    No plugin-root ``sys.path`` entry, no top-level ``core``/``adapter``/
    ``service``/``vendor`` module, no ``core``/``vendor`` import: two profile
    copies in one process register side by side.  Under the Hermes loader the
    plugin is a synthetic package (``__package__`` set, ``__path__`` = plugin
    dir), so plain relative imports stay namespaced.  A bare-module load (no
    package context) or a package whose directory does not hold ``adapter/``
    (repo checkout layout: ``plugin/ledger/__init__.py`` with ``adapter/`` at
    the repo root) gets a private package name derived from the plugin root.
    """
    if __package__:
        try:
            from .adapter.service_provider import ServiceLedgerProvider
            return ServiceLedgerProvider
        except ModuleNotFoundError as exc:
            if (exc.name or "").rsplit(".", 1)[-1] not in ("adapter", "service_provider"):
                raise
    base = here if (here / "adapter" / "service_provider.py").is_file() else _find_root()
    name = "_tal_ledger_thin_" + hashlib.sha1(str(base).encode("utf-8")).hexdigest()[:12]
    pkg = sys.modules.get(name)
    if pkg is None:
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(base)]
        pkg.__package__ = name
        sys.modules[name] = pkg
    return importlib.import_module(f"{name}.adapter.service_provider").ServiceLedgerProvider


if _transport() == "service":
    # Thin client only: nothing top-level, nothing on sys.path.
    ServiceLedgerProvider = _load_thin_service_provider(Path(__file__).resolve().parent)
else:
    LedgerProvider, ServiceLedgerProvider = _load_inproc_classes()


def register(ctx) -> None:
    """Loader entry point: one fresh provider; ``LEDGER_TRANSPORT=service`` picks the thin client."""
    if _transport() == "service":
        ctx.register_memory_provider(ServiceLedgerProvider())
        return
    provider_cls = globals().get("LedgerProvider")
    if provider_cls is None:
        # Imported in service mode, registering in inproc mode: load the
        # store-backed provider now (guard + sys.path insert happen here).
        provider_cls, _service_cls = _load_inproc_classes()
    ctx.register_memory_provider(provider_cls())
