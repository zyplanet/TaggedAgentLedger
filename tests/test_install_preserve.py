"""Issue #7: install.py preserves repo-external live additions (contract §3).

The install is a set-diff between the target tree and the repo deploy manifest
(``.tal-install-manifest.json``): anything in the target that is not a file the
previous install shipped (or, on a first install, not in the current repo
deploy list) is a live addition — it is staged next to the target, restored
after the rebuild, verified byte-for-byte and printed. ``__pycache__`` /
``*.pyc`` / ``*.pyo`` are never additions and are cleaned by the rebuild.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _mod():
    path = ROOT / "plugin" / "install.py"
    spec = importlib.util.spec_from_file_location("plugin_install_i7", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MANIFEST = ".tal-install-manifest.json"


def _install(mod, home, **kw):
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        target = mod.install(home, **kw)
    return Path(target), buf.getvalue()


def test_deploy_files_excludes_pycache_and_manifest(tmp_path):
    mod = _mod()
    deploy = mod.deploy_files()
    assert deploy == sorted(deploy)
    assert "vendor/jieba/__init__.py" in deploy
    assert "vendor/ledger_core_rs/SHA256SUMS" in deploy
    assert "core/store.py" in deploy
    assert not any("__pycache__" in p or p.endswith((".pyc", ".pyo")) for p in deploy)
    assert MANIFEST not in deploy


def test_clean_install_writes_manifest_and_extras_survive(tmp_path):
    mod = _mod()
    home = tmp_path / "home"
    home.mkdir()
    target, out = _install(mod, home)
    assert out.strip() == ""
    manifest = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["version"] == 1 and manifest["files"] == mod.deploy_files()

    # live additions in the target: root file, nested file, empty dir + pycache
    (target / "start-tal.cmd").write_bytes(b"@echo off\r\n")
    (target / "local_extra" / "deep").mkdir(parents=True)
    (target / "local_extra" / "deep" / "x.bin").write_bytes(bytes(range(256)))
    (target / "local_empty").mkdir()
    (target / "core" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (target / "core" / "__pycache__" / "junk.pyc").write_bytes(b"x")

    target2, out2 = _install(mod, home)
    assert target2 == target
    assert (target / "start-tal.cmd").read_bytes() == b"@echo off\r\n"
    assert (target / "local_extra" / "deep" / "x.bin").read_bytes() == bytes(range(256))
    assert (target / "local_empty").is_dir() and not any((target / "local_empty").iterdir())
    # pycache is not a live addition and is cleaned
    assert not (target / "core" / "__pycache__").exists()
    lines = [ln.strip() for ln in out2.splitlines() if ln.strip()]
    assert "preserve: start-tal.cmd" in lines
    assert "preserve: local_extra/deep/x.bin" in lines
    assert "preserve: local_empty/" in lines
    assert "preserved 3 repo-external path(s) not shipped by this install" in lines
    assert not any(ln.startswith("note:") for ln in lines)
    # manifest still lists only repo files
    manifest2 = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    assert manifest2["files"] == mod.deploy_files()


def test_previous_ship_file_removed_from_repo_is_deleted(tmp_path):
    """A file the previous manifest shipped is NOT an addition: if the current
    repo no longer ships it, the rebuild deletes it (no permanent zombie)."""
    mod = _mod()
    home = tmp_path / "home"
    home.mkdir()
    target, _ = _install(mod, home)
    mf = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    mf["files"] = sorted(set(mf["files"]) | {"old_module.py"})
    (target / MANIFEST).write_text(json.dumps(mf, sort_keys=True) + "\n", encoding="utf-8")
    (target / "old_module.py").write_text("old shipped file\n", encoding="utf-8")
    (target / "mine.txt").write_text("genuine extra\n", encoding="utf-8")
    _, out = _install(mod, home)
    assert not (target / "old_module.py").exists()
    assert (target / "mine.txt").is_file()
    assert "preserve: mine.txt" in out and "old_module.py" not in out


def test_no_manifest_fallback_keeps_legacy_once_and_notes(tmp_path):
    mod = _mod()
    home = tmp_path / "home"
    home.mkdir()
    target, _ = _install(mod, home)
    (target / MANIFEST).unlink()
    (target / "legacy_file.py").write_text("legacy\n", encoding="utf-8")
    _, out1 = _install(mod, home)
    assert (target / "legacy_file.py").is_file()
    assert "preserve: legacy_file.py" in out1
    assert "note: no previous install manifest; comparing against this repo deploy list" in out1
    _, out2 = _install(mod, home)
    assert (target / "legacy_file.py").is_file()
    assert "preserve: legacy_file.py" in out2
    assert "note:" not in out2  # manifest rewritten: no more fallback note


def test_corrupt_manifest_does_not_abort(tmp_path):
    mod = _mod()
    home = tmp_path / "home"
    home.mkdir()
    target, _ = _install(mod, home)
    (target / MANIFEST).write_text("{bad json", encoding="utf-8")
    (target / "legacy2.py").write_text("legacy two\n", encoding="utf-8")
    _, out = _install(mod, home)
    assert (target / "legacy2.py").is_file()
    assert "note: install manifest unreadable; falling back to repo deploy list" in out
    assert "preserve: legacy2.py" in out
    mf = json.loads((target / MANIFEST).read_text(encoding="utf-8"))
    assert mf["files"] == mod.deploy_files()


def test_guard_and_target_is_file(tmp_path):
    mod = _mod()
    with pytest.raises(NotADirectoryError):
        mod.install(tmp_path / "missing_home")
    home = tmp_path / "h"
    (home / "plugins").mkdir(parents=True)
    (home / "plugins" / "ledger").write_text("i am a file", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        mod.install(home)
    assert (home / "plugins" / "ledger").read_text(encoding="utf-8") == "i am a file"


def test_unauthorized_real_home_raises_before_touching_target(tmp_path):
    mod = _mod()
    real_like = tmp_path / "explicit" / "profiles" / "dev"
    real_like.mkdir(parents=True)
    target, _ = _install(mod, real_like, allow_real=True)
    (target / "keep.txt").write_text("keep\n", encoding="utf-8")
    before = {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    with pytest.raises(PermissionError):
        mod.install(real_like)
    after = {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert after == before
    # the same home with allow_real keeps the addition and prints it
    _, out = _install(mod, real_like, allow_real=True)
    assert (target / "keep.txt").is_file()
    assert "preserve: keep.txt" in out
