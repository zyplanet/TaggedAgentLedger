#!/usr/bin/env python3
"""Start the ledger loopback service at logon/boot and supervise it.

Public, reusable reference implementation (stdlib only, no machine-specific
paths).  It reuses the repository's own service entry point
(``python -m service run --port <port> --state-dir <dir>``) and never invents a
second protocol:

* ``install``   register a Windows Task Scheduler task that runs
                ``service_task.py supervise ...`` at logon (default, works for a
                normal user; needs a desktop session) or at boot (``--mode boot``:
                BootTrigger + LogonTrigger, S4U, requires an elevated shell).
                An existing task with the same name is exported to an explicit
                ``--backup-dir`` first (an existing backup file is never
                overwritten).
* ``uninstall`` delete the task (refuses nothing; reports "not installed").
* ``status``    show task installation, the service recorded in
                ``service.json`` (never the token), its ``/v1/health`` answer
                and the supervisor log tail.
* ``supervise`` (also accepted as the legacy flag ``--supervise``) run
                ``python -m service run`` in a loop: exit code 0 (a clean
                ``python -m service stop``) ends the supervisor; any non-zero
                exit (killed / crashed service) is followed by a restart after
                ``--restart-delay`` seconds (default 3).  Logs go to
                ``<state-dir>/service-supervisor.log``; ``service.json`` (and its
                bearer token) is never printed or logged.

The supervisor loop is intentionally thin: the outer safety net (supervisor
itself killed, machine reboot) is the scheduled task's ``RestartOnFailure`` +
triggers.  On Linux/macOS use the native unit snippets in the README
(systemd ``Restart=on-failure`` / launchd ``KeepAlive``) instead.

Examples
--------
    python tools/service_task.py install --state-dir <dir> --port 18765 \\
        --plugin-root <plugin-root> --tokenizer-branch jieba
    python tools/service_task.py status --json
    python tools/service_task.py uninstall
    python tools/service_task.py supervise --state-dir <dir> --port 18765
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = os.name

DEFAULT_TASK_NAME = "TAL_Ledger_Service"
DEFAULT_PORT = 18765
DEFAULT_RESTART_DELAY = 3.0
DEFAULT_RESTART_COUNT = 999
DEFAULT_RESTART_INTERVAL = "PT1M"
BOOT_TRIGGER_DELAY = "PT10S"
LOGON_TRIGGER_DELAY = "PT15S"
TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
SUPERVISOR_LOG_NAME = "service-supervisor.log"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NOT_ADMIN = 5
EXIT_JIEBA_PATH = 4


# --------------------------------------------------------------------------- #
# defaults (mirror service/server.py)
# --------------------------------------------------------------------------- #
def default_state_dir() -> Path:
    """Same resolution as ``service.server._state_dir(None)``."""
    home = os.environ.get("HERMES_MEMORY_HOME")
    if home:
        return Path(home).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "hermes-memory"


def default_port() -> int:
    try:
        return int(os.environ.get("LEDGER_SERVICE_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT


def default_user() -> str:
    domain = os.environ.get("USERDOMAIN")
    user = os.environ.get("USERNAME") or os.environ.get("USER") or getpass.getuser()
    return f"{domain}\\{user}" if domain else user


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------- #
# pure helpers: XML generation / parsing
# --------------------------------------------------------------------------- #
def _quote_arg(arg: str) -> str:
    """Quote one Windows argument for the task's ``<Arguments>`` string."""
    if any(ch in arg for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"control character in argument: {arg!r}")
    if arg == "":
        return '""'
    if any(ch in arg for ch in (' ', "\t", '"')):
        if '"' in arg:
            raise ValueError(f'embedded double quote in argument: {arg!r}')
        return f'"{arg}"'
    return arg


def supervise_argv(
    *,
    script: str,
    python: str,
    plugin_root: str,
    state_dir: str,
    port: int,
    restart_delay: float = DEFAULT_RESTART_DELAY,
    tokenizer_branch: str | None = None,
    hermes_agent_root: str | None = None,
) -> list[str]:
    """Arguments list of the ``supervise`` action stored in the task."""
    args = [
        script,
        "supervise",
        "--python",
        python,
        "--plugin-root",
        plugin_root,
        "--state-dir",
        state_dir,
        "--port",
        str(int(port)),
        "--restart-delay",
        str(float(restart_delay)),
    ]
    if tokenizer_branch:
        args += ["--tokenizer-branch", tokenizer_branch]
    if hermes_agent_root:
        args += ["--hermes-agent-root", hermes_agent_root]
    return args


def build_task_xml(
    *,
    task_name: str,
    python: str,
    script: str,
    plugin_root: str,
    state_dir: str,
    port: int,
    mode: str = "logon",
    user: str | None = None,
    restart_count: int = DEFAULT_RESTART_COUNT,
    restart_interval: str = DEFAULT_RESTART_INTERVAL,
    tokenizer_branch: str | None = None,
    hermes_agent_root: str | None = None,
) -> str:
    """Render the Task Scheduler XML (UTF-16 text, ``<?xml ... encoding="UTF-16"?>``).

    ``mode`` is ``"logon"`` (InteractiveToken + LeastPrivilege; a normal user
    can register it; runs only while the user is logged on) or ``"boot"``
    (S4U + LeastPrivilege + BootTrigger + LogonTrigger; requires an elevated
    registration).
    """
    if mode not in ("logon", "boot"):
        raise ValueError(f"unknown mode: {mode!r}")
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"port out of range: {port!r}")
    if int(restart_count) < 0:
        raise ValueError(f"restart_count must be >= 0: {restart_count!r}")
    if not re.fullmatch(r"PT\d+[SMH]", str(restart_interval)):
        raise ValueError(f"restart_interval must look like PT1M/PT30S/PT2H: {restart_interval!r}")
    who = user or default_user()
    argv = supervise_argv(
        script=script,
        python=python,
        plugin_root=plugin_root,
        state_dir=state_dir,
        port=port,
        tokenizer_branch=tokenizer_branch,
        hermes_agent_root=hermes_agent_root,
    )
    arguments = " ".join(_quote_arg(a) for a in argv)
    logon_type = "S4U" if mode == "boot" else "InteractiveToken"
    run_level = "      <RunLevel>LeastPrivilege</RunLevel>\n"

    logon_trigger = (
        "    <LogonTrigger>\n"
        f"      <Delay>{LOGON_TRIGGER_DELAY}</Delay>\n"
        f"      <UserId>{escape(who)}</UserId>\n"
        "    </LogonTrigger>\n"
    )
    triggers = (
        "    <BootTrigger>\n"
        f"      <Delay>{BOOT_TRIGGER_DELAY}</Delay>\n"
        "    </BootTrigger>\n" + logon_trigger
        if mode == "boot"
        else logon_trigger
    )
    description = (
        f"TAL ledger loopback service ({'S4U boot' if mode == 'boot' else 'logon'}, "
        f"port {int(port)}), supervised by tools/service_task.py; "
        "stop cleanly with: python -m service stop --state-dir <dir>"
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.3" xmlns="{TASK_XML_NS}">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{escape(description)}</Description>\n"
        f"    <URI>\\{escape(task_name)}</URI>\n"
        "  </RegistrationInfo>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{escape(who)}</UserId>\n"
        f"      <LogonType>{logon_type}</LogonType>\n"
        f"{run_level}"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <RestartOnFailure>\n"
        f"      <Count>{int(restart_count)}</Count>\n"
        f"      <Interval>{escape(str(restart_interval))}</Interval>\n"
        "    </RestartOnFailure>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <IdleSettings>\n"
        "      <Duration>PT10M</Duration>\n"
        "      <WaitTimeout>PT1H</WaitTimeout>\n"
        "      <StopOnIdleEnd>true</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <UseUnifiedSchedulingEngine>true</UseUnifiedSchedulingEngine>\n"
        "  </Settings>\n"
        "  <Triggers>\n"
        f"{triggers}"
        "  </Triggers>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{escape(python)}</Command>\n"
        f"      <Arguments>{escape(arguments)}</Arguments>\n"
        f"      <WorkingDirectory>{escape(plugin_root)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )
    ElementTree.fromstring(xml)  # validate before anyone imports it
    return xml


def parse_task_mode(xml_text: str) -> str:
    """``boot`` when the registered principal logon type is S4U, else ``logon``."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return "unknown"
    ns = {"t": TASK_XML_NS}
    node = root.find(".//t:Principals/t:Principal/t:LogonType", ns)
    if node is not None and (node.text or "").strip().upper() == "S4U":
        return "boot"
    return "logon"


# --------------------------------------------------------------------------- #
# schtasks runner boundary (injectable for tests)
# --------------------------------------------------------------------------- #
def _decode(data: object) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    assert isinstance(data, (bytes, bytearray))
    raw = bytes(data)
    for enc in ("utf-8", "mbcs", "utf-16"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def default_runner(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess:
    """Run one child command (schtasks or ``python -m service``)."""
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as fh:
            return subprocess.run(
                cmd,
                env=env,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=0x08000000 if PLATFORM == "nt" else 0,  # CREATE_NO_WINDOW
            )
    return subprocess.run(cmd, env=env, cwd=cwd, capture_output=True)


def _is_access_denied(message: str) -> bool:
    low = message.lower()
    return any(
        token in low
        for token in ("access is denied", "拒绝访问", "0x80070005", "requires elevation", "elevation")
    )


def _run_schtasks(runner, cmd: list[str]) -> tuple[int, str]:
    res = runner(cmd)
    rc = int(getattr(res, "returncode", 1))
    text = (_decode(getattr(res, "stdout", b"")) + "\n" + _decode(getattr(res, "stderr", b""))).strip()
    return rc, text


def _non_windows(platform: str) -> int | None:
    if platform == "nt":
        return None
    print(
        "service-task: scheduled tasks are Windows-only; on Linux use the systemd unit "
        "and on macOS the launchd plist from README (Service mode).",
        file=sys.stderr,
    )
    return EXIT_USAGE


def _access_denied_help(mode: str) -> str:
    return (
        "service-task: registration was refused (access denied).\n"
        + (
            "  --mode boot requires an elevated (Administrator) PowerShell / CMD: "
            "open 'Terminal (Admin)' and run the same command again.\n"
            "  Without elevation use --mode logon (runs at user logon, no admin needed)."
            if mode == "boot"
            else "  open an elevated PowerShell / CMD and run the same command again."
        )
    )


# --------------------------------------------------------------------------- #
# install / uninstall / status
# --------------------------------------------------------------------------- #
def resolve_common(args: argparse.Namespace) -> dict:
    plugin_root = Path(args.plugin_root).expanduser() if args.plugin_root else ROOT
    plugin_root = plugin_root.resolve()
    state_dir = Path(args.state_dir).expanduser() if args.state_dir else default_state_dir()
    state_dir = state_dir.resolve()
    port = int(args.port) if args.port is not None else default_port()
    python = str(args.python) if args.python else sys.executable
    agent_root = str(Path(args.hermes_agent_root).expanduser().resolve()) if args.hermes_agent_root else None
    return {
        "task_name": args.task_name,
        "plugin_root": plugin_root,
        "state_dir": state_dir,
        "port": port,
        "python": python,
        "script": str(Path(__file__).resolve()),
        "agent_root": agent_root,
        "tokenizer_branch": getattr(args, "tokenizer_branch", None),
        "user": getattr(args, "user", None) or default_user(),
    }


def _check_plugin_root(plugin_root: Path) -> str | None:
    missing = [d for d in ("service", "core", "vendor") if not (plugin_root / d).is_dir()]
    if missing:
        return (
            f"--plugin-root {plugin_root} is not a ledger plugin root "
            f"(missing: {', '.join(missing)}); pass the repo root or the deployed "
            "plugins/ledger directory (it must contain service/, core/ and vendor/)."
        )
    if not (plugin_root / "service" / "__init__.py").is_file():
        return f"--plugin-root {plugin_root} has no service/ package"
    return None


def _unique_backup_path(backup_dir: Path, task_name: str) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    base = f"{task_name}-{utc_stamp()}"
    candidate = backup_dir / f"{base}.xml"
    n = 1
    while candidate.exists():
        candidate = backup_dir / f"{base}-{n}.xml"
        n += 1
    return candidate


def cmd_install(args: argparse.Namespace, runner=default_runner, platform: str | None = None) -> int:
    bad = _non_windows(PLATFORM if platform is None else platform)
    if bad is not None:
        return bad
    c = resolve_common(args)
    if c["tokenizer_branch"] is None:
        c["tokenizer_branch"] = args.tokenizer_branch or None
    if c["tokenizer_branch"] is None:
        env_branch = os.environ.get("LEDGER_TOKENIZER_BRANCH", "").strip().lower()
        if env_branch in ("bigram", "jieba"):
            c["tokenizer_branch"] = env_branch
    if not (1 <= c["port"] <= 65535):
        print("service-task: --port must be between 1 and 65535 for an installed task", file=sys.stderr)
        return EXIT_USAGE
    if not Path(c["python"]).is_absolute():
        print(f"service-task: --python must be an absolute path: {c['python']!r}", file=sys.stderr)
        return EXIT_USAGE
    problem = _check_plugin_root(c["plugin_root"])
    if problem:
        print(f"service-task: {problem}", file=sys.stderr)
        return EXIT_USAGE
    try:
        xml_text = build_task_xml(
            task_name=c["task_name"],
            python=c["python"],
            script=c["script"],
            plugin_root=str(c["plugin_root"]),
            state_dir=str(c["state_dir"]),
            port=c["port"],
            mode=args.mode,
            user=c["user"],
            restart_count=args.restart_count,
            restart_interval=args.restart_interval,
            tokenizer_branch=c["tokenizer_branch"],
            hermes_agent_root=c["agent_root"],
        )
    except ValueError as exc:
        print(f"service-task: {exc}", file=sys.stderr)
        return EXIT_USAGE

    # 1) read-only probe: would this replace an existing task of the same name?
    q_res = runner(["schtasks", "/Query", "/TN", c["task_name"], "/XML"])
    q_rc = int(getattr(q_res, "returncode", 1))
    q_raw = _decode(getattr(q_res, "stdout", b"")).rstrip("\r\n")
    existed = q_rc == 0 and "<Task" in q_raw

    # 2) --dry-run: print the XML, write nothing, create nothing, no backup export
    if args.dry_run:
        if existed and not args.backup_dir:
            print(
                f"service-task: note: a task named {c['task_name']!r} already exists; "
                "a real install would require --backup-dir (exit 2)",
                file=sys.stderr,
            )
        elif existed and args.backup_dir:
            print(
                f"service-task: note: existing task XML would be backed up to "
                f"{Path(args.backup_dir).expanduser().resolve()}",
                file=sys.stderr,
            )
        print(xml_text)
        print(
            f"# dry-run: would run: schtasks /Create /TN {c['task_name']} /XML <temp.xml> /F",
            file=sys.stderr,
        )
        return EXIT_OK

    # 3) real install: an existing task must be exported first (never overwrite a backup)
    backup_path: Path | None = None
    if existed:
        if not args.backup_dir:
            print(
                f"service-task: a task named {c['task_name']!r} already exists; "
                "pass --backup-dir <dir> so it is exported before being replaced "
                "(no change was made).",
                file=sys.stderr,
            )
            return EXIT_USAGE
        backup_path = _unique_backup_path(Path(args.backup_dir).expanduser().resolve(), c["task_name"])
        backup_path.write_text(q_raw, encoding="utf-8")
        print(f"service-task: backed up existing task to {backup_path}")

    fd, tmp_name = tempfile.mkstemp(prefix=f"{c['task_name']}-", suffix=".xml")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(xml_text.encode("utf-16"))  # Task Scheduler wants UTF-16 with BOM
        rc, out = _run_schtasks(runner, ["schtasks", "/Create", "/TN", c["task_name"], "/XML", str(tmp), "/F"])
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    if rc != 0:
        if _is_access_denied(out):
            print(_access_denied_help(args.mode), file=sys.stderr)
            return EXIT_NOT_ADMIN
        print(f"service-task: schtasks /Create failed (rc={rc}): {out}", file=sys.stderr)
        return EXIT_FAIL
    print(f"service-task: installed task {c['task_name']!r} (mode={args.mode}, port={c['port']})")
    print(f"  supervisor log : {c['state_dir'] / SUPERVISOR_LOG_NAME}")
    print(f"  status         : python {c['script']} status --state-dir \"{c['state_dir']}\" --task-name {c['task_name']}")
    print(f"  uninstall      : python {c['script']} uninstall --task-name {c['task_name']}")
    print(
        "  stop cleanly   : python -m service stop --state-dir "
        f"\"{c['state_dir']}\"   (rc=0 => the supervisor exits and does not restart)"
    )
    return EXIT_OK


def cmd_uninstall(args: argparse.Namespace, runner=default_runner, platform: str | None = None) -> int:
    bad = _non_windows(PLATFORM if platform is None else platform)
    if bad is not None:
        return bad
    name = args.task_name
    rc, out = _run_schtasks(runner, ["schtasks", "/Delete", "/TN", name, "/F"])
    if rc == 0:
        print(f"service-task: removed task {name!r}")
        return EXIT_OK
    q_rc, _q_out = _run_schtasks(runner, ["schtasks", "/Query", "/TN", name, "/XML"])
    if q_rc != 0:
        print(f"service-task: task {name!r} is not installed")
        return EXIT_OK
    if _is_access_denied(out):
        print(_access_denied_help("logon"), file=sys.stderr)
        return EXIT_NOT_ADMIN
    print(f"service-task: schtasks /Delete failed (rc={rc}): {out}", file=sys.stderr)
    return EXIT_FAIL


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return int(code.value) == 259
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def read_health(port: int, *, timeout: float = 2.0) -> dict | None:
    """GET /v1/health (unauthenticated; never touches the bearer token)."""
    try:
        url = f"http://127.0.0.1:{int(port)}/v1/health"
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        result = payload.get("result") if isinstance(payload, dict) else None
        return result if isinstance(result, dict) else None
    except Exception:
        return None


def read_service_meta(state_dir: Path) -> dict | None:
    """Read service.json for status display WITHOUT the token."""
    sj = state_dir / "service.json"
    try:
        info = json.loads(sj.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    pid = int(info.get("pid") or 0)
    return {
        "port": int(info.get("port") or 0),
        "pid": pid,
        "pid_alive": _pid_alive(pid),
        "started_at": info.get("started_at"),
        "server_version": info.get("server_version"),
        "protocol": info.get("protocol"),
    }


def cmd_status(
    args: argparse.Namespace,
    runner=default_runner,
    platform: str | None = None,
    health_reader=read_health,
) -> int:
    bad = _non_windows(PLATFORM if platform is None else platform)
    if bad is not None:
        return bad
    c = resolve_common(args)
    q_rc, q_out = _run_schtasks(runner, ["schtasks", "/Query", "/TN", c["task_name"], "/XML"])
    installed = q_rc == 0 and "<Task" in q_out
    mode = parse_task_mode(q_out) if installed else None
    meta = read_service_meta(c["state_dir"])
    health = None
    if meta and meta["port"]:
        health = health_reader(meta["port"])
    log_path = c["state_dir"] / SUPERVISOR_LOG_NAME
    tail: list[str] = []
    if log_path.is_file():
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
        except OSError:
            tail = []
    payload = {
        "task_name": c["task_name"],
        "installed": installed,
        "mode": mode,
        "state_dir": str(c["state_dir"]),
        "service": meta,
        "health": (
            {
                "ok": bool(health.get("ok")),
                "pid": health.get("pid"),
                "tokenizer_branch": health.get("tokenizer_branch"),
                "started_at": health.get("started_at"),
            }
            if isinstance(health, dict)
            else None
        ),
        "supervisor_log": str(log_path) if log_path.is_file() else None,
        "supervisor_log_tail": tail,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"task {c['task_name']!r}: {'installed' if installed else 'not installed'}"
              + (f" (mode={mode})" if mode else ""))
        if meta:
            print(
                f"service: pid {meta['pid']} alive={meta['pid_alive']} port {meta['port']} "
                f"started_at {meta['started_at']}"
            )
        else:
            print(f"service: no service.json under {c['state_dir']}")
        if isinstance(health, dict):
            print(
                f"health : ok={health.get('ok')} pid={health.get('pid')} "
                f"tokenizer_branch={health.get('tokenizer_branch')}"
            )
        if tail:
            print("supervisor log (last lines):")
            for line in tail:
                print(f"  {line}")
    return EXIT_OK if installed else EXIT_FAIL


# --------------------------------------------------------------------------- #
# supervise
# --------------------------------------------------------------------------- #
def build_child_env(
    base_env: dict[str, str],
    *,
    plugin_root: Path,
    agent_root: Path | None = None,
    tokenizer_branch: str | None = None,
) -> dict[str, str]:
    """Child env: ``vendor`` FIRST on PYTHONPATH so ``import jieba`` is vendored."""
    env = dict(base_env)
    paths = [str(plugin_root / "vendor"), str(plugin_root)]
    if agent_root:
        paths.append(str(agent_root))
    existing = env.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    if tokenizer_branch:
        env["LEDGER_TOKENIZER_BRANCH"] = tokenizer_branch
    return env


def _log(log_path: Path, message: str) -> None:
    line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] {message}"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def check_jieba_path(python: str, plugin_root: Path, env: dict[str, str], runner) -> tuple[bool, str]:
    """Resolve ``jieba`` in the child interpreter and require it under vendor/jieba."""
    probe = "import jieba, os, sys; sys.stdout.write(os.path.abspath(jieba.__file__))"
    try:
        res = runner([python, "-c", probe], env=env, cwd=str(plugin_root))
    except Exception as exc:  # pragma: no cover - defensive
        return False, f"jieba probe failed to start: {exc}"
    rc = int(getattr(res, "returncode", 1))
    out = _decode(getattr(res, "stdout", b"")).strip().splitlines()
    path_text = out[-1].strip() if out else ""
    err = _decode(getattr(res, "stderr", b"")).strip()
    vendor_dir = (plugin_root / "vendor" / "jieba").resolve()
    if rc != 0 or not path_text:
        return False, f"jieba import failed (rc={rc}): {err[-400:]}"
    try:
        resolved = Path(path_text).resolve()
    except OSError:
        return False, f"jieba path is not resolvable: {path_text!r}"
    if not resolved.is_relative_to(vendor_dir):
        return False, (
            f"jieba resolved outside the plugin vendor dir: {resolved} "
            f"(expected under {vendor_dir}); check PYTHONPATH/--plugin-root"
        )
    return True, str(resolved)


def supervise(
    args: argparse.Namespace,
    runner=default_runner,
    sleeper=time.sleep,
    platform: str | None = None,
) -> int:
    """Outer supervision loop around ``python -m service run``.

    rc == 0  -> clean stop (``python -m service stop``): return 0, do not restart.
    rc != 0  -> service killed / crashed: sleep ``--restart-delay`` then restart.
    """
    if (PLATFORM if platform is None else platform) != "nt":
        # The loop itself is portable; only the task integration is Windows-only.
        pass
    c = resolve_common(args)
    plugin_root: Path = c["plugin_root"]
    state_dir: Path = c["state_dir"]
    log_path = state_dir / SUPERVISOR_LOG_NAME
    problem = _check_plugin_root(plugin_root)
    if problem:
        print(f"service-task: {problem}", file=sys.stderr)
        return EXIT_USAGE
    env = build_child_env(
        os.environ,
        plugin_root=plugin_root,
        agent_root=Path(c["agent_root"]) if c["agent_root"] else None,
        tokenizer_branch=c["tokenizer_branch"],
    )
    _log(
        log_path,
        f"supervisor pid={os.getpid()} starting: port={c['port']} state_dir={state_dir} "
        f"plugin_root={plugin_root} branch={c['tokenizer_branch'] or 'default'} python={c['python']}",
    )
    if c["tokenizer_branch"] == "jieba":
        ok, detail = check_jieba_path(c["python"], plugin_root, env, runner)
        if not ok:
            _log(log_path, f"jieba self-check FAILED: {detail}")
            print(f"service-task: jieba self-check failed: {detail}", file=sys.stderr)
            return EXIT_JIEBA_PATH
        _log(log_path, f"jieba self-check ok: {detail}")
    cmd = [
        c["python"],
        "-m",
        "service",
        "run",
        "--port",
        str(int(c["port"])),
        "--state-dir",
        str(state_dir),
    ]
    delay = max(0.0, float(args.restart_delay))
    max_restarts = int(getattr(args, "max_restarts", 0) or 0)
    attempts = 0
    try:
        while True:
            attempts += 1
            _log(log_path, f"starting service (attempt {attempts}): {' '.join(cmd)}")
            res = runner(cmd, env=env, cwd=str(plugin_root), log_path=log_path)
            rc = int(getattr(res, "returncode", 1))
            if rc == 0:
                _log(log_path, "service exited rc=0 (clean stop); supervisor exiting")
                return EXIT_OK
            _log(log_path, f"service exited rc={rc}; restarting in {delay:.1f}s")
            if max_restarts and attempts > max_restarts:
                _log(log_path, f"giving up after {attempts} attempts (max_restarts={max_restarts})")
                return EXIT_FAIL
            sleeper(delay)
    except KeyboardInterrupt:
        _log(log_path, "supervisor interrupted (KeyboardInterrupt); exiting")
        return 130


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--task-name", default=DEFAULT_TASK_NAME, help=f"scheduled task name (default {DEFAULT_TASK_NAME})")
    p.add_argument("--state-dir", default=None,
                   help="service state dir (default HERMES_MEMORY_HOME or <LOCALAPPDATA>/hermes-memory)")
    p.add_argument("--port", type=int, default=None,
                   help=f"loopback port (default {DEFAULT_PORT} / LEDGER_SERVICE_PORT)")
    p.add_argument("--python", default=sys.executable, help="interpreter that runs the service (default: this one)")
    p.add_argument("--plugin-root", default=None,
                   help="ledger plugin root containing service/, core/ and vendor/ (default: repo root)")
    p.add_argument("--hermes-agent-root", default=None,
                   help="optional Hermes agent dir appended to PYTHONPATH (needed when the service imports agent.*)")
    p.add_argument("--tokenizer-branch", choices=["bigram", "jieba"], default=None,
                   help="sets LEDGER_TOKENIZER_BRANCH for the service (default: inherit env / service default bigram)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="service_task",
        description="Install/start/server-supervise the ledger loopback service (Windows task + supervisor).",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_install = sub.add_parser("install", help="register the startup task (logon by default; --mode boot needs admin)")
    _add_common(p_install)
    p_install.add_argument("--mode", choices=["logon", "boot"], default="logon",
                           help="logon: LogonTrigger + InteractiveToken (no admin); "
                                "boot: BootTrigger+LogonTrigger + S4U (admin required)")
    p_install.add_argument("--user", default=None, help="account name for triggers/principal (default: current user)")
    p_install.add_argument("--restart-count", type=int, default=DEFAULT_RESTART_COUNT,
                           help=f"task RestartOnFailure count (default {DEFAULT_RESTART_COUNT})")
    p_install.add_argument("--restart-interval", default=DEFAULT_RESTART_INTERVAL,
                           help=f"task RestartOnFailure interval, ISO 8601 like PT1M (default {DEFAULT_RESTART_INTERVAL})")
    p_install.add_argument("--backup-dir", default=None,
                           help="required when a task with the same name exists: export its XML there first")
    p_install.add_argument("--dry-run", action="store_true", help="print the XML and exit without calling schtasks")

    p_un = sub.add_parser("uninstall", help="delete the task")
    p_un.add_argument("--task-name", default=DEFAULT_TASK_NAME)

    p_st = sub.add_parser("status", help="show task installation, service.json meta (no token), health and log tail")
    _add_common(p_st)
    p_st.add_argument("--json", action="store_true")

    p_sv = sub.add_parser("supervise", help="run the service supervisor loop (rc=0 stops; non-zero restarts)")
    _add_common(p_sv)
    p_sv.add_argument("--restart-delay", type=float, default=DEFAULT_RESTART_DELAY,
                      help=f"seconds to wait before restarting a dead service (default {DEFAULT_RESTART_DELAY})")
    p_sv.add_argument("--max-restarts", type=int, default=0, help="0 = unlimited restarts (default)")
    return parser


def main(argv: list[str] | None = None, runner=default_runner, sleeper=time.sleep) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "--supervise":
        raw[0] = "supervise"
    args = build_parser().parse_args(raw)
    if args.action == "install":
        return cmd_install(args, runner=runner)
    if args.action == "uninstall":
        return cmd_uninstall(args, runner=runner)
    if args.action == "status":
        return cmd_status(args, runner=runner)
    if args.action == "supervise":
        return supervise(args, runner=runner, sleeper=sleeper)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
