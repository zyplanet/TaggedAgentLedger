"""Install the ledger memory provider into a HERMES_HOME's ``plugins/ledger/``.

Refuses to touch a real profile home (no ``memory.provider`` change either —
activation is a separate, user-approved step):

    python plugin/install.py <hermes_home>            # install / overwrite plugin dir
    python plugin/install.py --check <hermes_home>    # print the target and exit

Layout created under ``<hermes_home>/plugins/ledger/``::

    __init__.py
    core/**  adapter/*  vendor/**  NOTICE  README.md
"""

from __future__ import annotations

import argparse
import shutil
import sys
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COPY_DIRS = ("core", "adapter", "vendor", "service")
COPY_FILES = ("NOTICE", "README.md", "README.zh-CN.md", "NOTES.md")


def is_real_profile_home(hermes_home: Path) -> bool:
    """True for Hermes's default home or a ``profiles/<name>`` home itself.

    A path-level ``cache``/``scratch`` segment is not a blanket bypass: an
    isolated home lives inside the Hermes tree (``.../profiles/<p>/cache/scratch/...``)
    so only the END of the path decides. ``profiles/cache`` is a real profile
    named ``cache`` and is refused like any other.
    """
    resolved = hermes_home.resolve()
    parts = [p.lower() for p in resolved.parts]
    if parts and parts[-1] == "hermes":
        return True
    if "profiles" in parts and parts.index("profiles") == len(parts) - 2:
        return True
    try:
        default_root = (
            Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "hermes"
        )
        if resolved == default_root.resolve():
            return True
        rel = resolved.relative_to(default_root.resolve())
        if rel.parts and rel.parts[0] == "profiles" and len(rel.parts) == 2:
            return True
    except (ValueError, OSError):
        pass
    return False


def install(hermes_home: str | Path, *, allow_real: bool = False) -> Path:
    home = Path(hermes_home).expanduser()
    if is_real_profile_home(home) and not allow_real:
        raise PermissionError(
            f"refusing to install into a real profile home: {home} "
            "(pass --allow-real only after the user approves activation)"
        )
    if not home.is_dir():
        raise NotADirectoryError(f"HERMES_HOME does not exist: {home}")
    target = home / "plugins" / "ledger"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    # the plugin's own files (entry point + cron job body), then the libraries
    shutil.copytree(REPO_ROOT / "plugin" / "ledger", target, dirs_exist_ok=True, ignore=ignore)
    for name in COPY_DIRS:
        shutil.copytree(REPO_ROOT / name, target / name, ignore=ignore)
    for name in COPY_FILES:
        src = REPO_ROOT / name
        if src.is_file():
            shutil.copy2(src, target / name)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("hermes_home", help="isolated HERMES_HOME (e.g. a scratch dir)")
    parser.add_argument("--check", action="store_true", help="print target without copying")
    parser.add_argument("--allow-real", action="store_true", help="allow a real profile home")
    args = parser.parse_args(argv)
    home = Path(args.hermes_home).expanduser()
    if args.check:
        print(home / "plugins" / "ledger")
        return 0
    target = install(home, allow_real=args.allow_real)
    print(f"installed ledger provider -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
