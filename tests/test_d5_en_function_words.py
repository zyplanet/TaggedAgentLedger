"""D5: English closed-class function-word filter on the bigram query side."""

from __future__ import annotations

import os

import pytest

from core import retrieval
from core.store import LedgerStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("LEDGER_EN_STOPWORDS", raising=False)
    s = LedgerStore(tmp_path / "ledger.db", force_branch="bigram")
    yield s
    s.close()


def test_only_closed_class_words_are_in_the_table():
    assert "the" in retrieval.EN_FUNCTION_WORDS and "and" in retrieval.EN_FUNCTION_WORDS
    forbidden = {
        "in", "on", "off", "out", "up", "down", "no", "not", "per", "via", "all", "any",
        "some", "so", "just", "too", "more", "most", "only", "very", "own", "same", "each",
        "few", "other", "both", "set", "get", "add", "top", "key", "log", "new", "old",
        "use", "run", "test", "id", "map", "net", "max", "min", "num", "var", "err", "ok",
    }
    leaked = forbidden & retrieval.EN_FUNCTION_WORDS
    assert not leaked, f"engineering real words must stay out of the table: {sorted(leaked)}"


def test_closed_class_words_are_filtered_and_case_insensitive():
    _idx, q = retrieval.tokenizers("bigram")
    text = "The AND Is it do does can he she are were be has have will would should could"
    assert q(text) == []
    # real words survive, including the forbidden-list engineering words
    kept = q("in on off per log in the error")
    assert kept == ["in", "on", "off", "per", "log", "in", "error"]


def test_index_side_keeps_every_token():
    idx, _q = retrieval.tokenizers("bigram")
    tokens = idx("The AND Is cache")
    assert "the" in tokens and "and" in tokens and "is" in tokens and "cache" in tokens


def test_jieba_branch_is_untouched():
    idx, q = retrieval.tokenizers("jieba")
    # index side is the vendored tokenizer object itself (untouched)
    assert idx is retrieval.b4a_tok.both_tokens
    # query side is wrapped by the ZH filter, which is the identity for any
    # pure-EN query (no ZH stopword can match), so EN behaviour is unchanged.
    text = "what is the log in error"
    assert q(text) == retrieval.b4a_tok.query_tokens(text)


def test_env_zero_restores_raw_bigram_query(monkeypatch):
    _idx, q = retrieval.tokenizers("bigram")
    text = "the and is error"
    monkeypatch.setenv("LEDGER_EN_STOPWORDS", "0")
    assert q(text) == retrieval.b4a_tok.tokenize(text)
    monkeypatch.delenv("LEDGER_EN_STOPWORDS")
    assert q(text) == ["error"]


def test_store_query_with_function_words_still_matches(store):
    doc = store.add(kind="fact", tags=["project:p"], text="log in error handling 的说明")
    res = store.search("what is the log in error", limit=5)
    assert [e.memory_id for e in res.evidence] == [doc.id]
    # engineering words were not dropped from the query
    doc2 = store.add(kind="fact", tags=["project:p"], text="per token 的预算上限")
    assert store.search("the per token budget", limit=5).evidence[0].memory_id == doc2.id


def test_query_of_only_function_words_is_empty_not_an_error(store):
    store.add(kind="fact", tags=["project:p"], text="the and is something")
    res = store.search("the and is what", limit=5)
    assert res.evidence == []
