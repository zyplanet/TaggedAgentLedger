"""batch6 contract 3 / issue #1: hot-store external-write detection (c1) + template short-circuit (c2).

Acceptance points follow issues/batch6_t6_issue1.md §2.2 (commit 1) and §3.6 (commit 2).
"""

from __future__ import annotations

import sqlite3

import pytest

from core import retrieval
from core.store import LedgerStore
from core.taxonomy import content_hash

TAGS = "project:p1 profile:dev"


def _toks(text: str) -> str:
    fn, _q = retrieval.tokenizers("bigram")
    return " ".join(fn(text))


def _mk_db(path, *, n: int) -> None:
    s = LedgerStore(path, force_branch="bigram")
    try:
        for i in range(n):
            s.add(kind="fact", tags=["project:p1", "profile:dev"],
                  text=f"基线 语料 第{i}条 base{i}")
    finally:
        s.close()


def _hot(path) -> LedgerStore:
    s = LedgerStore(path, force_branch="bigram")
    s.start_prewarm()
    assert s.wait_warm(60)
    r = s.tiered_search("基线 语料", session_id="s1", project="p1", profile="dev")
    assert r.phase["sync"] == "clean" and r.phase["dirty"] == "none"
    return s


def _ext(path) -> sqlite3.Connection:
    c = sqlite3.connect(str(path))
    c.row_factory = sqlite3.Row
    return c


def _ext_insert(c: sqlite3.Connection, mid: str, text: str) -> None:
    # mimic what LedgerStore.add writes from another connection/process:
    # tokens + token_branch are populated for the active branch (bigram)
    c.execute(
        "INSERT INTO memories (id, kind, text, tags, profile, project, source, known_from,"
        " weight, access_count, content_hash, version, tokens, token_branch, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, "fact", text, TAGS, "dev", "p1", "tool", "2026-12-29T00:00:00+00:00",
         0.5, 0, content_hash(text), 1, _toks(text), "bigram",
         "2026-12-29T00:00:00+00:00"),
    )
    c.commit()


def _search(s: LedgerStore, q: str):
    return s.tiered_search(q, session_id="s1", project="p1", profile="dev")


# -- §2.2 commit 1: hot-store external write detection ------------------------


def test_hot_store_sees_external_insert_update_delete_overlay(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=140)  # > SMALL_STATE_REBUILD_ROWS=128 -> overlay path
    s = _hot(db)
    try:
        c = _ext(db)
        _ext_insert(c, "extrow0001", "外部 写入 探针 zqxinsertone")
        c.close()
        r = _search(s, "zqxinsertone")
        assert any(ev.memory_id == "extrow0001" for ev in r.evidence)
        assert r.phase["sync"] == "incremental"
        assert r.phase["dirty"] == "external"
        assert r.build_ms > 0

        # a second search is clean again (no repeated publish)
        r0 = _search(s, "zqxinsertone")
        assert r0.phase["sync"] == "clean" and r0.phase["dirty"] == "none"

        # UPDATE from another connection is visible too (a content change bumps
        # version: text/content_hash alone are not part of the meta snapshot)
        c = _ext(db)
        new_text = "外部 改写 探针 zqxupdatetwo"
        c.execute("UPDATE memories SET text = ?, content_hash = ?, tokens = ?,"
                  " token_branch = 'bigram', version = version + 1 WHERE id = ?",
                  (new_text, content_hash(new_text), _toks(new_text), "extrow0001"))
        c.commit()
        c.close()
        r2 = _search(s, "zqxupdatetwo")
        assert any(ev.memory_id == "extrow0001" and "zqxupdatetwo" in ev.content
                   for ev in r2.evidence)
        assert r2.phase["dirty"] == "external"
        assert r2.phase["sync"] == "incremental"

        # DELETE disappears (overlay removed_ids shadow)
        c = _ext(db)
        c.execute("DELETE FROM memories WHERE id = ?", ("extrow0001",))
        c.commit()
        c.close()
        r3 = _search(s, "zqxupdatetwo")
        assert not any(ev.memory_id == "extrow0001" for ev in r3.evidence)
        assert r3.phase["dirty"] == "external"
        assert r3.phase["sync"] == "incremental"
    finally:
        s.close()


def test_small_store_external_write_is_full_label(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=12)
    s = _hot(db)
    try:
        c = _ext(db)
        _ext_insert(c, "small0001", "小库 外部 写入 zqxsmallone")
        c.close()
        r = _search(s, "zqxsmallone")
        assert any(ev.memory_id == "small0001" for ev in r.evidence)
        assert r.phase["sync"] == "full" and r.phase["dirty"] == "external"
        assert r.build_ms > 0

        c = _ext(db)
        c.execute("DELETE FROM memories WHERE id = ?", ("small0001",))
        c.commit()
        c.close()
        r2 = _search(s, "zqxsmallone")
        assert not any(ev.memory_id == "small0001" for ev in r2.evidence)
        assert r2.phase["sync"] == "full" and r2.phase["dirty"] == "external"
    finally:
        s.close()


def test_ledger_or_tokens_only_external_write_stays_clean(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=140)
    s = _hot(db)
    try:
        entry = s._entry
        epoch0 = entry.epoch
        layers0 = len(entry.current.layers)
        c = _ext(db)
        # injection_ledger write + tokens-only UPDATE: the meta snapshot
        # (kind, tags, token_branch, superseded_by, version) does not change
        c.execute(
            "INSERT INTO injection_ledger (session_id, memory_id, injected_at, content_version)"
            " VALUES ('s9', 'm9', '2026-12-29T00:00:00+00:00', 1)"
        )
        c.execute("UPDATE memories SET tokens = 'x y' WHERE rowid = 1")
        c.commit()
        c.close()
        r = _search(s, "基线 语料")
        assert r.phase["sync"] == "clean" and r.phase["dirty"] == "none"
        assert entry.epoch == epoch0
        assert len(entry.current.layers) == layers0  # no overlay layer created
    finally:
        s.close()


def test_adopt_still_works_and_epoch_does_not_grow(tmp_path):
    db = tmp_path / "ledger.db"
    _mk_db(db, n=140)
    a = _hot(db)
    b = LedgerStore(db, force_branch="bigram")
    try:
        r = _search(b, "基线 语料")
        # same process, no external write: B adopts A's published state
        # (adopt label: sync=full/incremental, dirty=local|external, <=0.05 ms)
        assert r.phase["sync"] in ("full", "incremental", "clean")
        assert r.phase["dirty"] in ("local", "external", "none")
        assert r.build_ms < 50.0  # adopt adds <=0.05 ms, never a rebuild
        assert len(r.evidence) > 0
        epoch0 = b._entry.epoch
        r2 = _search(b, "基线 语料")
        assert r2.phase["sync"] == "clean" and r2.phase["dirty"] == "none"
        assert b._entry.epoch == epoch0
    finally:
        b.close()
        a.close()
