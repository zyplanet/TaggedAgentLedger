"""D6: projects.db mapping shared by live and archive writes."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from adapter import archiver
from adapter.provider import LedgerProvider
from adapter.topics import resolve_project
from core.store import LedgerStore


ARCHIVE_DAY = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")


def _archive_ts(hour: int = 12) -> float:
    y, m, d = (int(x) for x in ARCHIVE_DAY.split("-"))
    return datetime(y, m, d, hour, tzinfo=UTC).timestamp()

PROJECTS_DDL = """
CREATE TABLE projects (id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
  primary_path TEXT, created_at INTEGER);
CREATE TABLE project_folders (project_id TEXT NOT NULL, path TEXT NOT NULL, label TEXT,
  is_primary INTEGER NOT NULL DEFAULT 0, added_at INTEGER NOT NULL);
"""


def _projects_db(path: Path, rows=(), folders=()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    conn.executescript(PROJECTS_DDL)
    conn.executemany(
        "INSERT INTO projects (id, slug, name, primary_path, created_at) VALUES (?,?,?,?,0)", rows
    )
    conn.executemany(
        "INSERT INTO project_folders (project_id, path, label, is_primary, added_at)"
        " VALUES (?,?,NULL,1,0)",
        folders,
    )
    conn.commit()
    conn.close()


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "hermes"
    _projects_db(
        r / "projects.db",
        rows=[
            ("p_078a50f2", "lora", "Lora", r"C:\work\lora"),
            ("p_c76337b1", "vlm", "VLM", r"C:\work\vlm"),
            ("p_4945a701", "vllm", "vllm", r"C:\work\vllm"),
        ],
        folders=[
            ("p_078a50f2", r"C:\work\lora"),
            ("p_c76337b1", r"C:\work\vlm"),
            ("p_4945a701", r"C:\work\vllm"),
        ],
    )
    _projects_db(r / "profiles" / "dev" / "projects.db")  # empty profile db (real machine shape)
    return r


def _dev_home(root: Path) -> Path:
    return root / "profiles" / "dev"


# -- resolver ----------------------------------------------------------------


def test_project_id_maps_through_projects_db(root):
    assert resolve_project(project_id="p_078a50f2", hermes_home=_dev_home(root)) == "lora"
    assert resolve_project(project_id="p_c76337b1", hermes_home=root) == "vlm"


def test_cwd_prefix_match_is_case_insensitive_and_segment_bounded(root):
    home = _dev_home(root)
    assert resolve_project(cwd=r"C:\work\lora", hermes_home=home) == "lora"
    assert resolve_project(cwd="c:/WORK/lora/", hermes_home=home) == "lora"
    assert resolve_project(cwd=r"C:\work\vllm\src\sub", hermes_home=home) == "vllm"
    # prefix trap: vllm-ascend is NOT inside C:\work\vllm
    assert resolve_project(cwd=r"C:\work\vllm-ascend", hermes_home=home) == "vllm-ascend"
    # unregistered folder falls back to basename slug
    assert resolve_project(cwd=r"C:\work\ppt", hermes_home=home) == "ppt"
    assert resolve_project(cwd=r"C:\Users\alice", hermes_home=home) == "alice"


def test_project_id_wins_over_cwd(root):
    home = _dev_home(root)
    assert resolve_project(project_id="p_078a50f2", cwd=r"C:\misc\elsewhere", hermes_home=home) == "lora"


def test_unknown_project_id_without_cwd_is_general(root):
    assert resolve_project(project_id="p_unknown", hermes_home=_dev_home(root)) == "general"
    assert resolve_project(hermes_home=_dev_home(root)) == "general"


def test_missing_or_corrupt_projects_db_fails_open_to_basename(tmp_path):
    home = tmp_path / "hermes" / "profiles" / "dev"
    home.mkdir(parents=True)
    assert resolve_project(cwd=r"C:\work\lora", hermes_home=home) == "lora"
    assert resolve_project(project_id="p_078a50f2", hermes_home=home) == "general"

    (tmp_path / "hermes" / "projects.db").write_bytes(b"not a sqlite database at all")
    assert resolve_project(cwd=r"C:\work\lora", hermes_home=home) == "lora"


def test_profile_db_overrides_root_and_cache_sees_rewrites(root):
    home = _dev_home(root)
    assert resolve_project(project_id="p_078a50f2", hermes_home=home) == "lora"
    # profile-level db overrides the same id
    _projects_db(home / "projects.db", rows=[("p_078a50f2", "lora-pro", "Lora Pro", None)])
    assert resolve_project(project_id="p_078a50f2", hermes_home=home) == "lora-pro"

    # root db changes on disk (different size) -> cache invalidates by stat stamp
    home2 = root / "profiles" / "verifier"
    home2.mkdir(parents=True)
    assert resolve_project(cwd=r"E:\work\newproj", hermes_home=home2) == "newproj"
    _projects_db(
        root / "projects.db",
        rows=[
            ("p_078a50f2", "lora", "Lora", r"C:\work\lora"),
            ("p_c76337b1", "vlm", "VLM", r"C:\work\vlm"),
            ("p_4945a701", "vllm", "vllm", r"C:\work\vllm"),
            ("p_newproj", "newproj", "New Project", r"E:\work\newproj"),
        ],
        folders=[
            ("p_078a50f2", r"C:\work\lora"),
            ("p_c76337b1", r"C:\work\vlm"),
            ("p_4945a701", r"C:\work\vllm"),
            ("p_newproj", r"E:\work\newproj"),
        ],
    )
    assert resolve_project(cwd=r"E:\work\newproj\sub", hermes_home=home2) == "newproj"


# -- live writes -------------------------------------------------------------


def _provider(tmp_path, monkeypatch, root, **kw):
    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    kwargs = {"hermes_home": str(_dev_home(root)), "platform": "cli",
              "agent_context": "primary", "agent_workspace": "hermes", "resumed": False,
              "message_count": 0}
    kwargs.update(kw)
    p.initialize("s1", **kwargs)
    return p


def test_live_project_comes_from_cwd_kwarg_not_agent_workspace(tmp_path, monkeypatch, root):
    p = _provider(tmp_path, monkeypatch, root, cwd=r"C:\work\lora")
    assert p._project == "lora"
    p.sync_turn("Lora 学习率设多少", "1e-4", session_id="s1")
    row = p._store.conn.execute("SELECT tags, project FROM memories").fetchone()
    assert row["project"] == "lora" and "project:lora" in row["tags"].split()
    assert "project:hermes" not in row["tags"]
    p.shutdown()


def test_live_without_cwd_does_not_produce_project_hermes(tmp_path, monkeypatch, root):
    p = _provider(tmp_path, monkeypatch, root)  # agent_workspace="hermes", no cwd
    assert p._project == "general"
    p.sync_turn("问题", "回答", session_id="s1")
    tags = p._store.conn.execute("SELECT tags FROM memories").fetchone()["tags"].split()
    assert "project:general" in tags and "project:hermes" not in tags
    p.shutdown()


def test_live_project_tier_hit_works_with_cwd_mapping(tmp_path, monkeypatch, root):
    p = _provider(tmp_path, monkeypatch, root, cwd=r"C:\work\lora")
    st = p._store
    assert st is not None
    st.add(kind="fact", tags=["project:lora"], text="Lora 学习率 1e-4，warmup 100 步")
    res = st.tiered_search("Lora 学习率 warmup", session_id="other-session", project=p._project,
                           profile="dev", min_coverage=0.0)
    assert res.evidence and res.evidence[0].tier == "project"
    p.shutdown()


# -- archiver ----------------------------------------------------------------


def _state_db(path: Path, sessions) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT,"
        " profile_name TEXT, last_activity_at REAL, started_at REAL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,"
        " role TEXT, content TEXT, timestamp REAL,"
        " _compressed_summary INTEGER DEFAULT 0, active INTEGER DEFAULT 1);"
    )
    ts = _archive_ts()
    for sid, cwd, pid, text in sessions:
        conn.execute("INSERT INTO sessions VALUES (?,?,?, 'dev', ?, ?)", (sid, cwd, pid, ts, ts))
        conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'user', ?, ?)",
            (sid, text, ts),
        )
    conn.commit()
    conn.close()


def test_archiver_and_live_agree_via_projects_db(root, tmp_path, monkeypatch):
    _state_db(
        _dev_home(root) / "state.db",
        [
            ("s-pid", r"C:\work\lora", "p_078a50f2", "Lora 项目 会话一"),
            ("s-cwd", r"C:\work\vlm\train", None, "VLM 项目 会话二"),
            ("s-other", r"C:\work\ppt", None, "PPT 未登记项目"),
        ],
    )
    store = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    try:
        since = _archive_ts(hour=0)
        until = since + 86400
        report = archiver.archive(store, root, since=since, until=until)
        assert report["reconciled"] is True
        rows = {
            r["session_id"]: r["project"]
            for r in store.conn.execute("SELECT session_id, project FROM memories").fetchall()
        }
        assert rows == {"s-pid": "lora", "s-cwd": "vlm", "s-other": "ppt"}
        assert not any("project:p_" in r["tags"] for r in store.conn.execute("SELECT tags FROM memories"))
    finally:
        store.close()
