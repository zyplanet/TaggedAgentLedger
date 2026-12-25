"""Hermes-venv smoke check (no pytest there, and jieba is not installed).

    python tests/venv_smoke.py

Exercises the bigram branch end to end with the stdlib only: core store,
reuse of the provider adapter, the memory_stats hygiene fields (ruling 9) and
the archiver's read-only source path against a tiny fixture. Exit 0 = pass.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
HERMES_AGENT = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "hermes" / "hermes-agent"))
)
if HERMES_AGENT.is_dir() and str(HERMES_AGENT) not in sys.path:
    sys.path.append(str(HERMES_AGENT))


def _exercise(tmp: Path) -> str:
    os.environ["HERMES_MEMORY_DB"] = str(tmp / "ledger.db")
    os.environ["HERMES_MEMORY_HOME"] = str(tmp)

    from adapter import archiver
    from adapter.provider import LedgerProvider
    from core.store import LedgerStore

    store = LedgerStore()
    branch = store.stats()["tokenizer"]
    assert branch in ("bigram", "jieba"), branch
    assert store.stats()["hygiene"] == {
        "enabled": False,
        "coverage_boost": False,
        "layer_enabled": True,
        "coverage_beta": 0.10,
    }, store.stats()["hygiene"]
    m = store.add(kind="fact", tags=["project:smoke", "topic:tpot"], text="TPOT 延迟上限 30ms")
    hits = store.search("TPOT 延迟上限", tags=["project:smoke"], limit=5)
    assert [e.memory_id for e in hits.evidence] == [m.id]
    tiers = store.tiered_search("TPOT 延迟上限", session_id="s", project="smoke", profile="dev")
    assert tiers.evidence and tiers.evidence[0].memory_id == m.id
    store.close()

    provider = LedgerProvider()
    assert provider.is_available() and provider.name == "ledger"
    provider.initialize(
        "smoke", hermes_home=str(tmp / "profiles" / "dev"), platform="cli",
        agent_context="primary", agent_workspace=str(tmp / "proj"),
    )
    provider.sync_turn("TPOT 延迟上限是多少", "30ms", session_id="smoke")
    text = provider.prefetch("TPOT 延迟上限", session_id="smoke")
    assert "ledger recall" in text, text
    assert provider.recall_status().count >= 1
    assert provider.prefetch("TPOT 延迟上限", session_id="smoke") == ""
    assert provider.recall_status().count == 0
    provider.shutdown()

    # archiver against a tiny fixture root (read-only source)
    root = tmp / "hermes-root"
    db = root / "profiles" / "dev" / "state.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, project_id TEXT,"
        " profile_name TEXT, last_activity_at REAL, started_at REAL);"
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT,"
        " role TEXT, content TEXT, timestamp REAL,"
        " _compressed_summary INTEGER DEFAULT 0, active INTEGER DEFAULT 1);"
    )
    import datetime

    epoch = datetime.datetime(2026, 12, 22, 12, tzinfo=datetime.UTC).timestamp()
    conn.execute("INSERT INTO sessions VALUES ('s1','C:/work/p',NULL,'dev',?,?)", (epoch, epoch))
    conn.execute(
        "INSERT INTO messages (session_id, role, content, timestamp) VALUES ('s1','user','归档冒烟消息',?)",
        (epoch,),
    )
    conn.commit()
    conn.close()

    store = LedgerStore()
    since, until = archiver.day_window("2026-12-22")
    report = archiver.archive(store, root, since=since, until=until)
    assert report["reconciled"] and report["totals"]["inserted"] == 1, report["totals"]
    again = archiver.archive(store, root, since=since, until=until)
    assert again["totals"]["inserted"] == 0
    assert "ledger archive report" in archiver.render_markdown(report)
    store.close()

    return branch


def main() -> int:
    # TemporaryDirectory cleans up on exit; the stores above are closed before return.
    with tempfile.TemporaryDirectory(prefix="ledger-venv-smoke-") as tmp:
        branch = _exercise(Path(tmp))
    print(f"venv smoke OK: tokenizer={branch}, hygiene default off, archiver reconciled")
    return 0


if __name__ == "__main__":
    sys.exit(main())
