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
import json
import shutil
import sys
import os
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COPY_DIRS = ("core", "adapter", "vendor", "service")
COPY_FILES = ("NOTICE", "README.md", "README.zh-CN.md", "NOTES.md")

# Issue #7 (contract §3.2): install-set accounting.
# MANIFEST_NAME records, at the target root, the exact set of files THIS
# install copied from the repo. On the next install everything in the target
# that is NOT in the previous manifest (files removed from the repo included)
# is a repo-external "live addition": it is preserved and printed, never
# silently destroyed by rmtree.
MANIFEST_NAME = ".tal-install-manifest.json"
NOTE_NO_MANIFEST = "note: no previous install manifest; comparing against this repo deploy list"
NOTE_UNREADABLE = "note: install manifest unreadable; falling back to repo deploy list"


def _ignored_name(name: str) -> bool:
    return name == "__pycache__" or name.endswith((".pyc", ".pyo"))


def deploy_files() -> list[str]:
    """Sorted target-relative posix paths this install copies from the repo.

    = ``plugin/ledger/**`` (at the target root) + ``COPY_DIRS`` trees +
    existing ``COPY_FILES``; excludes ``__pycache__`` / ``*.pyc`` / ``*.pyo``
    and the manifest itself. Pure (walks the repo only).
    """
    files: set[str] = set()

    def add_tree(base: Path, prefix: str) -> None:
        if not base.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            rel_dir = Path(dirpath).relative_to(base)
            for fn in filenames:
                if _ignored_name(fn) or fn == MANIFEST_NAME:
                    continue
                rel = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
                files.add(f"{prefix}/{rel}" if prefix else rel)

    add_tree(REPO_ROOT / "plugin" / "ledger", "")
    for name in COPY_DIRS:
        add_tree(REPO_ROOT / name, name)
    for name in COPY_FILES:
        if (REPO_ROOT / name).is_file():
            files.add(name)
    return sorted(files)


def read_manifest(target: Path) -> tuple[list[str] | None, str | None]:
    """(previous manifest files, unreadable-note) for ``target``.

    No manifest at all -> ``(None, None)``. A manifest that exists but cannot
    be parsed / has the wrong shape -> ``(None, NOTE_UNREADABLE)`` (never
    aborts the install).
    """
    path = target / MANIFEST_NAME
    if not path.exists():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("unsupported manifest shape")
        files = data.get("files")
        if not isinstance(files, list) or not all(isinstance(x, str) for x in files):
            raise ValueError("manifest files must be a list of strings")
        return list(files), None
    except Exception:
        return None, NOTE_UNREADABLE


def scan_target(target: Path) -> tuple[list[str], list[str]]:
    """(files, empty-dir entries) of ``target`` (contract §3.2 / §3.5).

    Walks without following symlinks; skips ``__pycache__`` dirs, ``*.pyc`` /
    ``*.pyo`` and the root manifest; records empty directories with a trailing
    ``"/"``. A symlink or any non-regular file inside the target raises
    ``RuntimeError`` (the caller has not touched the target yet, so rmtree can
    never follow a link). Missing target -> empty lists.
    """
    files: list[str] = []
    empty_dirs: list[str] = []
    if not target.exists():
        return files, empty_dirs
    if not target.is_dir():
        raise NotADirectoryError(f"install target exists and is not a directory: {target}")
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        base = Path(dirpath)
        keep_dirs = []
        for d in dirnames:
            p = base / d
            if p.is_symlink():
                raise RuntimeError(f"refusing to install over a symbolic link in target: {p}")
            if d == "__pycache__":
                continue
            keep_dirs.append(d)
        dirnames[:] = keep_dirs
        for fn in filenames:
            p = base / fn
            rel = p.relative_to(target).as_posix()
            if p.is_symlink():
                raise RuntimeError(f"refusing to install over a symbolic link in target: {p}")
            if not p.is_file():
                raise RuntimeError(f"refusing to install over a non-regular file in target: {p}")
            if rel == MANIFEST_NAME or fn.endswith((".pyc", ".pyo")):
                continue
            files.append(rel)
        if base != target and not keep_dirs and not [
            fn for fn in filenames if not fn.endswith((".pyc", ".pyo"))
        ]:
            empty_dirs.append(base.relative_to(target).as_posix() + "/")
    return files, empty_dirs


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
    if target.exists() and not target.is_dir():
        raise NotADirectoryError(f"install target exists and is not a directory: {target}")

    # ---- contract §3.3: set-diff every repo-external path before rmtree ----
    deploy = deploy_files()
    prev, unreadable_note = read_manifest(target) if target.is_dir() else (None, None)
    known = set(prev) if prev is not None else set(deploy)
    target_files, empty_dirs = scan_target(target)  # raises before any mutation
    extras = sorted(p for p in [*target_files, *empty_dirs] if p not in known)

    if unreadable_note:
        print(unreadable_note)

    temp_dir: Path | None = None
    if extras:
        # stage the live additions next to the target, rebuild, restore, verify
        temp_dir = target.parent / f".ledger-install-preserve-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            temp_dir.mkdir(parents=True, exist_ok=False)
            for rel in extras:
                if rel.endswith("/"):
                    (temp_dir / rel.rstrip("/")).mkdir(parents=True, exist_ok=True)
                else:
                    dst = temp_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target / rel, dst)
        except Exception as exc:  # noqa: BLE001 - report + keep the staging dir
            raise RuntimeError(
                f"install failed to preserve local additions: {extras} "
                f"(staged copy kept at {temp_dir}): {type(exc).__name__}: {exc}"
            ) from exc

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

    if extras and temp_dir is not None:
        try:
            for rel in extras:
                if rel.endswith("/"):
                    (target / rel.rstrip("/")).mkdir(parents=True, exist_ok=True)
                    continue
                dst = target / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(temp_dir / rel, dst)
            bad: list[str] = []
            for rel in extras:
                if rel.endswith("/"):
                    if not (target / rel.rstrip("/")).is_dir():
                        bad.append(rel)
                    continue
                src = temp_dir / rel
                dst = target / rel
                if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                    bad.append(rel)
            if bad:
                raise RuntimeError(
                    f"install failed to preserve local additions: {bad} "
                    f"(staged copy kept at {temp_dir})"
                )
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001 - report + keep the staging dir
            raise RuntimeError(
                f"install failed to preserve local additions: {extras} "
                f"(staged copy kept at {temp_dir}): {type(exc).__name__}: {exc}"
            ) from exc
        shutil.rmtree(temp_dir, ignore_errors=True)

    if extras:
        for rel in extras:
            print(f"preserve: {rel}")
        print(f"preserved {len(extras)} repo-external path(s) not shipped by this install")
        if prev is None and not unreadable_note:
            print(NOTE_NO_MANIFEST)

    manifest = {"version": 1, "files": deploy}
    (target / MANIFEST_NAME).write_text(
        json.dumps(manifest, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )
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
