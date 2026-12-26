"""M4 host-chain check (isolated HERMES_HOME, real MemoryManager).

    HERMES_HOME=<isolated> HERMES_MEMORY_DB=<scratch db> \
        python tests/e2e/m4_host_chain_check.py

Walks the real host path the ruling 10 binding relies on:
initialize_all -> prefetch_all (text injected into the user message's
api_content) -> sync_all(messages=[...]) with ``_row_id`` stamped -> ledger
carrier bound -> on_pre_compress with the carrier present (no re-injection) and
with the carrier gone (one re-injection). Prints one JSON line.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path


def main() -> int:
    agent_dir = Path(os.environ["HERMES_AGENT_DIR"])
    sys.path.insert(0, str(agent_dir))
    home = os.environ["HERMES_HOME"]
    db = os.environ["HERMES_MEMORY_DB"]
    workspace = str(Path(home).parent / "work-m4")

    from agent.memory_manager import MemoryManager
    from plugins.memory import load_memory_provider

    provider = load_memory_provider("ledger")
    assert provider is not None and type(provider).__name__ == "LedgerProvider"
    mm = MemoryManager()
    mm.add_provider(provider)
    sid = "m4-host-session"
    mm.initialize_all(
        sid,
        hermes_home=home,
        platform="cli",
        agent_context="primary",
        agent_workspace="hermes", cwd=workspace,
        resumed=False,
        message_count=0,
    )

    added = json.loads(
        provider.handle_tool_call(
            "memory_add",
            {"kind": "fact", "tags": ["project:hostproj", "topic:db"],
             "text": "主库使用 MySQL 8，端口 3306，主从延迟上限 2 秒"},
            hermes_home=home,
        )
    )
    assert added["ok"] is True

    query = "主库 端口 主从延迟上限"
    injected = mm.prefetch_all(query, session_id=sid)
    assert "## ledger recall" in injected, injected[:200]

    # the host stamps the user message: api_content carries the recall, _row_id the row
    user_msg = {
        "role": "user",
        "content": query,
        "api_content": injected + "\n\n" + query,
        "_row_id": 77,
        "_DB_PERSISTED_MARKER": True,
    }
    mm.sync_all(query, "30ms", session_id=sid, messages=[user_msg])
    assert mm.flush_pending(timeout=15) is True, "background sync did not drain"

    conn = sqlite3.connect(str(db))
    carrier = conn.execute(
        "SELECT carrier_message_id FROM injection_ledger WHERE session_id = ?", (sid,)
    ).fetchall()
    conn.close()
    assert carrier and all(r[0] == "77" for r in carrier), carrier

    stats = json.loads(provider.handle_tool_call("memory_stats", {}, hermes_home=home))
    anchor = stats["anchor"]
    assert anchor["rows"] >= 1 and anchor["batches"] >= 1, anchor
    assert anchor["anchored_rows"] == anchor["rows"], anchor
    assert anchor["pending_batches"] == 0, anchor
    anchor_rate = anchor["anchored_rows"] / anchor["rows"]

    # C2: on_pre_compress is carry-only (no re-injection); carrier alive -> carry text
    alive = mm.on_pre_compress([user_msg, {"role": "assistant", "content": "30ms", "_row_id": 78}])
    assert alive.startswith("## ledger carry (pre-compression)"), alive[:200]
    assert "MySQL" in alive, alive[:200]
    conn = sqlite3.connect(str(db))
    still_active = conn.execute(
        "SELECT released_at FROM injection_ledger WHERE session_id = ?", (sid,)
    ).fetchall()
    conn.close()
    assert still_active and all(r[0] is None for r in still_active), still_active

    def _carrier_stats() -> dict:
        s = json.loads(provider.handle_tool_call("memory_stats", {}, hermes_home=home))
        return s["carrier"]

    # host compacts: the carrier row is gone and the synced transcript carries the summary
    summary = {"role": "user", "content": "摘要：上一轮对话已折叠", "_compressed_summary": True,
               "_row_id": 90}
    mm.sync_all("后来的别的问题", "好的", session_id=sid, messages=[summary])
    assert mm.flush_pending(timeout=15) is True
    cs1 = _carrier_stats()
    assert cs1["released_n"] == 1 and cs1["gone_n"] == 1, cs1
    conn = sqlite3.connect(str(db))
    active_rows = conn.execute(
        "SELECT COUNT(*) FROM injection_ledger WHERE session_id = ? AND released_at IS NULL",
        (sid,),
    ).fetchone()[0]
    released_rows = conn.execute(
        "SELECT COUNT(*) FROM injection_ledger WHERE session_id = ? AND released_at IS NOT NULL",
        (sid,),
    ).fetchone()[0]
    conn.close()
    assert active_rows == 0 and released_rows == 1, (active_rows, released_rows)

    # same summary again (it stays on the transcript) -> idempotent, nothing re-released
    mm.sync_all("再问一个问题", "好的", session_id=sid, messages=[summary])
    assert mm.flush_pending(timeout=15) is True
    cs2 = _carrier_stats()
    assert cs2["released_n"] == cs1["released_n"] == 1, (cs1, cs2)

    # released row no longer blocks a claim -> the next prefetch re-injects it
    again = mm.prefetch_all(query, session_id=sid)
    reinjected = "MySQL" in again

    mm.shutdown_all()
    print(json.dumps({
        "carrier": carrier[0][0],
        "injected_count": provider.recall_status().count if provider.recall_status() else None,
        "carry_has_mysql": "MySQL" in alive,
        "released_by_compaction": cs1["released_n"] == 1,
        "reconcile_idempotent": cs2["released_n"] == cs1["released_n"],
        "reinjected_after_release": reinjected,
        "anchor_rate": anchor_rate,
        "anchor": anchor,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
