"""Loader + provider smoke check inside an isolated HERMES_HOME.

Run by ``tests/test_plugin_loader.py`` with the Hermes interpreter (the one that
can import ``plugins.memory``). Reads from env:

    HERMES_HOME      isolated home with plugins/ledger/ already installed
    HERMES_MEMORY_DB path of the scratch ledger db (never the real default)
    HERMES_AGENT_DIR path of the hermes-agent source tree

Prints one JSON line; exit code 0 means every assertion passed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    agent_dir = Path(os.environ["HERMES_AGENT_DIR"])
    sys.path.insert(0, str(agent_dir))
    home = os.environ["HERMES_HOME"]
    db = os.environ["HERMES_MEMORY_DB"]

    from plugins.memory import discover_memory_providers, load_memory_provider

    found = discover_memory_providers()
    ledger = [(name, ok) for name, _desc, ok in found if name == "ledger"]
    assert ledger, f"loader did not discover ledger: {found}"
    assert ledger[0][1] is True, f"ledger discovered but unavailable: {found}"

    p1 = load_memory_provider("ledger")
    p2 = load_memory_provider("ledger")
    assert p1 is not None and p2 is not None, "load_memory_provider returned None"
    assert type(p1).__name__ == "LedgerProvider", type(p1).__name__
    assert p1 is not p2, "loader must hand out a new instance per load"
    assert p1.name == "ledger"

    workspace = str(Path(home).parent / "work-α")
    p1.initialize(
        "e2e-session",
        hermes_home=home,
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes", cwd=workspace,
        resumed=False,
        message_count=0,
    )
    assert p1._agent_context == "primary"
    assert p1.is_available() is True

    query = "TPOT 延迟上限是多少"
    p1.sync_turn("TPOT 延迟上限是多少？", "30ms，来自 benchmark", session_id="e2e-session")
    p1.queue_prefetch(query, session_id="e2e-session")
    text = p1.prefetch(query, session_id="e2e-session")
    assert "TPOT 延迟上限" in text, text
    status = p1.recall_status()
    assert status is not None and status.count >= 1, status
    second = p1.prefetch(query, session_id="e2e-session")
    assert second == "", second
    assert p1.recall_status().count == 0

    raw = p1.handle_tool_call(
        "memory_search",
        {"query": "TPOT 延迟上限"},
        hermes_home=home,
        agent_identity=None,
        caller_gsk=None,
    )
    assert isinstance(raw, str)
    search_payload = json.loads(raw)
    assert search_payload["count"] >= 1, raw

    stats = json.loads(p1.handle_tool_call("memory_stats", {}))
    assert stats["memories"] >= 1 and stats["ledger_rows"] >= 1
    assert stats["db_path"] == str(Path(db).resolve()) or stats["db_path"] == db

    added = json.loads(
        p1.handle_tool_call(
            "memory_add",
            {"kind": "fact", "tags": ["project:smoke"], "text": "插件工具写入的一条事实"},
        )
    )
    assert added["ok"] is True

    p1.on_pre_compress([])
    p1.on_session_switch("e2e-session-2", reset=True)
    p1.on_session_end([])
    assert Path(p1.backup_paths()[0]) == Path(db), p1.backup_paths()
    p1.shutdown()

    print(json.dumps({
        "found": found,
        "loaded": type(p1).__name__,
        "injected_count": status.count,
        "search_count": search_payload["count"],
        "stats_memories": stats["memories"],
        "tokenizer": stats["tokenizer"],
        "db_path": stats["db_path"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
