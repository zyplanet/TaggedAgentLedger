import sqlite3

import pytest

from core.taxonomy import (
    KINDS,
    TaxonomyError,
    build_tags,
    content_hash,
    match_tag,
    normalize_kind,
    normalize_tags,
    tag_clause,
    tag_clause_params,
)


def test_kind_has_no_default_and_must_be_whitelisted():
    with pytest.raises(TaxonomyError):
        normalize_kind(None)
    with pytest.raises(TaxonomyError):
        normalize_kind("")
    with pytest.raises(TaxonomyError):
        normalize_kind("note")
    for kind in KINDS:
        assert normalize_kind(kind.upper()) == kind


def test_tags_mandatory():
    with pytest.raises(TaxonomyError):
        normalize_tags(None)
    with pytest.raises(TaxonomyError):
        normalize_tags([])
    with pytest.raises(TaxonomyError):
        normalize_tags(["   "])
    with pytest.raises(TaxonomyError):
        normalize_tags("")
    assert normalize_tags(["Project:Foo", "project:foo", "topic:Bar"]) == (
        "project:foo",
        "topic:bar",
    )


def test_build_tags_is_deterministic():
    assert build_tags(project="P1", profile="dev", session="S1", topics=["topic:x"]) == (
        "project:p1",
        "profile:dev",
        "session:s1",
        "topic:x",
    )


def test_content_hash_normalizes_case_and_whitespace():
    assert content_hash("Hello   World\n") == content_hash("hello world")
    assert content_hash("a") != content_hash("a b")


def test_store_write_rejects_missing_kind_or_tags(store, db_path):
    with pytest.raises(TaxonomyError):
        store.add(kind=None, tags=["project:p"], text="x")  # type: ignore[arg-type]
    with pytest.raises(TaxonomyError):
        store.add(kind="fact", tags=None, text="x")  # type: ignore[arg-type]
    with pytest.raises(TaxonomyError):
        store.add(kind="fact", tags=[], text="x")
    with pytest.raises(TypeError):
        store.add(tags=["project:p"], text="x")  # kind is a required keyword
    assert store.count() == 0

    # DB-level backstop: a raw insert bypassing the facade still fails.
    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO memories (id, kind, text, tags, source, known_from,"
                " content_hash, created_at) VALUES"
                " ('r1', 'fact', 'x', '', 'tool', 'now', 'h', 'now')"
            )
    finally:
        conn.close()


def test_four_way_like_tag_clause_avoids_prefix_collision(store):
    from core.store import LedgerStore

    store.add(kind="fact", tags=["project:sess-short-extension"], text="长 id 的行")
    store.add(kind="fact", tags=["project:sess-short"], text="短 id 的行")
    sql = f"SELECT id, text FROM memories WHERE {tag_clause()}"
    rows = store.conn.execute(sql, tag_clause_params("project:sess-short")).fetchall()
    assert [r["text"] for r in rows] == ["短 id 的行"]
    # middle position must match too: profile:x project:y session:z
    mid = store.add(
        kind="fact", tags=["profile:p", "project:sess-short", "session:s"], text="居中形态"
    )
    rows = store.conn.execute(sql, tag_clause_params("project:sess-short")).fetchall()
    assert {r["text"] for r in rows} == {"短 id 的行", "居中形态"}
    assert match_tag(mid.tag_string, "project:sess-short")
    assert not match_tag("profile:x project:sess-short-x", "project:sess-short")
