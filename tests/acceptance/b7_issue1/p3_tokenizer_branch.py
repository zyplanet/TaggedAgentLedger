"""Probe C1 — explicit tokenizer branch, default bigram, warnings (contract §4 C1).

Checks:
  C1-0   prerequisites: retrieval.parse_tokenizer_branch / resolve_tokenizer_branch
  C1-1   parse_tokenizer_branch pure function: None/"" -> (bigram, None);
         bigram / jieba (case/whitespace insensitive) -> that branch; anything
         else -> (bigram, warning naming LEDGER_TOKENIZER_BRANCH)
  C1-2   resolve_tokenizer_branch: jieba importable -> (jieba, None); jieba
         unimportable -> (bigram, warning)
  C1-3   env semantics with jieba importable:
         unset -> tokenizer_branch()=='bigram', tokenizers()[0] is the bigram
         tokenizer (== b4a_tok.tokenize, NOT both_tokens), store.branch=='bigram';
         env=jieba -> branch jieba, tokens == both_tokens; env=bogus -> bigram
  C1-4   provider initialize: config_warning None when unset; contains
         LEDGER_TOKENIZER_BRANCH for bogus and for jieba-not-importable
  C1-5   tests/test_b7_tokenizer_branch.py exists and passes (subprocess pytest)

Run:  python3 tests/acceptance/b7_issue1/p3_tokenizer_branch.py [--json OUT]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json, reset_retrieval_caches  # noqa: E402

sys.path.insert(0, str(ROOT))

ENV = "LEDGER_TOKENIZER_BRANCH"


def _load_search_config():
    from adapter import provider as prov

    fn = getattr(prov, "_load_search_config", None)
    return fn


def _provider_stats(tmp: Path, env_value: str | None, *, hide_jieba: bool = False) -> dict:
    """Initialize a LedgerProvider in an isolated db/home and return memory_stats."""
    try:
        import agent.memory_provider  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"agent.memory_provider not importable: {exc}") from exc
    from adapter.provider import LedgerProvider

    saved = {k: os.environ.get(k) for k in (ENV, "HERMES_MEMORY_DB", "HERMES_MEMORY_HOME")}
    home = tmp / f"home_{env_value or 'unset'}_{'nojieba' if hide_jieba else 'jieba'}" / "profiles" / "dev"
    home.mkdir(parents=True, exist_ok=True)
    os.environ["HERMES_MEMORY_DB"] = str(tmp / f"p_{env_value or 'unset'}_{hide_jieba}.db")
    os.environ["HERMES_MEMORY_HOME"] = str(home)
    if env_value is None:
        os.environ.pop(ENV, None)
    else:
        os.environ[ENV] = env_value
    reset_retrieval_caches()
    from core import retrieval

    orig_load = None
    if hide_jieba:
        orig_load = retrieval.b4a_tok.load_jieba
        retrieval.b4a_tok.load_jieba = lambda: None
    try:
        p = LedgerProvider()
        p.initialize(
            "b7i1c1",
            hermes_home=str(home),
            platform="cli",
            agent_context="primary",
            agent_workspace="hermes",
            cwd=str(tmp),
            resumed=False,
            message_count=0,
        )
        if callable(getattr(p, "stats", None)):
            stats = p.stats()
        else:
            out = p.handle_tool_call("memory_stats", {})
            stats = json.loads(out) if isinstance(out, str) else out
        return stats
    finally:
        if orig_load is not None:
            retrieval.b4a_tok.load_jieba = orig_load
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reset_retrieval_caches()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p3_tokenizer_branch")

    from core import retrieval
    from core.store import LedgerStore

    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p3_"))
    delivered = hasattr(retrieval, "parse_tokenizer_branch") and hasattr(
        retrieval, "resolve_tokenizer_branch"
    )
    if not delivered:
        rec.red("C1-0", "retrieval.parse_tokenizer_branch / resolve_tokenizer_branch missing (C1 not delivered)")
        _finish(rec, json_out)
        return 0
    if retrieval.tokenizer_available() is not True:
        rec.red("C1-0b", "jieba not importable: run with system python3 (jieba 0.42.1)")
        _finish(rec, json_out)
        return 0

    # ---- C1-1 parse_tokenizer_branch ---------------------------------------
    parse = retrieval.parse_tokenizer_branch
    cases = [
        (None, "bigram", None),
        ("", "bigram", None),
        ("bigram", "bigram", None),
        ("jieba", "jieba", None),
        ("BIGRAM", "bigram", None),
        (" jieba ", "jieba", None),
    ]
    bad = []
    for raw, want_branch, want_warn_none in cases:
        got = parse(raw)
        if not isinstance(got, tuple) or len(got) != 2:
            bad.append((raw, got, "not a 2-tuple"))
            continue
        branch, warn = got
        if branch != want_branch or (want_warn_none is None) != (warn is None):
            bad.append((raw, got, f"want ({want_branch}, None)"))
    rec.check("C1-1a", not bad, f"parse normalisation cases: {bad or 'all ok'}")
    branch, warn = parse("bogus")
    rec.check(
        "C1-1b",
        branch == "bigram" and isinstance(warn, str) and "invalid" in warn and ENV in warn,
        f"parse('bogus') = ({branch!r}, {warn!r})",
    )

    # ---- C1-2 resolve_tokenizer_branch -------------------------------------
    rec.check(
        "C1-2a",
        retrieval.resolve_tokenizer_branch("jieba") == ("jieba", None)
        and retrieval.resolve_tokenizer_branch("") == ("bigram", None)
        and retrieval.resolve_tokenizer_branch("jieba")[1] is None,
        f"resolve: jieba={retrieval.resolve_tokenizer_branch('jieba')!r} "
        f"empty={retrieval.resolve_tokenizer_branch('')!r}",
    )
    orig_load = retrieval.b4a_tok.load_jieba
    retrieval.b4a_tok.load_jieba = lambda: None
    try:
        got = retrieval.resolve_tokenizer_branch("jieba")
    finally:
        retrieval.b4a_tok.load_jieba = orig_load
    rec.check(
        "C1-2b",
        isinstance(got, tuple) and got[0] == "bigram" and isinstance(got[1], str)
        and ENV in got[1] and "not importable" in got[1],
        f"resolve('jieba') without jieba = {got!r}",
    )

    # ---- C1-3 env semantics -------------------------------------------------
    from brain4agent import tokenize as b4a_tok

    sample = "这个项目的延迟上限是多少"
    saved_env = os.environ.get(ENV)

    def _set_env(v):
        if v is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = v
        reset_retrieval_caches()

    try:
        _set_env(None)
        env_branch_unset = retrieval.tokenizer_branch()
        index_fn, _q = retrieval.tokenizers()
        toks_unset = index_fn(sample)
        db_a = tmp / "c1_unset.db"
        st_a = LedgerStore(db_a)
        try:
            branch_a = getattr(st_a, "branch", None)
            stat_tok_a = st_a.stats().get("tokenizer")
        finally:
            st_a.close()
        rec.check(
            "C1-3a",
            env_branch_unset == "bigram"
            and toks_unset == b4a_tok.tokenize(sample)
            and toks_unset != b4a_tok.both_tokens(sample)
            and branch_a == "bigram" and stat_tok_a == "bigram",
            f"env unset (jieba importable): tokenizer_branch={env_branch_unset!r} "
            f"store.branch={branch_a!r} stats.tokenizer={stat_tok_a!r} "
            f"tokens==tokenize:{toks_unset == b4a_tok.tokenize(sample)} "
            f"tokens==both:{toks_unset == b4a_tok.both_tokens(sample)}",
        )

        _set_env("jieba")
        env_branch_jieba = retrieval.tokenizer_branch()
        index_fn, _q = retrieval.tokenizers()
        toks_jieba = index_fn(sample)
        st_b = LedgerStore(tmp / "c1_jieba.db")
        try:
            branch_b = getattr(st_b, "branch", None)
        finally:
            st_b.close()
        rec.check(
            "C1-3b",
            env_branch_jieba == "jieba"
            and toks_jieba == b4a_tok.both_tokens(sample)
            and branch_b == "jieba",
            f"env=jieba: tokenizer_branch={env_branch_jieba!r} store.branch={branch_b!r} "
            f"tokens==both_tokens:{toks_jieba == b4a_tok.both_tokens(sample)}",
        )

        _set_env("bogus")
        rec.check(
            "C1-3c",
            retrieval.tokenizer_branch() == "bigram"
            and retrieval.tokenizers()[0](sample) == b4a_tok.tokenize(sample),
            f"env=bogus -> bigram (branch={retrieval.tokenizer_branch()!r})",
        )
    finally:
        if saved_env is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = saved_env
        reset_retrieval_caches()

    # ---- C1-4 provider config_warning ---------------------------------------
    try:
        stats_unset = _provider_stats(tmp, None)
        warn_unset = stats_unset.get("config_warning")
        rec.check("C1-4a", warn_unset is None, f"env unset config_warning={warn_unset!r}")

        stats_bogus = _provider_stats(tmp, "bogus")
        warn_bogus = stats_bogus.get("config_warning")
        rec.check(
            "C1-4b",
            isinstance(warn_bogus, str) and ENV in warn_bogus,
            f"env=bogus config_warning={warn_bogus!r}",
        )

        stats_nj = _provider_stats(tmp, "jieba", hide_jieba=True)
        warn_nj = stats_nj.get("config_warning")
        rec.check(
            "C1-4c",
            isinstance(warn_nj, str) and ENV in warn_nj and "not importable" in warn_nj,
            f"env=jieba w/o jieba config_warning={warn_nj!r}",
        )
    except Exception as exc:  # noqa: BLE001
        rec.red("C1-4", f"provider config_warning check could not run: {type(exc).__name__}: {exc}")

    # ---- C1-5 dev's C1 test file exists and passes --------------------------
    test_file = ROOT / "tests" / "test_b7_tokenizer_branch.py"
    if not test_file.exists():
        rec.red("C1-5", f"{test_file.name} missing (contract C1 asserts list)")
    else:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/test_b7_tokenizer_branch.py", "-q"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=300,
        )
        tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-1:] or [""]
        rec.check("C1-5", proc.returncode == 0, f"pytest test_b7_tokenizer_branch.py rc={proc.returncode}: {tail[0]}")

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p3_tokenizer_branch", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
