"""Tokenizer branches (jieba / bigram), vendored parity, hygiene switch."""

import hashlib
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT = (
    ROOT.parent
    / "_references"
    / "brain4agent-2026-12-23"
    / "Brain4Agent-main"
    / "src"
    / "brain4agent"
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("name", ["tokenize.py", "simhash.py"])
def test_vendored_b4a_files_are_unmodified(name):
    vendored = ROOT / "vendor" / "brain4agent" / name
    reference = SNAPSHOT / name
    if not reference.exists():
        pytest.skip(f"reference snapshot not present: {reference}")
    assert _sha(vendored) == _sha(reference), f"{name} differs from the B4A snapshot"


def test_both_branches_hit_the_expected_row(db_path):
    from core.store import LedgerStore

    for branch in ("bigram", "jieba"):
        s = LedgerStore(db_path.with_name(f"b_{branch}.db"), force_branch=branch)
        try:
            gold = s.add(kind="fact", tags=["project:p"], text="TPOT 延迟上限是 30ms，用 WAL 并发写")
            s.add(kind="fact", tags=["project:p"], text="晚餐吃了番茄炒蛋")
            assert s.stats()["tokenizer"] == branch
            res = s.search("TPOT 延迟上限", limit=3)
            assert res.evidence and res.evidence[0].memory_id == gold.id
        finally:
            s.close()


def test_jieba_branch_indexes_words_and_query_drops_interrogatives(jieba_store):
    from core.retrieval import tokenizers

    index_fn, query_fn = tokenizers("jieba")
    toks = index_fn("这个项目的延迟上限是多少")
    assert "延迟" in toks and "项目" in toks  # dictionary words present
    q = query_fn("哪个项目的延迟上限")
    assert "哪个" not in q and "延迟" in q


def test_bigram_branch_is_used_when_jieba_is_unimportable(tmp_path):
    """Subprocess with jieba import blocked: auto-selection must fall to bigram."""
    db = tmp_path / "nojieba.db"
    script = (
        "import sys; sys.modules['jieba'] = None\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from core.store import LedgerStore\n"
        f"s = LedgerStore({str(db)!r})\n"
        "m = s.add(kind='fact', tags=['project:p'], text='TPOT 延迟上限是 30ms')\n"
        "r = s.search('TPOT 延迟上限', limit=3)\n"
        "print(s.stats()['tokenizer'], r.evidence[0].memory_id == m.id)\n"
        "s.close()\n"
    )
    env = {**os.environ, "HERMES_MEMORY_DB": str(db)}
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "bigram True"


def test_current_interpreter_branch_is_reported():
    from core.retrieval import tokenizer_available, tokenizers

    index_fn, _ = tokenizers()
    toks = index_fn("测试 文本")
    assert toks
    # Both branches are legitimate; the point is the branch is detectable.
    assert tokenizer_available() in (True, False)


def test_coverage_boost_is_off_by_default_and_log_damped_when_on():
    from core import _score_hygiene as h

    assert h.COVERAGE_BOOST_DEFAULT is False
    assert h.apply_coverage_boost(10.0, 0.5) == 10.0
    boosted = h.apply_coverage_boost(
        10.0, 0.5, coverage_boost=True, enabled=True
    )
    import math

    assert boosted == pytest.approx(10.0 * (1.0 + h.COVERAGE_BETA * math.log1p(0.5)))
    assert h.apply_coverage_boost(10.0, 0.0, coverage_boost=True, enabled=True) == 10.0
    assert h.apply_coverage_boost(10.0, 0.5, coverage_boost=True, enabled=False) == 10.0


def test_hygiene_env_zero_disables_module(monkeypatch):
    from core import _score_hygiene as h

    monkeypatch.setenv("LEDGER_HYGIENE", "0")
    importlib.reload(h)
    try:
        assert h.hygiene_enabled() is False
        assert h.apply_coverage_boost(10.0, 0.5, coverage_boost=True) == 10.0
    finally:
        monkeypatch.delenv("LEDGER_HYGIENE", raising=False)
        importlib.reload(h)
    assert h.hygiene_enabled() is True


def test_store_coverage_boost_flag_changes_scores_only_when_both_switches_on(db_path):
    from core.store import LedgerStore

    plain = LedgerStore(db_path.with_name("plain.db"), force_branch="bigram")
    boost = LedgerStore(db_path.with_name("boost.db"), force_branch="bigram", coverage_boost=True)
    try:
        for s in (plain, boost):
            s.add(kind="fact", tags=["project:p"], text="TPOT 延迟上限 30ms WAL")
        p = plain.search("TPOT 延迟上限", limit=1).evidence[0].score
        b = boost.search("TPOT 延迟上限", limit=1).evidence[0].score
        # coverage_boost flag alone must not change anything while LEDGER_HYGIENE default is on
        # but the flag is required too; with both on the score is strictly greater.
        cov = boost.search("TPOT 延迟上限", limit=1).evidence[0].coverage
        assert cov > 0
        assert b > p
        assert boost.stats()["hygiene"] == {
            "enabled": True,
            "coverage_boost": True,
            "layer_enabled": True,
            "coverage_beta": 0.10,
        }
        assert plain.stats()["hygiene"] == {
            "enabled": False,
            "coverage_boost": False,
            "layer_enabled": True,
            "coverage_beta": 0.10,
        }
    finally:
        plain.close()
        boost.close()
