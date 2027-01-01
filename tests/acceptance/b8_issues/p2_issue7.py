"""Probe #7 — install.py preserves repo-external live additions via set-diff +
manifest (contract §3).

Checks:
  G7-1a  clean install: target has vendor/jieba + vendor/ledger_core_rs,
         .tal-install-manifest.json version 1, files == deploy set (sorted
         posix), no __pycache__/*.pyc entries
  G7-1b  local additions (root file, nested dir, binary, empty dir, plus
         __pycache__/*.pyc distractors) survive reinstall byte-equal; empty
         dir survives; pycache distractors are NOT preserved; stdout prints
         one `preserve: <rel>` line per extra + `preserved 4 repo-external
         path(s) not shipped by this install`; manifest still == deploy set
  G7-1c  repeat install: same extras preserved, same preserve lines, manifest
         bytes identical (idempotent), no `note:` line
  G7-2   --allow-real: real-shaped home refused without the flag (PermissionError,
         target untouched) and installs with it (extras preserved + printed)
  G7-3   old manifest lists a file the current repo no longer ships ->
         the file is DELETED (not an extra), while a genuine extra survives
  G7-4   no manifest fallback: legacy file preserved + `note: no previous
         install manifest`; after manifest rewrite the note is gone but the
         extra still survives
  G7-5   corrupt manifest: install does not abort, prints unreadable note,
         preserves the legacy file, rewrites a valid manifest
  G7-6   guard edges: missing home -> NotADirectoryError; target is a file ->
         NotADirectoryError + untouched; symlink in target -> RuntimeError +
         untouched (skipped when symlink cannot be created)
  G7-7   staging carries vendor/jieba and the Rust artifact; deleting
         vendor/jieba from the staged plugin and recalling records
         tokenizer_branch='bigram' (pending T7-ISSUE1 merge -> RED)

Run:  python3 tests/acceptance/b8_issues/p2_issue7.py [--json OUT]
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json, hermes_agent_dir, prepare_sys_path  # noqa: E402

prepare_sys_path()

MANIFEST = ".tal-install-manifest.json"
SUMMARY_FMT = "preserved {n} repo-external path(s) not shipped by this install"


def _load_install_module():
    path = ROOT / "plugin" / "install.py"
    spec = importlib.util.spec_from_file_location("b8_plugin_install", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _expected_deploy(mod) -> list[str]:
    root = Path(mod.REPO_ROOT)
    files: set[str] = set()

    def add_tree(base: Path, prefix: str) -> None:
        for f in base.rglob("*"):
            if not f.is_file():
                continue
            if "__pycache__" in f.parts or f.suffix in (".pyc", ".pyo"):
                continue
            rel = f.relative_to(base).as_posix()
            files.add(f"{prefix}/{rel}" if prefix else rel)

    add_tree(root / "plugin" / "ledger", "")
    for name in mod.COPY_DIRS:
        src = root / name
        if src.is_dir():
            add_tree(src, name)
    for name in mod.COPY_FILES:
        if (root / name).is_file():
            files.add(name)
    return sorted(files)


def _snap(target: Path) -> dict:
    files: dict[str, str] = {}
    dirs: list[str] = []
    if not target.exists():
        return {"files": files, "dirs": dirs, "empty_dirs": []}
    for f in target.rglob("*"):
        rel = f.relative_to(target).as_posix()
        if f.is_symlink():
            files[rel] = "SYMLINK"
        elif f.is_file():
            files[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
        elif f.is_dir():
            dirs.append(rel)
    empty = sorted(d for d in dirs if not any((target / d).iterdir()))
    return {"files": files, "dirs": sorted(dirs), "empty_dirs": empty}


def _run_install(mod, home: Path, *, allow_real: bool = False):
    buf = io.StringIO()
    target = None
    exc = None
    with contextlib.redirect_stdout(buf):
        try:
            target = mod.install(home, allow_real=allow_real)
        except BaseException as e:  # noqa: BLE001 - probe records the type
            exc = e
    return target, buf.getvalue(), exc


def _manifest_files(target: Path) -> tuple[dict | None, bytes | None]:
    mp = target / MANIFEST
    if not mp.is_file():
        return None, None
    raw = mp.read_bytes()
    try:
        return json.loads(raw.decode("utf-8")), raw
    except Exception:
        return None, raw


def _preserve_lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines() if ln.strip().startswith("preserve:")]


def _note_lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines() if ln.strip().startswith("note:")]


def _mkhome(tmp: Path, name: str) -> Path:
    home = tmp / name
    home.mkdir(parents=True, exist_ok=True)
    return home


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p2_issue7")
    tmp = Path(tempfile.mkdtemp(prefix="b8_i7_"))
    mod = _load_install_module()
    deploy = _expected_deploy(mod)
    repo_has_jieba = (ROOT / "vendor" / "jieba" / "__init__.py").is_file()

    # ---- G7-1 clean install / manifest / extras -----------------------------
    home = _mkhome(tmp, "h1")
    target, out1, exc = _run_install(mod, home)
    if exc is not None:
        rec.fail("G7-1a", f"clean install raised: {type(exc).__name__}: {exc}")
        _finish(rec, json_out)
        return 1
    target = Path(target)
    manifest, raw1 = _manifest_files(target)
    clean_ok = (
        target == home / "plugins" / "ledger"
        and (target / "core").is_dir()
        and manifest is not None
        and manifest.get("version") == 1
        and isinstance(manifest.get("files"), list)
        and manifest.get("files") == deploy
        and not any("__pycache__" in p or p.endswith((".pyc", ".pyo")) for p in manifest.get("files", []))
        and _preserve_lines(out1) == [] and _note_lines(out1) == []
    )
    if manifest is None:
        rec.fail("G7-1a", f"no readable {MANIFEST} after clean install (files on target={len(_snap(target)['files'])})")
    else:
        rec.check(
            "G7-1a",
            clean_ok,
            f"clean install: manifest v{manifest.get('version')} files={len(manifest.get('files', []))} "
            f"== deploy({len(deploy)}) sorted={manifest.get('files') == sorted(manifest.get('files', []))} "
            f"out={out1.strip()[:80]!r}",
        )
    if not repo_has_jieba:
        rec.red("G7-1-vendor-jieba", "repo has no vendor/jieba yet (pending T7-ISSUE1 merge into dev)")
    else:
        staged_j = target / "vendor" / "jieba"
        rec.check(
            "G7-1-vendor-jieba",
            (staged_j / "__init__.py").is_file() and (staged_j / "dict.txt").is_file()
            and (staged_j / "LICENSE").is_file()
            and (target / "vendor" / "ledger_core_rs" / "ledger_core_rs.abi3.pyd").is_file()
            and (target / "vendor" / "ledger_core_rs" / "SHA256SUMS").is_file(),
            "staged plugin carries vendor/jieba and vendor/ledger_core_rs/{pyd,SHA256SUMS}",
        )

    extras_bytes = {
        "start-tal.cmd": b"@echo off\r\nrem local entry script\r\n",
        "local_extra/notes.txt": b"local notes v1\n",
        "local_extra/deep/x.bin": bytes(range(256)) * 3,
    }
    (target / "start-tal.cmd").write_bytes(extras_bytes["start-tal.cmd"])
    (target / "local_extra" / "deep").mkdir(parents=True, exist_ok=True)
    for rel, data in extras_bytes.items():
        p = target / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (target / "local_empty").mkdir(exist_ok=True)
    (target / "core" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (target / "core" / "__pycache__" / "junk.pyc").write_bytes(b"junk-pyc")
    (target / "local_extra" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (target / "local_extra" / "__pycache__" / "a.pyc").write_bytes(b"junk-pyc-2")
    expected_preserve = {
        "preserve: start-tal.cmd",
        "preserve: local_extra/notes.txt",
        "preserve: local_extra/deep/x.bin",
        "preserve: local_empty/",
    }

    target2, out2, exc2 = _run_install(mod, home)
    if exc2 is not None:
        rec.fail("G7-1b", f"reinstall raised: {type(exc2).__name__}: {exc2}")
    else:
        kept = {
            rel: (target / rel).is_file() and (target / rel).read_bytes() == data
            for rel, data in extras_bytes.items()
        }
        kept["local_empty/"] = (target / "local_empty").is_dir() and not any((target / "local_empty").iterdir())
        pyc_kept = [p for p in _snap(target)["files"]
                    if "__pycache__" in p or p.endswith((".pyc", ".pyo"))]
        got_preserve = set(_preserve_lines(out2))
        manifest2, raw2 = _manifest_files(target)
        rec.check(
            "G7-1b",
            all(kept.values()) and not pyc_kept
            and got_preserve == expected_preserve
            and SUMMARY_FMT.format(n=4) in out2
            and manifest2 is not None and manifest2.get("files") == deploy
            and _note_lines(out2) == [],
            f"extras preserved={kept} pycache_kept={pyc_kept} preserve_lines={sorted(got_preserve)} "
            f"summary={'preserved 4' in out2} notes={_note_lines(out2)} "
            f"manifest_still_deploy={manifest2.get('files') == deploy if manifest2 else None}",
        )
    target3, out3, exc3 = _run_install(mod, home)
    if exc3 is not None:
        rec.fail("G7-1c", f"third install raised: {exc3}")
    else:
        manifest3, raw3 = _manifest_files(target)
        kept3 = all((target / rel).is_file() and (target / rel).read_bytes() == data
                    for rel, data in extras_bytes.items())
        rec.check(
            "G7-1c",
            kept3 and set(_preserve_lines(out3)) == expected_preserve
            and SUMMARY_FMT.format(n=4) in out3
            and raw3 == raw1 and _note_lines(out3) == [],
            f"repeat install idempotent: extras_kept={kept3} preserve_lines={len(_preserve_lines(out3))} "
            f"manifest_bytes_equal={raw3 == raw1} notes={_note_lines(out3)}",
        )

    # ---- G7-2 --allow-real path ---------------------------------------------
    real_like = tmp / "explicit" / "profiles" / "dev"
    real_like.mkdir(parents=True, exist_ok=True)
    t_ok, out_seed, exc_seed = _run_install(mod, real_like, allow_real=True)
    if exc_seed is not None:
        rec.fail("G7-2a", f"allow_real seed install raised: {type(exc_seed).__name__}: {exc_seed}")
    else:
        t_ok = Path(t_ok)
        (t_ok / "keepme.txt").write_text("keep me\n", encoding="utf-8")
        snap_before = _snap(t_ok)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "plugin" / "install.py"), str(real_like)],
            cwd=str(tmp), capture_output=True, text=True, timeout=120,
        )
        snap_after = _snap(t_ok)
        rec.check(
            "G7-2a",
            proc.returncode != 0 and "PermissionError" in (proc.stderr or proc.stdout)
            and "refusing to install into a real profile home" in (proc.stderr or proc.stdout)
            and snap_after == snap_before,
            f"real-shaped home without --allow-real: rc={proc.returncode} untouched={snap_after == snap_before} "
            f"msg={(proc.stderr or proc.stdout).strip().splitlines()[-1][:90] if (proc.stderr or proc.stdout).strip() else ''}",
        )
        proc2 = subprocess.run(
            [sys.executable, str(ROOT / "plugin" / "install.py"), str(real_like), "--allow-real"],
            cwd=str(tmp), capture_output=True, text=True, timeout=120,
        )
        keep_ok = (t_ok / "keepme.txt").is_file() and (t_ok / "keepme.txt").read_text(encoding="utf-8") == "keep me\n"
        rec.check(
            "G7-2b",
            proc2.returncode == 0 and keep_ok
            and "preserve: keepme.txt" in proc2.stdout
            and SUMMARY_FMT.format(n=1) in proc2.stdout
            and f"installed ledger provider -> {t_ok}" in proc2.stdout,
            f"with --allow-real: rc={proc2.returncode} kept={keep_ok} "
            f"preserve_line={'preserve: keepme.txt' in proc2.stdout}",
        )

    # ---- G7-3 old manifest: previous ship file removed from repo -> deleted --
    home3 = _mkhome(tmp, "h3")
    t3, _, exc3 = _run_install(mod, home3)
    if exc3 is not None:
        rec.fail("G7-3", f"seed install failed: {exc3}")
    else:
        t3 = Path(t3)
        mf, _raw = _manifest_files(t3)
        if mf is not None:
            mf["files"] = sorted(set(mf["files"]) | {"old_module.py"})
            (t3 / MANIFEST).write_text(json.dumps(mf, sort_keys=True) + "\n", encoding="utf-8")
        (t3 / "old_module.py").write_text("old shipped file\n", encoding="utf-8")
        (t3 / "mine.txt").write_text("genuine extra\n", encoding="utf-8")
        t3b, out_old, exc_old = _run_install(mod, home3)
        old_gone = not (t3 / "old_module.py").exists()
        mine_kept = (t3 / "mine.txt").is_file()
        lines = set(_preserve_lines(out_old))
        rec.check(
            "G7-3",
            exc_old is None and old_gone and mine_kept
            and "preserve: mine.txt" in lines
            and all("old_module.py" not in ln for ln in lines)
            and SUMMARY_FMT.format(n=1) in out_old,
            f"previous-ship file deleted={old_gone} genuine extra kept={mine_kept} "
            f"preserve_lines={sorted(lines)} exc={exc_old!r}",
        )

    # ---- G7-4 no manifest fallback ------------------------------------------
    home4 = _mkhome(tmp, "h4")
    t4, _, exc4 = _run_install(mod, home4)
    if exc4 is not None:
        rec.fail("G7-4", f"seed install failed: {exc4}")
    else:
        t4 = Path(t4)
        (t4 / MANIFEST).unlink(missing_ok=True)
        (t4 / "legacy_file.py").write_text("legacy\n", encoding="utf-8")
        _, out4, exc_old4 = _run_install(mod, home4)
        notes4 = _note_lines(out4)
        kept4 = (t4 / "legacy_file.py").is_file()
        rec.check(
            "G7-4a",
            exc_old4 is None and kept4
            and "preserve: legacy_file.py" in set(_preserve_lines(out4))
            and any("no previous install manifest" in ln for ln in notes4),
            f"no-manifest fallback: kept={kept4} notes={notes4[:2]}",
        )
        _, out4b, _ = _run_install(mod, home4)
        kept4b = (t4 / "legacy_file.py").is_file()
        rec.check(
            "G7-4b",
            kept4b and "preserve: legacy_file.py" in set(_preserve_lines(out4b))
            and _note_lines(out4b) == [],
            f"after manifest rewrite: still preserved={kept4b} notes={_note_lines(out4b)} "
            f"preserve_line={'preserve: legacy_file.py' in set(_preserve_lines(out4b))}",
        )

    # ---- G7-5 corrupt manifest ----------------------------------------------
    home5 = _mkhome(tmp, "h5")
    t5, _, exc5 = _run_install(mod, home5)
    if exc5 is not None:
        rec.fail("G7-5", f"seed install failed: {exc5}")
    else:
        t5 = Path(t5)
        (t5 / MANIFEST).write_text("{bad json", encoding="utf-8")
        (t5 / "legacy2.py").write_text("legacy two\n", encoding="utf-8")
        _, out5, exc5b = _run_install(mod, home5)
        notes5 = _note_lines(out5)
        mf5, _ = _manifest_files(t5)
        rec.check(
            "G7-5",
            exc5b is None and (t5 / "legacy2.py").is_file()
            and any("install manifest unreadable" in ln for ln in notes5)
            and "preserve: legacy2.py" in set(_preserve_lines(out5))
            and mf5 is not None and mf5.get("files") == deploy,
            f"corrupt manifest: no abort={exc5b is None} kept={(t5 / 'legacy2.py').is_file()} "
            f"notes={notes5[:2]} manifest_rewritten={mf5 is not None}",
        )

    # ---- G7-6 guard edges ----------------------------------------------------
    edge = []
    try:
        mod.install(tmp / "does_not_exist_home")
        edge.append("missing-home: no raise")
    except NotADirectoryError:
        pass
    except Exception as exc:  # noqa: BLE001
        edge.append(f"missing-home: {type(exc).__name__}")
    home_file = _mkhome(tmp, "h_file")
    (home_file / "plugins").mkdir(exist_ok=True)
    (home_file / "plugins" / "ledger").write_text("i am a file", encoding="utf-8")
    try:
        mod.install(home_file)
        edge.append("target-is-file: no raise")
    except NotADirectoryError:
        pass
    except Exception as exc:  # noqa: BLE001
        edge.append(f"target-is-file: {type(exc).__name__}")
    if (home_file / "plugins" / "ledger").read_text(encoding="utf-8") != "i am a file":
        edge.append("target-is-file: file modified")
    rec.check("G7-6a", not edge, f"guard edges missing-home/target-is-file: {edge or 'ok (NotADirectoryError)'}")

    symlink_note = "skipped (symlink not permitted)"
    home_sym = _mkhome(tmp, "h_sym")
    ts, _, exs = _run_install(mod, home_sym)
    if exs is None:
        ts = Path(ts)
        victim = tmp / "victim.txt"
        victim.write_text("victim\n", encoding="utf-8")
        try:
            os.symlink(victim, ts / "evil_link.txt")
        except OSError:
            pass
        else:
            snap_s = _snap(ts)
            try:
                mod.install(home_sym)
                symlink_note = "no raise (expected RuntimeError)"
            except RuntimeError as exc:
                untouched = _snap(ts) == snap_s
                symlink_note = f"RuntimeError untouched={untouched}: {str(exc)[:80]}"
            except Exception as exc:  # noqa: BLE001
                symlink_note = f"{type(exc).__name__} (expected RuntimeError)"
            if "skipped" not in symlink_note:
                rec.check("G7-6b", symlink_note.startswith("RuntimeError untouched=True"), symlink_note)
    if "skipped" in symlink_note:
        rec.info("G7-6b", symlink_note)

    # ---- G7-7 staging linkage + obs tokenizer_branch ------------------------
    obs_model_src = (ROOT / "core" / "obs" / "model.py").read_text(encoding="utf-8", errors="ignore")
    has_tb = "tokenizer_branch" in obs_model_src
    if not repo_has_jieba:
        rec.red("G7-7a", "repo has no vendor/jieba yet (pending T7-ISSUE1 merge into dev)")
        rec.red("G7-7b", "pending T7-ISSUE1 merge (vendor/jieba + tokenizer_branch column)")
    elif not has_tb:
        rec.red("G7-7b", "obs model has no tokenizer_branch column yet (pending T7-ISSUE1 merge)")
    else:
        home7 = _mkhome(tmp, "h7")
        t7, _, _ = _run_install(mod, home7)
        t7 = Path(t7)
        shutil.rmtree(t7 / "vendor" / "jieba")
        _, out7, exc7 = _run_install(mod, home7)
        restored = (t7 / "vendor" / "jieba" / "__init__.py").is_file() and (t7 / "vendor" / "jieba" / "dict.txt").is_file()
        rec.check("G7-7a", exc7 is None and restored,
                  f"deleting staged vendor/jieba then reinstall restores it: restored={restored}")
        # delete vendor/jieba from the staged plugin, then run a recall through
        # the staged plugin in a subprocess and read the obs sidecar row
        shutil.rmtree(t7 / "vendor" / "jieba")
        scene = tmp / "scene7"
        scene.mkdir(parents=True)
        code = f"""
import json, os, sys
sys.path.insert(0, {str(t7)!r})
agent = {str(hermes_agent_dir() or '')!r}
if agent and agent not in sys.path:
    sys.path.append(agent)
from adapter.provider import LedgerProvider
from core.obs.store import ObsStore
home = {str(scene / 'profiles' / 'dev')!r}
os.makedirs(home, exist_ok=True)
os.environ['HERMES_MEMORY_DB'] = {str(scene / 'ledger.db')!r}
os.environ['HERMES_MEMORY_HOME'] = home
os.environ.pop('LEDGER_TOKENIZER_BRANCH', None)
p = LedgerProvider()
p.initialize('b8c7', hermes_home=home, platform='cli', agent_context='primary',
             agent_workspace='hermes', cwd={str(scene)!r}, resumed=False, message_count=0)
p._store.add(kind='fact', tags=['project:b8c7'], text='部署 脚本 日志 检索 tokenizerbranch probe')
p.prefetch('部署 脚本 日志', session_id='b8c7')
obs_path = {str(scene / 'ledger_obs.db')!r}
obs = ObsStore(obs_path)
err = obs.check()
rows = obs.all_events()
obs.close()
print(json.dumps({{'err': err, 'n': len(rows), 'tb': getattr(rows[-1], 'tokenizer_branch', None) if rows else None,
                   'impl': getattr(rows[-1], 'impl', None) if rows else None}}))
"""
        proc = subprocess.run([sys.executable, "-c", code], cwd=str(scene),
                              capture_output=True, text=True, timeout=180)
        line = (proc.stdout or "").strip().splitlines()[-1:] or [""]
        try:
            res = json.loads(line[0])
        except Exception:
            res = {}
        rec.check(
            "G7-7b",
            proc.returncode == 0 and res.get("err") == "" and res.get("n", 0) >= 1
            and res.get("tb") == "bigram",
            f"staged plugin without vendor/jieba -> recall obs tokenizer_branch='bigram': "
            f"rc={proc.returncode} res={res} stderr={(proc.stderr or '')[-120:]}",
        )

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p2_issue7", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
