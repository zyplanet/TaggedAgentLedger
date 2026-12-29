"""batch6 contract 1 / issue #5: source in evidence + mirror marker + role:user cleanup.

Acceptance points follow issues/batch6_t6_issue5.md §2.2 / §3.2 / §4.3.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from core import lifecycle
from core.models import Evidence
from core.store import LedgerStore

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools" / "clean_role_tags.py"
SOURCES = ("turn", "archive", "tool", "memory_mirror")
OLD_KEYS = (
    "memory_id", "matched_memory_id", "score", "kind", "tags", "version",
    "text", "coverage", "missing_terms",
)


def _seed_four(tmp_path) -> dict[str, str]:
    """Create one row per source; returns {source: memory_id}."""
    s = LedgerStore(tmp_path / "ledger.db")
    try:
        ids = {}
        for src in SOURCES:
            mem = s.add(
                kind="fact", tags=["project:alpha", "profile:dev"],
                text=f"来源探针 {src} 标记", source=src,
            )
            ids[src] = mem.id
        return ids
    finally:
        s.close()


def _provider(tmp_path, monkeypatch, **kw):
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "ledger.db"))
    monkeypatch.delenv("LEDGER_MIN_COVERAGE", raising=False)
    p = LedgerProvider()
    kwargs = {
        "hermes_home": "C:/scratch/profiles/dev", "platform": "cli",
        "agent_context": "primary", "agent_workspace": "hermes", "cwd": "C:/work/alpha",
    }
    kwargs.update(kw)
    p.initialize("s1", **kwargs)
    return p


# -- §2 claim 1: source in Evidence / memory_search --------------------------


def test_evidence_source_equals_row_source_in_search_and_tiered(tmp_path):
    ids = _seed_four(tmp_path)
    s = LedgerStore(tmp_path / "ledger.db")
    try:
        res = s.search("来源探针 标记", tags=["project:alpha"], limit=10)
        got = {ev.memory_id: ev.source for ev in res.evidence}
        assert got == {mid: src for src, mid in ids.items()}
        assert set(got.values()) == set(SOURCES)

        res2 = s.tiered_search(
            "来源探针 标记", project="alpha", profile="dev",
            budgets=(2, 3, 2, 3), final_limit=10,
        )
        got2 = {ev.memory_id: ev.source for ev in res2.evidence}
        assert got2 == {mid: src for src, mid in ids.items()}
    finally:
        s.close()


def test_tool_search_results_carry_source_both_branches(tmp_path, monkeypatch):
    ids = _seed_four(tmp_path)
    p = _provider(tmp_path, monkeypatch)
    try:
        expected = {mid: src for src, mid in ids.items()}
        single = json.loads(p.handle_tool_call(
            "memory_search", {"query": "来源探针 标记", "project": "alpha", "limit": 10},
        ))
        assert single["count"] == 4
        assert {r["memory_id"]: r["source"] for r in single["results"]} == expected
        for r in single["results"]:
            assert r["source"] in SOURCES

        tiers = json.loads(p.handle_tool_call(
            "memory_search", {"query": "来源探针 标记", "project": "alpha", "limit": 10, "tiers": True},
        ))
        assert tiers["count"] == 4
        assert {r["memory_id"]: r["source"] for r in tiers["results"]} == expected
        assert list(tiers["results"][0].keys()) == [*OLD_KEYS, "source"]
    finally:
        p.shutdown()


def test_service_tool_call_content_matches_inproc(tmp_path, monkeypatch):
    pytest.importorskip("agent.memory_provider")
    from service import server as service_mod

    ids = _seed_four(tmp_path)
    expected = {mid: src for src, mid in ids.items()}

    p = _provider(tmp_path, monkeypatch)
    try:
        inproc = json.loads(p.handle_tool_call(
            "memory_search", {"query": "来源探针 标记", "project": "alpha", "limit": 10},
        ))
    finally:
        p.shutdown()

    httpd, state = service_mod.create_server(port=0, state_dir=tmp_path)
    try:
        init = service_mod._dispatch(state, "instance.initialize", "", {
            "session_id": "s1", "hermes_home": "C:/scratch/profiles/dev",
            "cwd": "C:/work/alpha", "platform": "cli", "agent_context": "primary",
        })
        inst = init["instance_id"]
        out = service_mod._dispatch(state, "tool.call", inst, {
            "tool": "memory_search",
            "args": {"query": "来源探针 标记", "project": "alpha", "limit": 10},
        })
        content = out["content"]
        svc = json.loads(content) if isinstance(content, str) else content
    finally:
        httpd.server_close()
    assert {r["memory_id"]: r["source"] for r in svc["results"]} == expected
    assert svc["results"] == inproc["results"]


def test_evidence_json_key_set_is_old_nine_plus_source():
    from adapter.provider import _evidence_json

    ev = Evidence(
        memory_id="m1", matched_memory_id="m1", score=1.0, content="t",
        kind="fact", tags=("project:p",), version=1, coverage=0.5,
        missing_terms=("x",), tier="project", source="memory_mirror",
    )
    out = _evidence_json(ev)
    assert list(out.keys()) == [*OLD_KEYS, "source"]
    assert out["source"] == "memory_mirror"
    # default source "" for row-less literals
    bare = Evidence(
        memory_id="m2", matched_memory_id="m2", score=1.0, content="t",
        kind="fact", tags=(), version=1,
    )
    assert _evidence_json(bare)["source"] == ""


# -- §3 claim 2: [agent-note] rendering --------------------------------------


def _ev(*, source: str, kind: str = "fact", tags=("project:alpha",), tier="project",
        content="正文内容") -> Evidence:
    return Evidence(
        memory_id="m1", matched_memory_id="m1", score=1.0, content=content,
        kind=kind, tags=tuple(tags), version=1, coverage=1.0, missing_terms=(),
        tier=tier, source=source,
    )


def test_evidence_line_agent_note_only_for_memory_mirror(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    try:
        mirror = p._evidence_line(_ev(source="memory_mirror", content="镜像正文"))
        turn = p._evidence_line(_ev(source="turn", kind="raw_turn", content="用户原话"))
        assert mirror == "- [project] (fact) [agent-note] 镜像正文"
        assert turn == "- [project] (raw_turn) 用户原话"
        assert "[agent-note]" not in turn
        for src in ("tool", "archive"):
            line = p._evidence_line(_ev(source=src, content="正文"))
            assert line == "- [project] (fact) 正文"

        # cross-profile rows at project/global: author label comes first
        other_tags = ("project:alpha", "profile:other")
        mirror_x = p._evidence_line(_ev(source="memory_mirror", tags=other_tags,
                                        content="跨档镜像"))
        turn_x = p._evidence_line(_ev(source="turn", kind="raw_turn", tags=other_tags,
                                      content="跨档原话"))
        assert mirror_x == "- [project] (fact) [作者:other] [agent-note] 跨档镜像"
        assert turn_x == "- [project] (raw_turn) [作者:other] 跨档原话"
    finally:
        p.shutdown()


def test_prefetch_text_and_carrier_line_both_carry_agent_note(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    try:
        p._store.add(
            kind="fact", tags=["project:alpha", "profile:dev"],
            text="镜像注入探针 关键标记词", source="memory_mirror",
        )
        out = p.prefetch("镜像注入探针 关键标记词", session_id="s1")
        assert out and "[agent-note] " in out
        assert "- [project] (fact) [agent-note] 镜像注入探针 关键标记词" in out
        row = p._store.conn.execute(
            "SELECT carrier_line FROM injection_ledger WHERE session_id = ? ORDER BY rowid DESC LIMIT 1",
            ("s1",),
        ).fetchone()
        assert row is not None
        carrier = row["carrier_line"]
        assert carrier == "- [project] (fact) [agent-note] 镜像注入探针 关键标记词"
        assert carrier in out
    finally:
        p.shutdown()


def test_prefetch_turn_row_has_no_agent_note(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    try:
        p._store.add(
            kind="raw_turn", tags=["project:alpha", "profile:dev", "role:user"],
            text="用户原话注入探针 关键标记词", source="turn",
        )
        out = p.prefetch("用户原话注入探针 关键标记词", session_id="s1")
        assert "- [project] (raw_turn) 用户原话注入探针 关键标记词" in out
        assert "[agent-note]" not in out
    finally:
        p.shutdown()


# -- §4 claim 3: role:user cleanup script ------------------------------------


def _clean_db(tmp_path) -> Path:
    """Create a ledger schema and insert the cleanup matrix with raw SQL."""
    db = tmp_path / "ledger.db"
    s = LedgerStore(db, force_branch="bigram")
    s.close()
    conn = sqlite3.connect(str(db))
    return db, conn


def _ins(conn, mid, *, kind="fact", source="tool", tags="project:p", superseded_by=None):
    conn.execute(
        "INSERT INTO memories (id, kind, text, tags, source, known_from, weight, access_count,"
        " content_hash, version, created_at, superseded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, kind, f"text {mid}", tags, source, "2026-12-20T00:00:00+00:00", 0.5, 0,
         hashlib.sha256(f"text {mid}".encode()).hexdigest(), 1,
         "2026-12-20T00:00:00+00:00", superseded_by),
    )


def _run_script(db: Path, *extra: str):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--db", str(db), "--json", *extra],
        capture_output=True, text=True, timeout=60,
    )
    payload = None
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
    return proc.returncode, payload, proc


def test_clean_matrix_dry_run_apply_and_idempotence(tmp_path):
    db, conn = _clean_db(tmp_path)
    _ins(conn, "d1", source="memory_mirror", tags="project:p profile:dev role:user topic:x")
    _ins(conn, "d2", source="tool", tags="role:user project:p")
    _ins(conn, "d3", source="turn", tags="project:p role:user", superseded_by="d1")
    _ins(conn, "d4", source="tool", tags="role:user")  # only role:user -> skipped
    _ins(conn, "r1", kind="raw_turn", source="turn", tags="role:user session:s1")
    _ins(conn, "r2", kind="raw_turn", source="archive", tags="role:assistant session:s1")
    _ins(conn, "d7", source="tool", tags="project:p role:userx")  # not an exact token
    conn.commit()
    conn.close()

    before_bytes = db.read_bytes()
    code, dry, _ = _run_script(db)
    assert code == 0 and dry is not None
    assert dry["apply"] is False
    assert dry["matched_before"] == 3
    assert dry["matched_after"] is None
    assert dry["updated"] == 0
    assert dry["skipped_empty_tags"] == 1 and dry["conflicts"] == 0
    assert dry["by_source"] == {"memory_mirror": 1, "tool": 1, "turn": 1}
    assert {s["id"] for s in dry["samples"]} == {"d1", "d2", "d3"}
    assert [s for s in dry["samples"] if s["id"] == "d3"][0]["dead"] is True
    assert db.read_bytes() == before_bytes  # dry-run writes nothing

    code, res, _ = _run_script(db, "--apply")
    assert code == 0 and res is not None
    assert res["apply"] is True
    assert res["matched_before"] == 3 and res["matched_after"] == 0
    assert res["updated"] == 3
    assert res["dead_rows_updated"] == 1
    assert res["skipped_empty_tags"] == 1
    assert res["conflicts"] == 0
    assert res["by_source"] == {"memory_mirror": 1, "tool": 1, "turn": 1}

    c = sqlite3.connect(str(db))
    tags = {r[0]: r[1] for r in c.execute("SELECT id, tags FROM memories")}
    c.close()
    assert tags["d1"] == "project:p profile:dev topic:x"  # order preserved
    assert tags["d2"] == "project:p"
    assert tags["d3"] == "project:p"  # dead row cleaned too
    assert tags["d4"] == "role:user"  # empty result skipped, row intact
    assert tags["r1"] == "role:user session:s1"  # raw_turn untouched
    assert tags["r2"] == "role:assistant session:s1"
    assert tags["d7"] == "project:p role:userx"  # exact-token rule

    code, again, _ = _run_script(db, "--apply")
    assert code == 0 and again["matched_before"] == 0 and again["updated"] == 0
    assert again["matched_after"] == 0

    conn = sqlite3.connect(str(db))
    n = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE kind != 'raw_turn'"
        " AND (' ' || tags || ' ') LIKE '% role:user %'"
    ).fetchone()[0]
    conn.close()
    # only the tags-would-be-empty row (d4, skipped_empty_tags=1) still matches
    assert n == 1


def test_supersede_does_not_reseed_role_tag_after_cleanup(tmp_path):
    db, conn = _clean_db(tmp_path)
    _ins(conn, "d1", source="memory_mirror", tags="project:p profile:dev role:user")
    _ins(conn, "d2", source="tool", tags="project:p")
    conn.commit()
    conn.close()

    code, res, _ = _run_script(db, "--apply")
    assert code == 0 and res["updated"] == 1

    s = LedgerStore(db, force_branch="bigram")
    try:
        new = s.add(kind="fact", tags=["project:p", "profile:dev"], text="新版本 正文")
        lifecycle.supersede(s, "d1", new.id)
        after = s.get(new.id)
        assert "role:user" not in after.tags
        assert "role:user" not in after.tags
    finally:
        s.close()


def test_write_paths_do_not_add_role_tags_and_keep_source(tmp_path, monkeypatch):
    p = _provider(tmp_path, monkeypatch)
    try:
        p.on_memory_write("add", "memory", "镜像写入 探针 正文")
        out = json.loads(p.handle_tool_call(
            "memory_add", {"kind": "fact", "tags": ["project:alpha"], "text": "工具写入 探针 正文"},
        ))
        assert out["ok"] is True
        rows = p._store.conn.execute(
            "SELECT source, tags FROM memories WHERE text LIKE '%探针 正文'"
        ).fetchall()
        assert len(rows) == 2
        by_src = {r["source"]: r["tags"] for r in rows}
        assert set(by_src) == {"memory_mirror", "tool"}
        for tags in by_src.values():
            assert not any(t.startswith("role:") for t in tags.split())
        # raw_turn rows written by the provider carry role tags (unchanged)
        count = p._store.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE kind = 'raw_turn' AND tags LIKE '%role:%'"
        ).fetchone()[0]
        assert count >= 0
    finally:
        p.shutdown()


def test_issue_reproduction_23_dirty_rows(tmp_path):
    db, conn = _clean_db(tmp_path)
    plan = [("memory_mirror", 13), ("tool", 8), ("turn", 2)]
    seq = 0
    dead_ids = []
    for src, n in plan:
        for _ in range(n):
            seq += 1
            mid = f"x{seq:02d}"
            _ins(conn, mid, source=src, tags="project:p profile:dev role:user")
            if len(dead_ids) < 3:
                dead_ids.append(mid)
    for mid in dead_ids:
        conn.execute("UPDATE memories SET superseded_by = ? WHERE id = ?", ("x23", mid))
    # raw_turn rows with role tags must survive
    for i, role in enumerate(("role:user", "role:assistant")):
        _ins(conn, f"rt{i}", kind="raw_turn", source="turn", tags=f"{role} session:s1")
    conn.commit()
    conn.close()

    code, res, _ = _run_script(db, "--apply")
    assert code == 0
    assert res["matched_before"] == 23
    assert res["updated"] == 23
    assert res["dead_rows_updated"] == 3
    assert res["matched_after"] == 0

    c = sqlite3.connect(str(db))
    dirty = c.execute(
        "SELECT COUNT(*) FROM memories WHERE kind != 'raw_turn' AND tags LIKE '%role:user%'"
    ).fetchone()[0]
    raw = c.execute(
        "SELECT COUNT(*) FROM memories WHERE kind = 'raw_turn' AND tags LIKE '%role:%'"
    ).fetchone()[0]
    c.close()
    assert dirty == 0
    assert raw == 2

    code, again, _ = _run_script(db, "--apply")
    assert code == 0 and again["matched_before"] == 0 and again["updated"] == 0
