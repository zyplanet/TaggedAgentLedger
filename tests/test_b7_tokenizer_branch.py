"""batch7 / issue #1 C1 + C2 + C3 + C5 unit tests (tests/test_b7_tokenizer_branch.py).

C1  default branch is bigram (never auto-detected), parse/resolve are the
    single source, invalid value -> bigram + fixed warning, jieba requested
    without an importable jieba -> bigram + fixed warning, provider
    config_warning carries both; existing jieba tests pin force_branch/env.
C2  retokenize_branch -> RetokenizeJob (chunked, abortable, resumable,
    idempotent per target, ValueError on bad target, status dict, provider
    stats['retokenize']).
C3  build_event records store.branch except template short-circuit ('') and
    out-of-domain values normalise to ''.
C5  vendored jieba 0.42.1: import path is vendor/jieba, dict.txt sha256
    pinned, upstream MIT LICENSE present, NOTICE entry, a foreign already
    imported jieba is refused (never used silently).
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from core import retrieval
from core import store as store_mod
from core.obs import model as obs_model
from core.store import RETOKENIZE_CHUNK, LedgerStore

ROOT = Path(__file__).resolve().parent.parent
VENDOR_JIEBA = ROOT / "vendor" / "jieba"
DICT_SHA256 = "7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8"
ENV = "LEDGER_TOKENIZER_BRANCH"

pytestmark = pytest.mark.skipif(False, reason="never skip: jieba ships vendored")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.delenv(retrieval.ENV_ZH_STOPWORDS, raising=False)
    yield


# -- C1 ---------------------------------------------------------------------

def test_c1_parse_tokenizer_branch_is_pure_and_normalised():
    assert retrieval.parse_tokenizer_branch(None) == ("bigram", None)
    assert retrieval.parse_tokenizer_branch("") == ("bigram", None)
    assert retrieval.parse_tokenizer_branch("  ") == ("bigram", None)
    assert retrieval.parse_tokenizer_branch("bigram") == ("bigram", None)
    assert retrieval.parse_tokenizer_branch(" BIGRAM ") == ("bigram", None)
    assert retrieval.parse_tokenizer_branch("jieba") == ("jieba", None)
    assert retrieval.parse_tokenizer_branch(" Jieba\t") == ("jieba", None)
    branch, warn = retrieval.parse_tokenizer_branch("bogus")
    assert branch == "bigram"
    assert warn == "invalid LEDGER_TOKENIZER_BRANCH 'bogus'; using bigram"


def test_c1_resolve_requires_importable_jieba(monkeypatch):
    assert retrieval.tokenizer_available() is True  # vendored jieba exists
    assert retrieval.resolve_tokenizer_branch("jieba") == ("jieba", None)
    assert retrieval.resolve_tokenizer_branch("") == ("bigram", None)
    monkeypatch.setattr(retrieval.b4a_tok, "load_jieba", lambda: None)
    branch, warn = retrieval.resolve_tokenizer_branch("jieba")
    assert branch == "bigram"
    assert warn == retrieval.JIEBA_UNAVAILABLE_WARNING
    assert ENV in warn and "not importable" in warn
    # invalid value still reports the invalid-value warning
    assert retrieval.resolve_tokenizer_branch("nope") == (
        "bigram", "invalid LEDGER_TOKENIZER_BRANCH 'nope'; using bigram"
    )


def test_c1_default_is_bigram_even_when_jieba_is_importable(monkeypatch):
    assert retrieval.tokenizer_available() is True
    assert retrieval.tokenizer_branch() == "bigram"
    index_fn, _query_fn = retrieval.tokenizers()
    assert index_fn is retrieval.b4a_tok.tokenize
    assert index_fn("部署日志") == retrieval.b4a_tok.tokenize("部署日志")
    monkeypatch.setenv(ENV, "jieba")
    assert retrieval.tokenizer_branch() == "jieba"
    assert retrieval.tokenizers()[0] is retrieval.b4a_tok.both_tokens
    monkeypatch.setenv(ENV, "bogus")
    assert retrieval.tokenizer_branch() == "bigram"
    assert retrieval.tokenizers()[0] is retrieval.b4a_tok.tokenize


def test_c1_store_branch_follows_env_default_bigram(tmp_path, monkeypatch):
    st = LedgerStore(tmp_path / "b.db")
    try:
        assert st._branch == "bigram"
        assert st.stats()["tokenizer"] == "bigram"
        assert st.stats()["tokenizer_branch"] == "bigram"
    finally:
        st.close()
    monkeypatch.setenv(ENV, "jieba")
    st2 = LedgerStore(tmp_path / "b2.db")
    try:
        assert st2._branch == "jieba"
        assert st2.stats()["tokenizer_branch"] == "jieba"
    finally:
        st2.close()


def test_c1_provider_config_warning_carries_branch_problems(tmp_path, monkeypatch):
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "prov.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path / "home"))

    def _stats():
        p = LedgerProvider()
        p.initialize("b7tb", hermes_home=str(tmp_path / "home"), platform="cli",
                     agent_context="primary")
        try:
            return json.loads(p.handle_tool_call("memory_stats", {}))
        finally:
            p.shutdown()

    assert _stats().get("config_warning") is None
    monkeypatch.setenv(ENV, "bogus")
    assert "LEDGER_TOKENIZER_BRANCH" in (_stats().get("config_warning") or "")
    monkeypatch.setenv(ENV, "jieba")
    monkeypatch.setattr(retrieval.b4a_tok, "load_jieba", lambda: None)
    warn = _stats().get("config_warning") or ""
    assert "LEDGER_TOKENIZER_BRANCH" in warn and "not importable" in warn


# -- C5 vendor --------------------------------------------------------------

def test_c5_vendored_jieba_layout_and_dict_sha():
    assert (VENDOR_JIEBA / "__init__.py").is_file()
    assert (VENDOR_JIEBA / "finalseg" / "__init__.py").is_file()
    digest = hashlib.sha256((VENDOR_JIEBA / "dict.txt").read_bytes()).hexdigest()
    assert digest == DICT_SHA256
    lic = (VENDOR_JIEBA / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in lic and "Sun Junyi" in lic
    notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert "jieba 0.42.1" in notice and "MIT" in notice


def test_c5_load_jieba_uses_vendored_copy_and_refuses_foreign(monkeypatch):
    mod = retrieval.load_jieba()
    assert mod is not None
    assert Path(mod.__file__).resolve().is_relative_to(VENDOR_JIEBA.resolve())
    assert retrieval.tokenizers("jieba")[0]("部署日志") == retrieval.b4a_tok.both_tokens("部署日志")
    # a jieba imported from elsewhere is never used silently
    class _Foreign:
        __file__ = "C:/site-packages/jieba/__init__.py"

    monkeypatch.setattr(retrieval.b4a_tok, "load_jieba", lambda: _Foreign())
    with pytest.raises(ImportError, match="foreign 'jieba' module"):
        retrieval.load_jieba()


# -- C2 retokenize job ------------------------------------------------------

def _seed(db: Path, n: int, branch: str = "bigram") -> None:
    st = LedgerStore(db, force_branch=branch)
    try:
        with st.batch():
            for i in range(n):
                st.add(kind="fact", tags=["project:p1"], text=f"部署 日志 条目 {i} k{i}")
    finally:
        st.close()


def test_c2_chunk_constant_and_invalid_target(tmp_path):
    assert RETOKENIZE_CHUNK == 200
    st = LedgerStore(tmp_path / "c2.db", force_branch="bigram")
    try:
        assert st.retokenize_status() is None
        with pytest.raises(ValueError):
            st.retokenize_branch("bogus")
    finally:
        st.close()


def test_c2_job_switch_resume_and_rollback(tmp_path, monkeypatch):
    db = tmp_path / "job.db"
    _seed(db, 40, "bigram")
    monkeypatch.setattr(store_mod, "RETOKENIZE_CHUNK", 10)
    st = LedgerStore(db, force_branch="bigram")
    try:
        job = st.retokenize_branch("jieba")
        assert st.retokenize_branch("jieba") is job  # idempotent while running
        assert job.total == 40 and job.target == "jieba"
        assert job.wait(30) is True and job.state == "done"
        assert job.done_count == job.total == 40
        status = st.retokenize_status()
        assert status == {"target": "jieba", "state": "done", "done": 40, "total": 40}
        with st._conn_lock:
            rows = st.conn.execute(
                "SELECT id, text, tokens, token_branch FROM memories"
            ).fetchall()
        index_fn, _ = retrieval.tokenizers("jieba")
        assert all(r["token_branch"] == "jieba" for r in rows)
        assert all(r["tokens"] == " ".join(index_fn(r["text"])) for r in rows)
        # second run with the same target has nothing left to do
        job2 = st.retokenize_branch("jieba")
        assert job2.total == 0 and job2.state == "done"
        # rollback symmetric
        rb = st.retokenize_branch("bigram")
        assert rb.wait(30) is True and rb.state == "done" and rb.total == 40
        idx_b, _ = retrieval.tokenizers("bigram")
        with st._conn_lock:
            rows2 = st.conn.execute("SELECT text, tokens, token_branch FROM memories").fetchall()
        assert all(r["token_branch"] == "bigram" for r in rows2)
        assert all(r["tokens"] == " ".join(idx_b(r["text"])) for r in rows2)
    finally:
        st.close()


def test_c2_cancel_stops_at_chunk_boundary_and_leaves_consistent_rows(tmp_path, monkeypatch):
    db = tmp_path / "cancel.db"
    _seed(db, 60, "bigram")
    monkeypatch.setattr(store_mod, "RETOKENIZE_CHUNK", 10)
    st = LedgerStore(db, force_branch="bigram")
    orig_tokenizers = retrieval.tokenizers
    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_tokenizers(force=None):
        index_fn, query_fn = orig_tokenizers(force)

        def slow(text):
            calls["n"] += 1
            if calls["n"] == 1:
                started.set()
            release.wait(5.0)
            return index_fn(text)

        return slow, query_fn

    try:
        monkeypatch.setattr(retrieval, "tokenizers", slow_tokenizers)
        job = st.retokenize_branch("jieba")
        assert started.wait(10.0)
        job.cancel()
        release.set()
        assert job.wait(30) is True
        assert job.state == "cancelled"
        assert 0 < job.done_count < 60
        with st._conn_lock:
            rows = st.conn.execute("SELECT text, tokens, token_branch FROM memories").fetchall()
        idx_j, _ = orig_tokenizers("jieba")
        idx_b, _ = orig_tokenizers("bigram")
        for r in rows:
            if r["token_branch"] == "jieba":
                assert r["tokens"] == " ".join(idx_j(r["text"]))
            else:
                assert r["token_branch"] == "bigram"
                assert r["tokens"] == " ".join(idx_b(r["text"]))
        migrated = sum(1 for r in rows if r["token_branch"] == "jieba")
        assert migrated == job.done_count
        # resume completes the rest
        monkeypatch.setattr(retrieval, "tokenizers", orig_tokenizers)
        job3 = st.retokenize_branch("jieba")
        assert job3.wait(30) is True and job3.state == "done"
        assert job3.total == 60 - migrated
    finally:
        release.set()
        st.close()


def test_c2_provider_stats_exposes_retokenize(tmp_path, monkeypatch):
    from adapter.provider import LedgerProvider

    monkeypatch.setenv("HERMES_MEMORY_DB", str(tmp_path / "p.db"))
    monkeypatch.setenv("HERMES_MEMORY_HOME", str(tmp_path / "home"))
    p = LedgerProvider()
    p.initialize("b7tb2", hermes_home=str(tmp_path / "home"), platform="cli",
                 agent_context="primary")
    try:
        stats = json.loads(p.handle_tool_call("memory_stats", {}))
        assert "retokenize" in stats
        assert stats["retokenize"] is None or isinstance(stats["retokenize"], dict)
    finally:
        p.shutdown()


# -- C3 obs tokenizer_branch ------------------------------------------------

def _ev(**kw):
    from datetime import datetime, timezone

    base = dict(now=datetime.now(timezone.utc), session="s1", query="部署 日志",
                selected=[], result=None)
    base.update(kw)
    return obs_model.build_event(**base)


def test_c3_build_event_records_branch_and_forces_short_circuit_blank():
    ev = _ev(tokenizer_branch="jieba")
    assert ev.impl == ""
    assert ev.tokenizer_branch == "jieba"
    ev_sc = _ev(query="[discussion: x]", matched_prefix="[discussion:",
                tokenizer_branch="jieba")
    assert ev_sc.tokenizer_branch == ""
    assert obs_model.normalize_tokenizer_branch("garbage") == ""
    assert obs_model.normalize_tokenizer_branch("bigram") == "bigram"
    assert obs_model.normalize_tokenizer_branch("JIEBA") == ""  # strict domain
    ev_bad = _ev(query="q", tokenizer_branch="garbage")
    assert ev_bad.tokenizer_branch == ""
    assert "tokenizer_branch" in obs_model.ROW_COLUMNS
    assert ev.to_row()[obs_model.ROW_COLUMNS.index("tokenizer_branch")] == "jieba"
    # round-trip through row_to_event
    again = obs_model.row_to_event(dict(zip(obs_model.ROW_COLUMNS, ev.to_row())))
    assert again.tokenizer_branch == "jieba"


def test_c6_jieba_corpus_missing_excludes_cross_boundary_bigram_slices(tmp_path, monkeypatch):
    """C6: on the jieba branch corpus_missing holds the jieba WORDS only.

    Fixed short sentence: the corpus row is "部署日志检索"; the query
    "部署日志检索管道参数" is cut by jieba into 部署/日志/检索/管道/参数, so the
    only gaps are ("管道", "参数"). A bigram-style query would instead report
    the cross-boundary slices 索管 / 道参 as missing — they must never appear.
    """
    monkeypatch.setenv(ENV, "jieba")
    st = LedgerStore(tmp_path / "c6.db")
    try:
        with st.batch():
            st.add(kind="fact", tags=["project:p1"], text="部署日志检索")
        st.prepare(warm_wait_ms=4000, detail=True)
        assert st._branch == "jieba"
        assert st.corpus_missing("部署日志检索") == ()
        assert st.corpus_missing("部署日志检索管道参数") == ("管道", "参数")
        missing_sentence = st.corpus_missing("量子纠缠计算")
        assert missing_sentence == ("量子", "纠缠", "计算")
        for cross_boundary in ("子纠", "缠计", "索管", "道参"):
            assert cross_boundary not in missing_sentence
            assert cross_boundary not in st.corpus_missing("部署日志检索管道参数")
    finally:
        st.close()


def test_c2_entry_cancel_stops_job_at_next_chunk_boundary(tmp_path, monkeypatch):
    """C2: entry.cancel (prewarm/release cancel event) stops the job too.

    The job must end as 'cancelled' (never 'done' / 'failed'), leave the
    un-migrated rows on the old branch and stay resumable.
    """
    db = tmp_path / "entry_cancel.db"
    _seed(db, 60, "bigram")
    monkeypatch.setattr(store_mod, "RETOKENIZE_CHUNK", 10)
    st = LedgerStore(db, force_branch="bigram")
    orig_tokenizers = retrieval.tokenizers

    def slow_tokenizers(force=None):
        index_fn, query_fn = orig_tokenizers(force)

        def slow(text):
            time.sleep(0.003)
            return index_fn(text)

        return slow, query_fn

    try:
        monkeypatch.setattr(retrieval, "tokenizers", slow_tokenizers)
        job = st.retokenize_branch("jieba")
        deadline = time.time() + 10.0
        while job.state == "running" and job.done_count < 10 and time.time() < deadline:
            time.sleep(0.005)
        st._entry.cancel.set()
        deadline = time.time() + 3.0
        while job.state == "running" and time.time() < deadline:
            time.sleep(0.01)
        assert job.state == "cancelled"
        assert 0 < job.done_count < job.total
        with st._conn_lock:
            rows = st.conn.execute("SELECT token_branch FROM memories").fetchall()
        migrated = sum(1 for r in rows if r["token_branch"] == "jieba")
        assert migrated == job.done_count
        assert migrated < 60
    finally:
        monkeypatch.setattr(retrieval, "tokenizers", orig_tokenizers)
        st.close()
    st2 = LedgerStore(db, force_branch="bigram")
    try:
        job2 = st2.retokenize_branch("jieba")
        assert job2.wait(30) is True and job2.state == "done"
        with st2._conn_lock:
            rows = st2.conn.execute("SELECT token_branch FROM memories").fetchall()
        assert all(r["token_branch"] == "jieba" for r in rows)
    finally:
        st2.close()


def test_c2_close_cancels_running_job_and_store_resumes(tmp_path, monkeypatch):
    """O3: close() cancels an active retokenize job before dropping the conn.

    Job ends as 'cancelled' (not 'failed'), rows stay consistent, and a new
    store on the same db resumes the switch to completion.
    """
    db = tmp_path / "close_job.db"
    _seed(db, 80, "bigram")
    monkeypatch.setattr(store_mod, "RETOKENIZE_CHUNK", 10)
    st = LedgerStore(db, force_branch="bigram")
    orig_tokenizers = retrieval.tokenizers

    def slow_tokenizers(force=None):
        index_fn, query_fn = orig_tokenizers(force)

        def slow(text):
            time.sleep(0.003)
            return index_fn(text)

        return slow, query_fn

    try:
        monkeypatch.setattr(retrieval, "tokenizers", slow_tokenizers)
        job = st.retokenize_branch("jieba")
        deadline = time.time() + 10.0
        while job.state == "running" and job.done_count < 10 and time.time() < deadline:
            time.sleep(0.005)
        st.close()
        assert job.wait(10.0) is True
        assert job.state == "cancelled", f"close() must cancel, not fail: {job.state} {job.error}"
        assert job.done_count < job.total
    finally:
        monkeypatch.setattr(retrieval, "tokenizers", orig_tokenizers)
    st2 = LedgerStore(db, force_branch="bigram")
    try:
        job2 = st2.retokenize_branch("jieba")
        assert job2.wait(30) is True and job2.state == "done"
        idx_j, _ = orig_tokenizers("jieba")
        with st2._conn_lock:
            rows = st2.conn.execute("SELECT text, tokens, token_branch FROM memories").fetchall()
        assert all(r["token_branch"] == "jieba" for r in rows)
        assert all(r["tokens"] == " ".join(idx_j(r["text"])) for r in rows)
    finally:
        st2.close()
