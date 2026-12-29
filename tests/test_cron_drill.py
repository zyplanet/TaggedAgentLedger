"""M3 cron drill: the archive script as a zero-model (no_agent) cron job.

Two things are checked in an isolated HERMES_HOME:
1. the archive script runs standalone (script form) against a fixture Hermes
   root: writes rows, writes the markdown report, prints a one-line summary,
   and is idempotent on a second run;
2. Hermes' own cron store accepts it as ``no_agent=True`` + ``script=...`` in
   the isolated home (registration only — no real cron store is touched).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_APPDATA = os.environ.get("LOCALAPPDATA") or str(Path.home())
HERMES_AGENT = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(_APPDATA) / "hermes" / "hermes-agent"))
)
SCRATCH_BASE = Path(
    os.environ.get(
        "HERMES_SCRATCH_BASE",
        str(Path(_APPDATA) / "hermes" / "cache" / "scratch"),
    )
)

sys.path.insert(0, str(ROOT / "plugin"))
import install as plugin_install  # noqa: E402


def _hermes_python() -> str | None:
    cand = os.environ.get("HERMES_PYTHON") or shutil.which("python")
    if not cand:
        return None
    probe_home = SCRATCH_BASE / f"_probe_home_{os.getpid()}"
    try:
        probe = subprocess.run(
            [cand, "-c", f"import sys; sys.path.insert(0, r'{HERMES_AGENT}'); import cron.jobs"],
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "HERMES_HOME": str(probe_home)},
        )
    finally:
        shutil.rmtree(probe_home, ignore_errors=True)
    return cand if probe.returncode == 0 else None


# yesterday UTC: archive() trims raw_turns older than 7 days after writing
ARCHIVE_DAY = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")


def _epoch(day: str, hour: int = 12) -> float:
    y, m, d = (int(x) for x in day.split("-"))
    return datetime(y, m, d, hour, tzinfo=UTC).timestamp()


def _fixture_root(tmp: Path) -> Path:
    root = tmp / "hermes-root"
    for rel, session, msgs in (
        ("profiles/dev/state.db", "sess-cron", ["cron 归档消息一", "cron 归档消息二"]),
        ("state.db", "sess-default", ["默认 profile 的消息"]),
    ):
        db = root / rel
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db))
        conn.executescript(
            "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT,"
            " profile_name TEXT, last_activity_at REAL, started_at REAL);"
            "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,"
            " role TEXT, content TEXT, timestamp REAL,"
            " _compressed_summary INTEGER DEFAULT 0, active INTEGER DEFAULT 1);"
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?,?,?,?,?,?)",
            (session, "C:/work/cron-proj", None, "dev" if "dev" in rel else "default",
             _epoch(ARCHIVE_DAY), _epoch(ARCHIVE_DAY)),
        )
        conn.executemany(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
            [(session, "user", text, _epoch(ARCHIVE_DAY)) for text in msgs],
        )
        conn.commit()
        conn.close()
    return root


class _Svc:
    def __init__(self, proc, sj):
        self.proc = proc
        self.sj = sj

    def stop(self):
        try:
            self.proc.terminate()
            self.proc.wait(timeout=20)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def _start_service(state_dir: Path, db: Path, env: dict) -> _Svc:
    """Contract 3 §3.1: the cron script is a thin client, so the tests start a
    real ledger service process on the same HERMES_MEMORY_DB and point the
    script at its service.json (LEDGER_SERVICE_JSON)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    senv = {**os.environ, "HERMES_MEMORY_DB": str(db)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "service", "run", "--port", "0", "--state-dir", str(state_dir)],
        cwd=str(ROOT), env=senv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    sj = state_dir / "service.json"
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"ledger service exited early rc={proc.returncode}")
        if sj.is_file():
            try:
                info = json.loads(sj.read_text(encoding="utf-8"))
            except Exception:
                info = {}
            if info.get("port") and int(info.get("pid") or 0) == proc.pid:
                env["LEDGER_SERVICE_JSON"] = str(sj)
                return _Svc(proc, sj)
        time.sleep(0.05)
    proc.kill()
    raise AssertionError("ledger service did not publish service.json in time")


def test_cron_script_has_no_db_write_path():
    """§6.7 single writer: the cron script must not open ledger.db itself."""
    text = (ROOT / "plugin" / "ledger" / "cron" / "ledger_archive.py").read_text(encoding="utf-8")
    assert "LedgerStore(" not in text and "sqlite3.connect" not in text
    assert "sqlite3" not in text
    assert "maintenance.archive" in text


def test_archive_script_runs_standalone_and_is_idempotent(tmp_path, request):
    root = _fixture_root(tmp_path)
    script = ROOT / "plugin" / "ledger" / "cron" / "ledger_archive.py"
    db = tmp_path / "ledger.db"
    report_dir = tmp_path / "reports"
    env = {
        **os.environ,
        "LEDGER_ARCHIVE_ROOT": str(root),
        "LEDGER_ARCHIVE_DATE": ARCHIVE_DAY,
        "LEDGER_ARCHIVE_REPORT_DIR": str(report_dir),
        "HERMES_MEMORY_DB": str(db),
    }
    svc = _start_service(tmp_path / "svc_state", db, env)
    request.addfinalizer(svc.stop)
    first = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, env=env, timeout=120
    )
    assert first.returncode == 0, first.stderr
    assert "reconciled=True" in first.stdout
    assert "inserted=3" in first.stdout
    report_file = report_dir / f"archive-{ARCHIVE_DAY}.md"
    assert report_file.is_file()
    md = report_file.read_text(encoding="utf-8")
    assert "Per-session reconciliation" in md and "sess-cro" in md

    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 3
    assert conn.execute(
        "SELECT COUNT(*) FROM archive_watermark WHERE session_id = 'sess-cron'"
    ).fetchone()[0] == 1
    conn.close()

    second = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, env=env, timeout=120
    )
    assert second.returncode == 0, second.stderr
    assert "inserted=0" in second.stdout
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 3
    conn.close()


def test_cron_script_defaults_to_rolling_lookback(tmp_path, request):
    """No LEDGER_ARCHIVE_DATE -> rolling [now-Nh, now); a recent session is archived, rerun is noop."""
    root = tmp_path / "hermes-root"
    now = datetime.now(UTC).timestamp()
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(root / "state.db"))
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT,"
        " profile_name TEXT, last_activity_at REAL, started_at REAL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,"
        " role TEXT, content TEXT, timestamp REAL,"
        " _compressed_summary INTEGER DEFAULT 0, active INTEGER DEFAULT 1);"
    )
    conn.execute("INSERT INTO sessions VALUES ('s-recent','C:/work/p',NULL,'default',?,?)", (now - 7200, now - 7200))
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s-recent','user','两小时前的消息',?)",
        (now - 7200,),
    )
    conn.commit()
    conn.close()

    script = ROOT / "plugin" / "ledger" / "cron" / "ledger_archive.py"
    db = tmp_path / "ledger.db"
    report_dir = tmp_path / "reports"
    env = {
        **os.environ,
        "LEDGER_ARCHIVE_ROOT": str(root),
        "LEDGER_ARCHIVE_REPORT_DIR": str(report_dir),
        "HERMES_MEMORY_DB": str(db),
    }
    env.pop("LEDGER_ARCHIVE_DATE", None)
    env.pop("LEDGER_ARCHIVE_LOOKBACK_HOURS", None)
    svc = _start_service(tmp_path / "svc_state", db, env)
    request.addfinalizer(svc.stop)

    first = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=env, timeout=120)
    assert first.returncode == 0, first.stderr
    assert "window lookback" in first.stdout and "inserted=1" in first.stdout
    assert "reconciled=True" in first.stdout
    assert (report_dir / "archive-lookback-72h.md").is_file()

    second = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=env, timeout=120)
    assert second.returncode == 0, second.stderr
    assert "inserted=0" in second.stdout

    # bad env value -> fallback to 72h with a visible warning, still exit 0
    bad_env = dict(env, LEDGER_ARCHIVE_LOOKBACK_HOURS="abc")
    third = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=bad_env, timeout=120)
    assert third.returncode == 0, third.stderr
    assert "lookback-72h" in third.stdout and "warning=invalid lookback hours" in third.stdout

    # explicit env value changes the window label
    env24 = dict(env, LEDGER_ARCHIVE_LOOKBACK_HOURS="24")
    fourth = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, env=env24, timeout=120)
    assert fourth.returncode == 0, fourth.stderr
    assert (report_dir / "archive-lookback-24h.md").is_file()


@pytest.mark.skipif(
    not SCRATCH_BASE.parent.parent.parent.parent.is_dir(), reason="Hermes scratch base missing"
)
def test_no_agent_cron_job_registers_in_isolated_home(tmp_path):
    py = _hermes_python()
    if py is None:
        pytest.skip("no interpreter here can import cron.jobs (need the Hermes venv python)")

    case = SCRATCH_BASE / "m3_cron_drill"
    if case.exists():
        shutil.rmtree(case, ignore_errors=True)
    home = case / "hermes-home"
    home.mkdir(parents=True)
    target = plugin_install.install(home)
    script = target / "cron" / "ledger_archive.py"
    assert script.is_file(), "installed plugin must carry the cron archive script"

    register = (
        "import json, sys\n"
        f"sys.path.insert(0, r'{HERMES_AGENT}')\n"
        "from cron.jobs import create_job, load_jobs, parse_schedule, _compute_grace_seconds\n"
        "from cron.missed_runs import job_catches_up\n"
        "job = create_job(prompt=None, schedule='0 */3 * * *', name='ledger-archive',\n"
        "                 timezone='Asia/Shanghai', catch_up=True,\n"
        f"                 script=r'{script}', no_agent=True, workdir=r'{target}', deliver='local')\n"
        "jobs = load_jobs()\n"
        "saved = next(j for j in jobs if j.get('id') == job.get('id'))\n"
        "grace = _compute_grace_seconds(parse_schedule('0 */3 * * *', timezone='Asia/Shanghai'), saved.get('grace_minutes'))\n"
        "print(json.dumps({'created': job.get('id'), 'count': len(jobs),\n"
        "                  'no_agent': saved.get('no_agent'), 'script': saved.get('script'),\n"
        "                  'schedule': saved.get('schedule'), 'timezone': saved.get('timezone'),\n"
        "                  'catch_up': saved.get('catch_up'), 'grace_minutes': saved.get('grace_minutes'),\n"
        "                  'catches_up': job_catches_up(saved), 'grace_seconds': grace,\n"
        "                  'enabled': saved.get('enabled'), 'next_run_at': saved.get('next_run_at')}))\n"
    )
    try:
        out = subprocess.run(
            [py, "-c", register],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "HERMES_HOME": str(home), "PYTHONIOENCODING": "utf-8"},
            timeout=180,
        )
        assert out.returncode == 0, f"stdout:\n{out.stdout}\nstderr:\n{out.stderr}"
        payload = json.loads(out.stdout.strip().splitlines()[-1])
        assert payload["no_agent"] is True
        assert Path(payload["script"]) == script
        assert payload["count"] == 1
        sch = payload["schedule"]
        assert isinstance(sch, dict) and sch.get("expr") == "0 */3 * * *", sch
        assert payload["timezone"] == "Asia/Shanghai", payload["timezone"]
        assert payload["catch_up"] is True and payload["catches_up"] is True
        assert payload["grace_seconds"] == 5400, payload["grace_seconds"]  # half of the 3h period
        assert payload["next_run_at"]
    finally:
        shutil.rmtree(case, ignore_errors=True)
