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


def test_tests_are_redirected_away_from_the_real_default_store(tmp_path):
    """The real store legitimately exists on an activated machine (live profile),
    so the invariant is that the test session resolves *away* from it and no
    pytest fixture marker ever lands in the real ledger."""
    import sqlite3

    from core.paths import default_home, resolve_db_path

    real = default_home() / "ledger.db"
    assert resolve_db_path() != real
    assert resolve_db_path().parent == tmp_path
    if not real.exists():
        return
    conn = sqlite3.connect(f"file:{real}?mode=ro", uri=True)
    try:
        hits = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE text LIKE '%pytest-marker-%'"
        ).fetchone()[0]
        assert hits == 0, f"pytest fixture rows leaked into the real store at {real}"
    finally:
        conn.close()
