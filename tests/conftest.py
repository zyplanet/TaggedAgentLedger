"""Shared fixtures.

Every test runs with ``HERMES_MEMORY_DB`` redirected into ``tmp_path``. The
default store (``%LOCALAPPDATA%\\hermes-memory\\ledger.db``) is never touched;
``test_paths.py`` asserts that contract instead of trusting it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.paths import ENV_DB, ENV_HOME, default_home  # noqa: E402

_APPDATA = os.environ.get("LOCALAPPDATA") or str(Path.home())
HERMES_AGENT = Path(
    os.environ.get("HERMES_AGENT_DIR", str(Path(_APPDATA) / "hermes" / "hermes-agent"))
)
if HERMES_AGENT.is_dir() and str(HERMES_AGENT) not in sys.path:
    sys.path.append(str(HERMES_AGENT))


@pytest.fixture(autouse=True)
def isolated_memory_env(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_DB, str(tmp_path / "ledger.db"))
    monkeypatch.setenv(ENV_HOME, str(tmp_path))
    yield


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / "ledger.db"


@pytest.fixture
def store(db_path):
    from core.store import LedgerStore

    s = LedgerStore(db_path, force_branch="bigram")
    yield s
    s.close()


@pytest.fixture
def jieba_store(db_path):
    from core.store import LedgerStore

    s = LedgerStore(db_path, force_branch="jieba")
    yield s
    s.close()


def real_default_path() -> Path:
    return default_home() / "ledger.db"
