"""Probe C3 — recall_event.tokenizer_branch additive column + health distribution
(contract §4 C3).

Checks:
  C3-0   prerequisites (model ROW_COLUMNS / normalize_tokenizer_branch)
  C3-1   fresh sidecar: tokenizer_branch TEXT NOT NULL DEFAULT '' appended after
         impl; outcome CHECK unchanged; schema_version stays 1; obs_daily has no
         new column
  C3-2   old sidecar (DROP COLUMN tokenizer_branch + old-style row): lazy
         re-add, old rows '', second reopen idempotent, rows preserved
  C3-3   value domain write-side: '' | bigram | jieba; garbage / overlong -> '';
         GROUP BY tokenizer_branch slicing works
  C3-4   phase_json frozen key set not polluted
  C3-5   provider event values: bigram store -> 'bigram'; env=jieba store ->
         'jieba'; template short-circuit event -> ''
  C3-6   health()['tokenizer_branch'] distribution + render_health line

Run:  python3 tests/acceptance/b7_issue1/p4_obs_branch.py [--json OUT]
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json, reset_retrieval_caches  # noqa: E402

sys.path.insert(0, str(ROOT))

ENV = "LEDGER_TOKENIZER_BRANCH"
NOW = datetime(2026, 12, 30, 9, 0, 0, 0, tzinfo=timezone.utc)


def _cols(conn, table="recall_event"):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(f"PRAGMA table_info({table})")]


def _ev(om, *, branch="", phase=None, matched_prefix=""):
    kwargs = {"tokenizer_branch": branch}
    if phase is not None:
        kwargs["phase"] = phase
    if matched_prefix:
        kwargs["matched_prefix"] = matched_prefix
    return om.build_event(
        NOW, "b7s", "query text", [], None,
        {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "",
        profile="b7p", project="b7proj", **kwargs,
    )


def _provider_event_impl(tmp: Path, tag: str, env_value, query: str):
    """Initialize a provider in an isolated dir, prefetch once, return the event row."""
    import agent.memory_provider  # noqa: F401
    from adapter.provider import LedgerProvider
    from core.obs.store import ObsStore

    case_dir = tmp / f"case_{tag}"
    case_dir.mkdir(parents=True, exist_ok=True)
    home = case_dir / "profiles" / "dev"
    home.mkdir(parents=True, exist_ok=True)
    saved = {k: os.environ.get(k) for k in (ENV, "HERMES_MEMORY_DB", "HERMES_MEMORY_HOME")}
    os.environ["HERMES_MEMORY_DB"] = str(case_dir / "ledger.db")
    os.environ["HERMES_MEMORY_HOME"] = str(home)
    if env_value is None:
        os.environ.pop(ENV, None)
    else:
        os.environ[ENV] = env_value
    reset_retrieval_caches()
    try:
        p = LedgerProvider()
        p.initialize(
            "b7i1c3", hermes_home=str(home), platform="cli", agent_context="primary",
            agent_workspace="hermes", cwd=str(case_dir), resumed=False, message_count=0,
        )
        try:
            p._store.add(kind="fact", tags=["project:b7proj", "profile:dev"],
                         text="ledger 预算 召回 索引 探针 tokenizerbranch")
        except Exception:
            pass
        p.prefetch(query, session_id="b7i1c3")
        obs_path = case_dir / "ledger_obs.db"
        if not obs_path.exists():
            return None
        obs = ObsStore(obs_path)
        try:
            if obs.check():
                return None
            rows = obs.all_events()
        finally:
            obs.close()
        if not rows:
            return None
        last = rows[-1]
        return {
            "tokenizer_branch": getattr(last, "tokenizer_branch", None),
            "matched_prefix": getattr(last, "matched_prefix", None),
            "outcome": getattr(last, "outcome", None),
            "impl": getattr(last, "impl", None),
        }
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reset_retrieval_caches()


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p4_obs_branch")

    from core.obs import model as om
    from core.obs import report as obs_report
    from core.obs.store import ObsStore

    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p4_"))
    delivered = "tokenizer_branch" in getattr(om, "ROW_COLUMNS", ()) and hasattr(
        om, "normalize_tokenizer_branch"
    )
    if not delivered:
        rec.red("C3-0", "obs model has no tokenizer_branch column/normalizer (C3 not delivered)")
        _finish(rec, json_out)
        return 0

    # ---- C3-1 fresh sidecar --------------------------------------------------
    fresh = tmp / "fresh_obs.db"
    ost = ObsStore(fresh)
    err = ost.check()
    ost.close()
    if err:
        rec.fail("C3-1a", f"fresh sidecar failed to open: {err}")
        _finish(rec, json_out)
        return 1
    conn = sqlite3.connect(str(fresh))
    cols = {c["name"]: c for c in _cols(conn)}
    tcol = cols.get("tokenizer_branch")
    order = [c["name"] for c in _cols(conn)]
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='recall_event'"
    ).fetchone()[0]
    sv = conn.execute("SELECT value FROM obs_meta WHERE key='schema_version'").fetchone()
    daily_cols = [c["name"] for c in _cols(conn, "obs_daily")]
    conn.close()
    if tcol is None:
        rec.red("C3-1a", "recall_event has no tokenizer_branch column")
    else:
        rec.check(
            "C3-1a",
            tcol["type"].upper() == "TEXT" and int(tcol["notnull"]) == 1
            and str(tcol["dflt_value"] or "").strip("'\"") == "",
            f"tokenizer_branch col={ {k: tcol[k] for k in ('type', 'notnull', 'dflt_value')} }",
        )
        after_ok = ("impl" not in order) or (order.index("tokenizer_branch") == order.index("impl") + 1)
        rec.check(
            "C3-1b",
            order[-1] == "tokenizer_branch" and after_ok,
            f"column order tail={order[-3:]} (appended after impl)",
        )
    rec.check(
        "C3-1c",
        "CHECK" in ddl.upper() and "'ok'" in ddl and "'empty'" in ddl and "'error'" in ddl
        and "template_shortcircuited" not in ddl,
        "outcome CHECK unchanged ('ok','empty','error')",
    )
    rec.check("C3-1d", sv is not None and str(sv[0]) == "1", f"schema_version={sv[0] if sv else None}")
    rec.check("C3-1e", "tokenizer_branch" not in daily_cols,
              f"obs_daily has no tokenizer_branch column (cols={len(daily_cols)})")

    # ---- C3-2 old sidecar migration -----------------------------------------
    old = tmp / "old_obs.db"
    s1 = ObsStore(old)
    assert s1.check() == ""
    for _ in range(2):
        ev = _ev(om)
        if hasattr(ev, "tokenizer_branch"):
            ev.tokenizer_branch = ""
        s1.insert_event(ev)
    n_before = s1.count_events()
    s1.close()
    conn = sqlite3.connect(str(old))
    ncols_before = len(_cols(conn))
    conn.execute("ALTER TABLE recall_event DROP COLUMN tokenizer_branch")
    ncols_dropped = len(_cols(conn))
    conn.execute(
        "INSERT INTO recall_event (ts, day, session_id, query_hash, query_trim, query_len,"
        " query_terms, query_lines, count, candidates, skipped_ledger, outcome, error,"
        " duration_ms, search_ms, search_source, tiers_json, items_json,"
        " corpus_missing_json, missed_json, cold_start, origin)"
        " VALUES ('2026-12-30T00:00:00Z','2026-12-30','b7s','h','q',1,1,1,0,0,0,'empty','',"
        " 1.0, 1.0, 'search', '[]', '[]', '[]', '[]', 0, 'live')"
    )
    conn.commit()
    conn.close()
    s2 = ObsStore(old)
    err2 = s2.check()
    rows = s2.all_events()
    s2.close()
    conn = sqlite3.connect(str(old))
    cols_after = [c["name"] for c in _cols(conn)]
    n_rows = conn.execute("SELECT COUNT(*) FROM recall_event").fetchone()[0]
    conn.close()
    s3 = ObsStore(old)
    err3 = s3.check()
    s3.close()
    conn = sqlite3.connect(str(old))
    cols_again = [c["name"] for c in _cols(conn)]
    conn.close()
    rec.check(
        "C3-2",
        ncols_dropped == ncols_before - 1 and err2 == "" and err3 == ""
        and "tokenizer_branch" in cols_after and cols_after == cols_again
        and len(rows) == n_before + 1 and n_rows == n_before + 1
        and all(getattr(r, "tokenizer_branch", None) == "" for r in rows),
        f"old sidecar migration: cols {ncols_before}->{ncols_dropped}->{len(cols_after)} "
        f"idempotent={cols_after == cols_again} rows={len(rows)}/{n_rows} "
        f"old values={sorted({getattr(r, 'tokenizer_branch', None) for r in rows})}",
    )

    # ---- C3-3 value domain + slicing ---------------------------------------
    import inspect

    accepts = "tokenizer_branch" in inspect.signature(om.build_event).parameters
    if not accepts:
        rec.fail("C3-3a", "build_event has no tokenizer_branch parameter")
    else:
        dom = tmp / "domain_obs.db"
        sd = ObsStore(dom)
        assert sd.check() == ""
        for value in ("", "bigram", "jieba", "garbage", "x" * 20):
            sd.insert_event(_ev(om, branch=value))
        conn = sqlite3.connect(str(dom))
        got = dict(
            conn.execute("SELECT tokenizer_branch, COUNT(*) FROM recall_event GROUP BY tokenizer_branch").fetchall()
        )
        conn.close()
        sd.close()
        allowed = {"", "bigram", "jieba"}
        rec.check(
            "C3-3a",
            set(got) <= allowed and got == {"": 3, "bigram": 1, "jieba": 1},
            f"write-side domain: GROUP BY tokenizer_branch = {got} (garbage/overlong -> '')",
        )
        rec.check("C3-3b", max(len(k) for k in got) <= 8, f"max tokenizer_branch len={max(len(k) for k in got)} (<=8)")

    # ---- C3-4 phase_json not polluted ---------------------------------------
    ev_p = _ev(om, branch="bigram", phase={
        "prepare_ms": 1.0, "lock_wait_ms": 0.0, "tiers_ms": 1.0, "other_ms": 0.0,
        "sync": "clean", "dirty": "none", "tokenizer_branch": "jieba",
    })
    rec.check(
        "C3-4",
        "tokenizer_branch" not in ev_p.phase and "impl" not in ev_p.phase,
        f"phase keys={sorted(ev_p.phase)} (tokenizer_branch/impl must not leak)",
    )

    # ---- C3-5 provider event values -----------------------------------------
    try:
        import agent.memory_provider  # noqa: F401
        from core import retrieval

        if not retrieval.tokenizer_available():
            rec.red("C3-5", "jieba not importable (run with system python3)")
        else:
            e_big = _provider_event_impl(tmp, "bigram", None, "ledger 预算 召回")
            rec.check(
                "C3-5a",
                isinstance(e_big, dict) and e_big.get("tokenizer_branch") == "bigram",
                f"env unset event: {e_big}",
            )
            e_jie = _provider_event_impl(tmp, "jieba", "jieba", "ledger 预算 召回")
            rec.check(
                "C3-5b",
                isinstance(e_jie, dict) and e_jie.get("tokenizer_branch") == "jieba",
                f"env=jieba event: {e_jie}",
            )
            e_sc = _provider_event_impl(tmp, "shortcircuit", None, '[discussion: "x"] ledger 预算')
            rec.check(
                "C3-5c",
                isinstance(e_sc, dict) and e_sc.get("tokenizer_branch") == ""
                and (e_sc.get("matched_prefix") or "") == "[discussion:",
                f"short-circuit event: {e_sc}",
            )
    except Exception as exc:  # noqa: BLE001
        rec.red("C3-5", f"provider event check could not run: {type(exc).__name__}: {exc}")

    # ---- C3-6 health distribution -------------------------------------------
    hobs = tmp / "health_obs.db"
    oh = ObsStore(hobs)
    assert oh.check() == ""
    now = datetime.now(timezone.utc)
    for value in ("bigram", "jieba", "", "bigram"):
        ev = om.build_event(
            now, "b7s", "q", [], None,
            {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "",
            tokenizer_branch=value,
        )
        oh.insert_event(ev)
    h = obs_report.health(oh, "24h", now=now)
    block = h.get("tokenizer_branch")
    rec.check(
        "C3-6a",
        isinstance(block, dict) and block.get("bigram") == 2 and block.get("jieba") == 1
        and (block.get("unset") == 1 or block.get("") == 1),
        f"health()['tokenizer_branch'] = {block}",
    )
    rendered = obs_report.render_health(h)
    rec.check(
        "C3-6b",
        "tokenizer_branch" in rendered or "tokenizer" in rendered,
        "render_health has a tokenizer_branch distribution line",
    )
    oh.close()

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p4_obs_branch", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
