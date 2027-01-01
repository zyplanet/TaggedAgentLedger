"""Tests for tools/service_task.py (public service autostart + supervisor).

Isolation rules: every test that touches a service uses a temporary --state-dir,
a private HERMES_MEMORY_DB and an ephemeral/free port; nothing here registers a
real scheduled task (the schtasks boundary is an injected fake runner) and the
production service/task is never touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "service_task.py"
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
AGENT_DIR = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "hermes-agent"))
)

_spec = importlib.util.spec_from_file_location("service_task_under_test", TOOL)
st = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(st)


# --------------------------------------------------------------------------- #
# fakes
# --------------------------------------------------------------------------- #
class _Result:
    def __init__(self, returncode: int = 0, stdout: bytes | str = b"", stderr: bytes | str = b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """Records every call and answers with a caller-supplied handler."""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), dict(kwargs)))
        return self.handler(list(cmd), **kwargs)

    def commands(self) -> list[list[str]]:
        return [c for c, _ in self.calls]


def _base_install_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "install",
        "--task-name", "Svc_Test",
        "--state-dir", str(tmp_path / "state"),
        "--port", "19999",
        "--python", sys.executable,
        "--plugin-root", str(ROOT),
        "--user", "PC\\alice",
        *extra,
    ]


def _existing_task_out(resp):
    return resp


# --------------------------------------------------------------------------- #
# XML generation
# --------------------------------------------------------------------------- #
def test_build_task_xml_logon_mode():
    xml = st.build_task_xml(
        task_name="TAL_Ledger_Service",
        python=r"C:\Program Files\Python 3\python.exe",
        script=r"C:\Tools dir\tal\service_task.py",
        plugin_root=r"C:\Users\a b\tal-root",
        state_dir=r"C:\Users\a b\state",
        port=18765,
        mode="logon",
        user="PC\\alice",
        tokenizer_branch="jieba",
    )
    assert xml.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    root = ElementTree.fromstring(xml)
    assert root.tag == "{http://schemas.microsoft.com/windows/2004/02/mit/task}Task"
    assert root.get("version") == "1.3"

    principal = root.find("t:Principals/t:Principal", NS)
    assert principal.findtext("t:UserId", namespaces=NS) == "PC\\alice"
    assert principal.findtext("t:LogonType", namespaces=NS) == "InteractiveToken"
    assert principal.findtext("t:RunLevel", namespaces=NS) == "LeastPrivilege"

    triggers = root.find("t:Triggers", NS)
    assert [c.tag.split("}")[1] for c in triggers] == ["LogonTrigger"]
    lt = triggers.find("t:LogonTrigger", NS)
    assert lt.findtext("t:Delay", namespaces=NS) == "PT15S"
    assert lt.findtext("t:UserId", namespaces=NS) == "PC\\alice"

    s = root.find("t:Settings", NS)
    assert s.findtext("t:ExecutionTimeLimit", namespaces=NS) == "PT0S"
    assert s.findtext("t:MultipleInstancesPolicy", namespaces=NS) == "IgnoreNew"
    assert s.findtext("t:StartWhenAvailable", namespaces=NS) == "true"
    assert s.findtext("t:DisallowStartIfOnBatteries", namespaces=NS) == "false"
    assert s.findtext("t:StopIfGoingOnBatteries", namespaces=NS) == "false"
    rof = s.find("t:RestartOnFailure", NS)
    assert rof.findtext("t:Count", namespaces=NS) == "999"
    assert rof.findtext("t:Interval", namespaces=NS) == "PT1M"

    exe = root.find("t:Actions/t:Exec", NS)
    assert exe.findtext("t:Command", namespaces=NS) == r"C:\Program Files\Python 3\python.exe"
    assert exe.findtext("t:WorkingDirectory", namespaces=NS) == r"C:\Users\a b\tal-root"
    args = exe.findtext("t:Arguments", namespaces=NS)
    assert args.startswith('"C:\\Tools dir\\tal\\service_task.py" supervise')
    assert '--plugin-root "C:\\Users\\a b\\tal-root"' in args
    assert '--state-dir "C:\\Users\\a b\\state"' in args
    assert "--port 18765" in args
    assert "--restart-delay 3.0" in args
    assert "--tokenizer-branch jieba" in args


def test_build_task_xml_boot_mode_and_overrides():
    xml = st.build_task_xml(
        task_name="Svc",
        python=r"C:\Py\python.exe",
        script=r"C:\Tal\service_task.py",
        plugin_root=r"C:\Tal",
        state_dir=r"C:\Tal\state",
        port=19999,
        mode="boot",
        user="PC\\alice",
        restart_count=42,
        restart_interval="PT2M",
        hermes_agent_root=r"C:\Hermes\hermes-agent",
    )
    root = ElementTree.fromstring(xml)
    principal = root.find("t:Principals/t:Principal", NS)
    assert principal.findtext("t:LogonType", namespaces=NS) == "S4U"
    assert principal.findtext("t:RunLevel", namespaces=NS) == "LeastPrivilege"
    assert principal.findtext("t:UserId", namespaces=NS) == "PC\\alice"
    triggers = root.find("t:Triggers", NS)
    assert [c.tag.split("}")[1] for c in triggers] == ["BootTrigger", "LogonTrigger"]
    assert triggers.findtext("t:BootTrigger/t:Delay", namespaces=NS) == "PT10S"
    assert triggers.findtext("t:LogonTrigger/t:Delay", namespaces=NS) == "PT15S"
    assert triggers.findtext("t:LogonTrigger/t:UserId", namespaces=NS) == "PC\\alice"
    rof = root.find("t:Settings/t:RestartOnFailure", NS)
    assert rof.findtext("t:Count", namespaces=NS) == "42"
    assert rof.findtext("t:Interval", namespaces=NS) == "PT2M"
    args = root.findtext("t:Actions/t:Exec/t:Arguments", namespaces=NS)
    assert "--hermes-agent-root C:\\Hermes\\hermes-agent" in args
    assert "--tokenizer-branch" not in args  # not passed -> service default


def test_build_task_xml_escapes_and_roundtrips_special_chars():
    plugin_root = r"C:\A & B\plugins\ledger <x>"
    state_dir = r"D:\State & Co\mem"
    xml = st.build_task_xml(
        task_name="Svc & Co",
        python=r"C:\Py\python.exe",
        script=r"C:\A & B\tools\service_task.py",
        plugin_root=plugin_root,
        state_dir=state_dir,
        port=18766,
        user="DOM\\o'brien & sons",  # escape() leaves ' alone; & must be escaped
    )
    assert "A & B" not in xml  # raw ampersands never appear
    assert "&amp;" in xml
    root = ElementTree.fromstring(xml)  # still well-formed
    exe = root.find("t:Actions/t:Exec", NS)
    assert exe.findtext("t:WorkingDirectory", namespaces=NS) == plugin_root
    args = exe.findtext("t:Arguments", namespaces=NS)
    assert f'--plugin-root "{plugin_root}"' in args
    assert f'--state-dir "{state_dir}"' in args
    assert root.findtext("t:Principals/t:Principal/t:UserId", namespaces=NS) == "DOM\\o'brien & sons"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"port": 0},
        {"port": 70000},
        {"restart_interval": "1m"},
        {"restart_interval": "PT"},
        {"restart_count": -1},
        {"mode": "cron"},
    ],
)
def test_build_task_xml_rejects_bad_values(kwargs):
    base = dict(
        task_name="Svc",
        python=r"C:\Py\python.exe",
        script=r"C:\Tal\service_task.py",
        plugin_root=r"C:\Tal",
        state_dir=r"C:\Tal\state",
        port=18765,
        user="PC\\alice",
    )
    base.update(kwargs)
    with pytest.raises(ValueError):
        st.build_task_xml(**base)


def test_quote_arg_rules():
    assert st._quote_arg("plain") == "plain"
    assert st._quote_arg(r"C:\A B\c") == r'"C:\A B\c"'
    assert st._quote_arg("") == '""'
    with pytest.raises(ValueError):
        st._quote_arg('a"b')
    with pytest.raises(ValueError):
        st._quote_arg("line\nbreak")


def test_parse_task_mode():
    assert st.parse_task_mode('<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                              "<Principals><Principal><LogonType>S4U</LogonType></Principal></Principals></Task>") == "boot"
    assert st.parse_task_mode('<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                              "<Principals><Principal><LogonType>InteractiveToken</LogonType></Principal></Principals></Task>") == "logon"
    assert st.parse_task_mode("not xml") == "unknown"


# --------------------------------------------------------------------------- #
# install / uninstall / status with an injected runner
# --------------------------------------------------------------------------- #
EXISTING_XML = '<?xml version="1.0" encoding="UTF-16"?>\n<Task version="1.3"><Old>keep me</Old></Task>'


def test_install_existing_task_without_backup_dir_refuses(tmp_path, capsys):
    def handler(cmd, **_kw):
        if cmd[:2] == ["schtasks", "/Query"]:
            return _Result(0, EXISTING_XML)
        raise AssertionError(f"unexpected call: {cmd}")

    runner = FakeRunner(handler)
    rc = st.main(_base_install_args(tmp_path), runner=runner)
    out, err = capsys.readouterr()
    assert rc == 2
    assert "--backup-dir" in err
    assert not any("/Create" in c for c in runner.commands())
    assert not any("/Delete" in c for c in runner.commands())
    assert list(tmp_path.rglob("Svc_Test-*.xml")) == []  # refused path writes nothing


def test_install_backs_up_existing_task_and_never_overwrites_backup(tmp_path, capsys):
    created_xml: list[str] = []

    def handler(cmd, **_kw):
        if cmd[:2] == ["schtasks", "/Query"]:
            return _Result(0, EXISTING_XML)
        if cmd[:2] == ["schtasks", "/Create"]:
            xml_path = Path(cmd[cmd.index("/XML") + 1])
            assert xml_path.is_file(), "XML file must exist while schtasks imports it"
            created_xml.append(xml_path.read_bytes().decode("utf-16"))
            return _Result(0, "SUCCESS")
        raise AssertionError(f"unexpected call: {cmd}")

    backup_dir = tmp_path / "backups"
    runner = FakeRunner(handler)
    rc1 = st.main(_base_install_args(tmp_path, "--backup-dir", str(backup_dir)), runner=runner)
    assert rc1 == 0
    first_backups = sorted(backup_dir.glob("Svc_Test-*.xml"))
    assert len(first_backups) == 1
    assert first_backups[0].read_text(encoding="utf-8") == EXISTING_XML
    first_bytes = first_backups[0].read_bytes()

    rc2 = st.main(_base_install_args(tmp_path, "--backup-dir", str(backup_dir)), runner=runner)
    assert rc2 == 0
    second_backups = sorted(backup_dir.glob("Svc_Test-*.xml"))
    assert len(second_backups) == 2, "an existing backup file must never be overwritten"
    assert first_backups[0].read_bytes() == first_bytes
    assert len(created_xml) == 2
    for xml in created_xml:
        assert xml.startswith('<?xml version="1.0" encoding="UTF-16"?>')
        root = ElementTree.fromstring(xml)
        assert root.findtext("t:Actions/t:Exec/t:Command", namespaces=NS) == sys.executable
        assert root.findtext("t:Settings/t:ExecutionTimeLimit", namespaces=NS) == "PT0S"
    out, _err = capsys.readouterr()
    assert "backed up existing task to" in out
    assert "stop cleanly" in out


def test_install_first_time_without_backup_dir_ok(tmp_path):
    calls: list[list[str]] = []

    def handler(cmd, **_kw):
        calls.append(list(cmd))
        if cmd[:2] == ["schtasks", "/Query"]:
            return _Result(1, "", "ERROR: The system cannot find the task")
        if cmd[:2] == ["schtasks", "/Create"]:
            assert "/F" in cmd
            return _Result(0, "SUCCESS")
        raise AssertionError(f"unexpected call: {cmd}")

    rc = st.main(_base_install_args(tmp_path, "--mode", "boot"), runner=FakeRunner(handler))
    assert rc == 0
    create = [c for c in calls if c[:2] == ["schtasks", "/Create"]]
    assert len(create) == 1
    assert create[0][create[0].index("/TN") + 1] == "Svc_Test"


@pytest.mark.parametrize(
    "message",
    [b"ERROR: Access is denied.\r\n", "错误: 拒绝访问。".encode("gbk"), b"HRESULT: 0x80070005"],
)
def test_install_permission_failure_maps_to_guidance(tmp_path, capsys, message):
    def handler(cmd, **_kw):
        if cmd[:2] == ["schtasks", "/Query"]:
            return _Result(1, "", "not found")
        if cmd[:2] == ["schtasks", "/Create"]:
            return _Result(1, b"", message)
        raise AssertionError(cmd)

    rc = st.main(_base_install_args(tmp_path, "--mode", "boot"), runner=FakeRunner(handler))
    _out, err = capsys.readouterr()
    assert rc == st.EXIT_NOT_ADMIN
    assert "access denied" in err.lower()
    assert "Administrator" in err or "elevated" in err
    assert "--mode logon" in err


def test_install_rejects_bad_inputs(tmp_path, capsys):
    not_plugin = tmp_path / "empty-root"
    not_plugin.mkdir()
    query_calls = FakeRunner(lambda cmd, **_kw: _Result(1, "", "not found"))
    rc = st.main(
        ["install", "--state-dir", str(tmp_path / "s"), "--port", "19999",
         "--plugin-root", str(not_plugin), "--python", sys.executable],
        runner=query_calls,
    )
    assert rc == 2
    assert "not a ledger plugin root" in capsys.readouterr().err
    assert query_calls.calls == []  # validated before any schtasks call

    rc = st.main(_base_install_args(tmp_path)[:1] + _base_install_args(tmp_path)[1:] + ["--port", "0"],
                 runner=query_calls)
    assert rc == 2

    bad_python = _base_install_args(tmp_path)
    bad_python[bad_python.index("--python") + 1] = "python"
    rc = st.main(bad_python, runner=query_calls)
    assert rc == 2
    assert "absolute" in capsys.readouterr().err
    assert query_calls.calls == []

    rc = st.main(_base_install_args(tmp_path, "--restart-interval", "1m"), runner=query_calls)
    assert rc == 2
    assert query_calls.calls == []


def test_install_non_windows_uses_native_guidance(tmp_path, capsys):
    rc = st.cmd_install(
        st.build_parser().parse_args(_base_install_args(tmp_path)),
        runner=FakeRunner(lambda *a, **k: pytest.fail("runner must not be called")),
        platform="posix",
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "systemd" in err and "launchd" in err


def test_install_dry_run_prints_xml_without_create(tmp_path, capsys):
    runner = FakeRunner(lambda cmd, **_kw: _Result(1, "", "not found")
                        if cmd[:2] == ["schtasks", "/Query"] else pytest.fail(f"unexpected {cmd}"))
    rc = st.main(_base_install_args(tmp_path, "--dry-run"), runner=runner)
    out = capsys.readouterr().out
    assert rc == 0
    assert "<Task version=\"1.3\"" in out
    assert "--port 19999" in out
    assert all(c[:2] != ["schtasks", "/Create"] for c in runner.commands())
    assert not (tmp_path / "state").exists()


def test_install_dry_run_existing_task_no_backup_dir_touches_nothing(tmp_path, capsys):
    """--dry-run with an existing task and no --backup-dir: rc 0, XML printed, zero writes."""
    runner = FakeRunner(lambda cmd, **_kw: _Result(0, EXISTING_XML)
                        if cmd[:2] == ["schtasks", "/Query"] else pytest.fail(f"unexpected {cmd}"))
    rc = st.main(_base_install_args(tmp_path, "--dry-run"), runner=runner)
    out, err = capsys.readouterr()
    assert rc == 0
    assert '<Task version="1.3"' in out
    assert "--backup-dir" in err and "would require" in err
    assert all(c[:2] != ["schtasks", "/Create"] for c in runner.commands())
    assert not (tmp_path / "state").exists()
    assert list(tmp_path.rglob("Svc_Test-*.xml")) == []


def test_install_dry_run_existing_task_with_backup_dir_writes_no_backup(tmp_path, capsys):
    """--dry-run with --backup-dir: note on stderr, but the backup dir is not written to."""
    backup_dir = tmp_path / "backups"
    runner = FakeRunner(lambda cmd, **_kw: _Result(0, EXISTING_XML)
                        if cmd[:2] == ["schtasks", "/Query"] else pytest.fail(f"unexpected {cmd}"))
    rc = st.main(_base_install_args(tmp_path, "--dry-run", "--backup-dir", str(backup_dir)), runner=runner)
    out, err = capsys.readouterr()
    assert rc == 0
    assert '<Task version="1.3"' in out
    assert "would be backed up to" in err
    assert all(c[:2] != ["schtasks", "/Create"] for c in runner.commands())
    assert not backup_dir.exists() or list(backup_dir.glob("*")) == []


def test_uninstall_success_not_installed_and_failure(tmp_path, capsys):
    ok_runner = FakeRunner(lambda cmd, **_kw: _Result(0, "SUCCESS"))
    assert st.main(["uninstall", "--task-name", "Svc_Test"], runner=ok_runner) == 0
    assert ok_runner.commands() == [["schtasks", "/Delete", "/TN", "Svc_Test", "/F"]]
    assert "removed task" in capsys.readouterr().out

    absent = FakeRunner(lambda cmd, **_kw: _Result(1, "", "not found"))
    assert st.main(["uninstall", "--task-name", "Svc_Test"], runner=absent) == 0
    assert "not installed" in capsys.readouterr().out

    def denied(cmd, **_kw):
        if cmd[:2] == ["schtasks", "/Delete"]:
            return _Result(1, "", "ERROR: Access is denied.")
        return _Result(0, EXISTING_XML)

    assert st.main(["uninstall", "--task-name", "Svc_Test"], runner=FakeRunner(denied)) == st.EXIT_NOT_ADMIN
    assert "access denied" in capsys.readouterr().err.lower()

    def broken(cmd, **_kw):
        if cmd[:2] == ["schtasks", "/Delete"]:
            return _Result(1, "", "some other failure")
        return _Result(0, EXISTING_XML)

    assert st.main(["uninstall", "--task-name", "Svc_Test"], runner=FakeRunner(broken)) == st.EXIT_FAIL
    capsys.readouterr()


def test_status_json_reports_without_leaking_token(tmp_path, capsys):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "service.json").write_text(
        json.dumps({
            "protocol": 1, "pid": 424242, "port": 19999, "token": "SECRET_TOKEN_ABC123",
            "started_at": "2027-01-01T11:09:27+00:00", "server_version": "0.1.0-skeleton",
        }),
        encoding="utf-8",
    )
    (state_dir / "service-supervisor.log").write_text(
        "[2027-01-01T00:00:00Z] supervisor pid=1 starting\n"
        "[2027-01-01T00:00:01Z] service exited rc=1; restarting in 3.0s\n",
        encoding="utf-8",
    )
    boot_xml = st.build_task_xml(
        task_name="Svc_Test", python=sys.executable, script=str(TOOL),
        plugin_root=str(ROOT), state_dir=str(state_dir), port=19999, mode="boot", user="PC\\alice",
    )
    runner = FakeRunner(lambda cmd, **_kw: _Result(0, boot_xml))
    # call cmd_status directly so the health reader is injectable
    args = st.build_parser().parse_args(
        ["status", "--task-name", "Svc_Test", "--state-dir", str(state_dir),
         "--plugin-root", str(ROOT), "--port", "19999", "--json"]
    )
    rc = st.cmd_status(
        args, runner=runner,
        health_reader=lambda port: {"ok": True, "pid": 424242, "tokenizer_branch": "jieba",
                                    "started_at": "2027-01-01T11:09:27+00:00"},
    )
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["task_name"] == "Svc_Test"
    assert payload["installed"] is True and payload["mode"] == "boot"
    assert payload["service"] == {
        "port": 19999, "pid": 424242, "pid_alive": False,
        "started_at": "2027-01-01T11:09:27+00:00", "server_version": "0.1.0-skeleton", "protocol": 1,
    }
    assert payload["health"]["ok"] is True and payload["health"]["tokenizer_branch"] == "jieba"
    assert len(payload["supervisor_log_tail"]) == 2
    assert "SECRET_TOKEN_ABC123" not in out

    absent = FakeRunner(lambda cmd, **_kw: _Result(1, "", "not found"))
    args2 = st.build_parser().parse_args(
        ["status", "--task-name", "Svc_Test", "--state-dir", str(tmp_path / "nostate"), "--json"]
    )
    rc2 = st.cmd_status(args2, runner=absent, health_reader=lambda p: None)
    payload2 = json.loads(capsys.readouterr().out)
    assert rc2 == 1 and payload2["installed"] is False and payload2["service"] is None


def test_status_text_never_prints_token(tmp_path, capsys):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "service.json").write_text(
        json.dumps({"pid": 1, "port": 19999, "token": "SECRET_TOKEN_XYZ", "started_at": "t"}),
        encoding="utf-8",
    )
    xml = st.build_task_xml(
        task_name="Svc_Test", python=sys.executable, script=str(TOOL),
        plugin_root=str(ROOT), state_dir=str(state_dir), port=19999, user="PC\\alice",
    )
    args = st.build_parser().parse_args(
        ["status", "--task-name", "Svc_Test", "--state-dir", str(state_dir)]
    )
    rc = st.cmd_status(args, runner=FakeRunner(lambda cmd, **_kw: _Result(0, xml)),
                       health_reader=lambda p: None)
    out = capsys.readouterr().out
    assert rc == 0
    assert "installed (mode=logon)" in out
    assert "pid 1" in out
    assert "SECRET_TOKEN_XYZ" not in out


# --------------------------------------------------------------------------- #
# supervisor (mocked runner)
# --------------------------------------------------------------------------- #
def _supervise_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "supervise",
        "--state-dir", str(tmp_path / "state"),
        "--port", "19999",
        "--python", sys.executable,
        "--plugin-root", str(ROOT),
        *extra,
    ]


def _service_result(code: int):
    return _Result(code, b"ledger-service listening on 127.0.0.1:19999 pid=1\n")


def test_supervise_restarts_after_nonzero_and_exits_on_zero(tmp_path):
    codes = iter([1, 0])
    sleeps: list[float] = []

    def handler(cmd, **_kw):
        return _service_result(next(codes))

    runner = FakeRunner(handler)
    rc = st.main(_supervise_args(tmp_path, "--restart-delay", "0.25"),
                 runner=runner, sleeper=sleeps.append)
    assert rc == 0
    assert sleeps == [0.25]
    svc_calls = [(c, kw) for c, kw in runner.calls if "-m" in c]
    assert len(svc_calls) == 2
    cmd, kw = svc_calls[0]
    assert cmd[cmd.index("-m") + 1:] == ["service", "run", "--port", "19999",
                                         "--state-dir", str((tmp_path / "state").resolve())]
    assert kw["cwd"] == str(ROOT.resolve())
    assert kw["log_path"] == (tmp_path / "state" / "service-supervisor.log").resolve()
    py_path = kw["env"]["PYTHONPATH"].split(os.pathsep)
    assert py_path[0] == str(ROOT.resolve() / "vendor")
    assert py_path[1] == str(ROOT.resolve())
    log = (tmp_path / "state" / "service-supervisor.log").read_text(encoding="utf-8")
    assert "supervisor pid=" in log
    assert "service exited rc=1; restarting in 0.2s" in log
    assert "service exited rc=0 (clean stop); supervisor exiting" in log


def test_supervise_clean_exit_never_restarts(tmp_path):
    sleeps: list[float] = []
    runner = FakeRunner(lambda cmd, **_kw: _service_result(0))
    rc = st.main(_supervise_args(tmp_path), runner=runner, sleeper=sleeps.append)
    assert rc == 0
    assert sleeps == []
    assert len([c for c, _ in runner.calls if "-m" in c]) == 1


def test_supervise_jieba_self_check_ok_and_env(tmp_path):
    agent = tmp_path / "hermes-agent"
    agent.mkdir()
    vendor_init = ROOT / "vendor" / "jieba" / "__init__.py"
    assert vendor_init.is_file()
    calls: list[list[str]] = []

    def handler(cmd, **_kw):
        calls.append(list(cmd))
        if "-c" in cmd:  # jieba probe
            return _Result(0, str(vendor_init))
        return _service_result(0)

    runner = FakeRunner(handler)
    rc = st.main(_supervise_args(tmp_path, "--tokenizer-branch", "jieba",
                                 "--hermes-agent-root", str(agent)),
                 runner=runner, sleeper=lambda s: pytest.fail("must not sleep"))
    assert rc == 0
    assert "-c" in calls[0]  # probe runs before the service starts
    svc_cmd, svc_kw = [(c, kw) for c, kw in runner.calls if "-m" in c][0]
    env = svc_kw["env"]
    assert env["LEDGER_TOKENIZER_BRANCH"] == "jieba"
    py_path = env["PYTHONPATH"].split(os.pathsep)
    assert py_path[0] == str(ROOT.resolve() / "vendor")
    assert py_path[1] == str(ROOT.resolve())
    assert py_path[2] == str(agent.resolve())
    log = (tmp_path / "state" / "service-supervisor.log").read_text(encoding="utf-8")
    assert "jieba self-check ok" in log


@pytest.mark.parametrize(
    "probe",
    [
        _Result(0, r"D:\elsewhere\site-packages\jieba\__init__.py"),
        _Result(1, "", "ModuleNotFoundError: No module named 'jieba'"),
    ],
)
def test_supervise_jieba_outside_vendor_aborts(tmp_path, probe, capsys):
    runner = FakeRunner(lambda cmd, **_kw: probe if "-c" in cmd else pytest.fail("service must not start"))
    rc = st.main(_supervise_args(tmp_path, "--tokenizer-branch", "jieba"),
                 runner=runner, sleeper=lambda s: pytest.fail("must not sleep"))
    assert rc == st.EXIT_JIEBA_PATH
    assert "jieba self-check failed" in capsys.readouterr().err
    log = (tmp_path / "state" / "service-supervisor.log").read_text(encoding="utf-8")
    assert "jieba self-check FAILED" in log


def test_supervise_bigram_skips_jieba_probe(tmp_path):
    calls: list[list[str]] = []
    runner = FakeRunner(lambda cmd, **_kw: calls.append(list(cmd)) or _service_result(0))
    rc = st.main(_supervise_args(tmp_path), runner=runner, sleeper=lambda s: pytest.fail("no sleep"))
    assert rc == 0
    assert all("-c" not in c for c in calls)
    assert len(calls) == 1
    assert "LEDGER_TOKENIZER_BRANCH" not in runner.calls[0][1]["env"]


def test_supervise_max_restarts_gives_up(tmp_path):
    sleeps: list[float] = []
    runner = FakeRunner(lambda cmd, **_kw: _service_result(3))
    rc = st.main(_supervise_args(tmp_path, "--restart-delay", "0", "--max-restarts", "2"),
                 runner=runner, sleeper=sleeps.append)
    assert rc == 1
    assert len(runner.calls) == 3  # initial attempt + 2 restarts
    assert sleeps == [0.0, 0.0]


def test_supervise_ready_marker_flag_alias_and_log_never_has_token(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    (state / "service.json").write_text(
        json.dumps({"pid": 1, "port": 19999, "token": "SUPER_SECRET_TOKEN_999"}),
        encoding="utf-8",
    )
    runner = FakeRunner(lambda cmd, **_kw: _service_result(0))
    rc = st.main(["--supervise", "--state-dir", str(state), "--port", "19999",
                  "--plugin-root", str(ROOT), "--python", sys.executable],
                 runner=runner, sleeper=lambda s: None)
    assert rc == 0
    captured = capsys.readouterr()
    log = (state / "service-supervisor.log").read_text(encoding="utf-8")
    assert "SUPER_SECRET_TOKEN_999" not in log
    assert "SUPER_SECRET_TOKEN_999" not in captured.out
    assert "SUPER_SECRET_TOKEN_999" not in captured.err


# --------------------------------------------------------------------------- #
# real isolated subprocess run: kill service -> supervisor respawns;
# `python -m service stop` -> supervisor exits without restarting
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()
    return port


def _child_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HERMES_MEMORY_DB"] = str(tmp_path / "probe.db")
    env["HERMES_MEMORY_HOME"] = str(tmp_path / "svc")
    env["LEDGER_TOKENIZER_BRANCH"] = "bigram"
    for key in ("LEDGER_SERVICE_PORT", "LEDGER_SERVICE_JSON", "LEDGER_TRANSPORT"):
        env.pop(key, None)
    py_path = [str(ROOT)]
    if AGENT_DIR.is_dir():
        py_path.append(str(AGENT_DIR))
    if env.get("PYTHONPATH"):
        py_path.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_path)
    return env


def _read_service_json(sj: Path) -> dict | None:
    try:
        info = json.loads(sj.read_text(encoding="utf-8"))
        return info
    except Exception:
        return None


def _health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/health", timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("result") if isinstance(payload, dict) else None
    except Exception:
        return None


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=20)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def test_supervise_real_subprocess_respawn_and_clean_stop(tmp_path):
    svc_dir = tmp_path / "svc"
    port = _free_port()
    env = _child_env(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, str(TOOL), "supervise",
         "--python", sys.executable, "--plugin-root", str(ROOT),
         "--state-dir", str(svc_dir), "--port", str(port), "--restart-delay", "0.5"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    svc_pid = 0
    try:
        sj = svc_dir / "service.json"
        deadline = time.time() + 30
        health = None
        while time.time() < deadline:
            assert proc.poll() is None, f"supervisor died early: {proc.stderr.read()}"
            info = _read_service_json(sj)
            if info and info.get("pid"):
                health = _health(port)
                if health and health.get("pid") == info["pid"]:
                    break
            time.sleep(0.1)
        assert health and health.get("ok") is True, "service never became healthy"
        info = _read_service_json(sj)
        assert info and int(info["pid"]) != proc.pid
        svc_pid = int(info["pid"])
        token = str(info.get("token") or "")
        assert token, "service.json must carry a token (and we must never log it)"
        assert health.get("tokenizer_branch") == "bigram"

        # 1) hard-kill the service child only; the supervisor must respawn a new pid
        _kill_tree(svc_pid)
        deadline = time.time() + 30
        new_pid = 0
        new_health = None
        while time.time() < deadline:
            assert proc.poll() is None, f"supervisor exited after a kill: {proc.stderr.read()}"
            info = _read_service_json(sj)
            if info and int(info.get("pid") or 0) not in (0, svc_pid):
                new_health = _health(port)
                if new_health and new_health.get("pid") == info["pid"]:
                    new_pid = int(info["pid"])
                    break
            time.sleep(0.1)
        assert new_pid and new_pid != svc_pid, "supervisor did not respawn the killed service"
        assert new_health and new_health.get("ok") is True
        svc_pid = new_pid

        # 2) graceful stop -> service exits rc=0 -> supervisor exits without restarting
        stop = subprocess.run(
            [sys.executable, "-m", "service", "stop", "--state-dir", str(svc_dir)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=45,
        )
        assert stop.returncode == 0, stop.stdout + stop.stderr
        assert "stopped" in stop.stdout.lower()
        rc = proc.wait(timeout=30)
        assert rc == 0, f"supervisor must exit 0 after a clean stop, got {rc}: {proc.stderr.read()}"
        # no further restart happened
        assert not sj.exists()
        assert _health(port) is None

        log = (svc_dir / "service-supervisor.log").read_text(encoding="utf-8")
        assert "service exited rc=0 (clean stop); supervisor exiting" in log
        assert "restarting in" in log  # the killed child produced a non-zero exit line
        assert token not in log
    finally:
        if proc.poll() is None:
            _kill_tree(proc.pid)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        try:
            info = _read_service_json(svc_dir / "service.json")
            if info and int(info.get("pid") or 0) not in (0, proc.pid):
                _kill_tree(int(info["pid"]))
        except Exception:
            pass
