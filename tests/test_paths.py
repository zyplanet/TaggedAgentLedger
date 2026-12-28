import pytest


def test_paths_env_override_and_default_untouched(tmp_path, monkeypatch):
    from core.paths import ENV_DB, ENV_HOME, backup_paths, default_home, resolve_db_path

    monkeypatch.delenv(ENV_DB, raising=False)
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "home"))
    assert resolve_db_path() == tmp_path / "home" / "ledger.db"

    monkeypatch.setenv(ENV_DB, str(tmp_path / "explicit.db"))
    assert resolve_db_path() == tmp_path / "explicit.db"
    # explicit beats env
    assert resolve_db_path(tmp_path / "arg.db") == tmp_path / "arg.db"

    monkeypatch.delenv(ENV_DB, raising=False)
    monkeypatch.delenv(ENV_HOME, raising=False)
    assert resolve_db_path() == default_home() / "ledger.db"


_MARKER_COLUMNS = ("text", "content")


def scan_marker_rows(real):
    """Count pytest-marker rows in the real store without binding a schema.

    Returns (column, hits, columns): ``column`` is the body column dispatched
    from ``PRAGMA table_info(memories)`` (``text`` preferred, then ``content``
    for the company fork); ``None`` when the schema is unrecognised. Only the
    whitelisted literal column names ever reach SQL.
    """
    import sqlite3

    conn = sqlite3.connect(f"file:{real}?mode=ro", uri=True)
    try:
        cols = [
            str(r[1])
            for r in conn.execute("PRAGMA table_info(memories)").fetchall()
        ]
        column = next((c for c in _MARKER_COLUMNS if c in set(cols)), None)
        if column is None:
            return None, None, cols
        hits = conn.execute(
            f'SELECT COUNT(*) FROM memories WHERE "{column}" LIKE ?',
            ("%pytest-marker-%",),
        ).fetchone()[0]
        return column, int(hits), cols
    finally:
        conn.close()


def test_tests_are_redirected_away_from_the_real_default_store(tmp_path):
    """The real store legitimately exists on an activated machine (live profile),
    so the invariant is that the test session resolves *away* from it and no
    pytest fixture marker ever lands in the real ledger."""
    import pytest

    from core.paths import default_home, resolve_db_path

    real = default_home() / "ledger.db"
    assert resolve_db_path() != real
    assert resolve_db_path().parent == tmp_path
    if not real.exists():
        return
    column, hits, cols = scan_marker_rows(real)
    if column is None:
        pytest.skip(
            f"unrecognised memories schema at {real} (columns={cols}); leak assertion skipped"
        )
    assert hits == 0, f"pytest fixture rows leaked into the real store at {real}"


def _seed_db(path, rows):
    import sqlite3

    conn = sqlite3.connect(str(path))
    try:
        for ddl in rows:
            conn.execute(ddl)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("column", ["text", "content"])
def test_scan_marker_rows_dispatches_schema_column(tmp_path, column):
    db = tmp_path / f"{column}.db"
    _seed_db(db, [
        f"CREATE TABLE memories (id INTEGER PRIMARY KEY, {column} TEXT)",
        f"INSERT INTO memories ({column}) VALUES ('clean row')",
    ])
    got_col, hits, cols = scan_marker_rows(db)
    assert got_col == column
    assert hits == 0
    assert column in cols
    _seed_db(db, [f"INSERT INTO memories ({column}) VALUES ('pytest-marker-1')"])
    got_col, hits, _cols = scan_marker_rows(db)
    assert got_col == column
    assert hits == 1  # leak is detected, not masked


def test_scan_marker_rows_unrecognised_schema_returns_none(tmp_path):
    db = tmp_path / "no_table.db"
    _seed_db(db, ["CREATE TABLE something_else (id INTEGER PRIMARY KEY)"])
    got_col, hits, cols = scan_marker_rows(db)
    assert got_col is None and hits is None and cols == []
