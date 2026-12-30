"""Probe P1 — recall_event.impl additive column contract (issue #3 §7.3).

Checks:
  SCHEMA-1  fresh sidecar has impl TEXT NOT NULL DEFAULT ''
  SCHEMA-2  outcome CHECK unchanged, no template_shortcircuited, schema_version 1
  SCHEMA-3  old sidecar (impl dropped) migrates in place, old rows read '',
            re-open is idempotent, data preserved
  SCHEMA-4  value domain is enforced on write (garbage -> ''), all six values
            round-trip, len <= 18
  SCHEMA-5  SQL slicing by impl works (GROUP BY impl counts match what was written)
  SCHEMA-6  phase_json frozen key set unchanged (impl never leaks into phase_json)
  SCHEMA-7  RecallEvent/ROW_COLUMNS/to_row/row_to_event carry impl consistently
  SCHEMA-8  build_event takes impl off the result object (SearchResult/TieredResult
            impl passthrough)

Run:  python3 tests/acceptance/b7_impl/p1_impl_schema.py [--json OUT]
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json  # noqa: E402

sys.path.insert(0, str(ROOT))

NOW = datetime(2026, 12, 30, 8, 0, 0, 0, tzinfo=timezone.utc)


def _event(impl="", phase=None):
    from core.obs import model as om

    kwargs = {}
    if phase is not None:
        kwargs["phase"] = phase
    return om.build_event(
        NOW,
        "b7s",
        "query text",
        [],
        None,
        {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"},
        "",
        profile="b7p",
        project="b7proj",
        **kwargs,
    )


def _cols(conn, table="recall_event"):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(f"PRAGMA table_info({table})")]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = None
    if "--json" in argv:
        json_out = argv[argv.index("--json") + 1]
    rec = Recorder("p1_impl_schema")

    from core.obs import model as om
    from core.obs.store import ObsStore

    delivered = hasattr(om, "IMPLS") and hasattr(om, "IMPL_RUST")
    if not delivered:
        rec.red("SCHEMA-0", "core/obs/model.py has no IMPLS value domain yet; impl column not delivered")
        payload = {"probe": "p1_impl_schema", "rows": rec.rows}
        rec.summary()
        emit_json(json_out, payload)
        return 0

    tmp = Path(tempfile.mkdtemp(prefix="b7_p1_"))

    # ---- SCHEMA-1 / SCHEMA-2: fresh sidecar --------------------------------
    fresh = tmp / "fresh_obs.db"
    store = ObsStore(fresh)
    err = store.check()
    if err:
        rec.fail("SCHEMA-1", f"fresh sidecar failed to open: {err}")
        rec.summary()
        return 1
    conn = sqlite3.connect(str(fresh))
    cols = {c["name"]: c for c in _cols(conn)}
    impl_col = cols.get("impl")
    if impl_col is None:
        rec.red("SCHEMA-1", "recall_event has no impl column (not delivered)")
    else:
        ok = (
            impl_col["type"].upper() == "TEXT"
            and int(impl_col["notnull"]) == 1
            and str(impl_col["dflt_value"] or "").strip("'\"") == ""
        )
        rec.check(
            "SCHEMA-1",
            ok,
            f"impl col={ {k: impl_col[k] for k in ('type', 'notnull', 'dflt_value')} }",
        )
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='recall_event'"
    ).fetchone()[0]
    has_check = "CHECK" in ddl.upper() and "'ok'" in ddl and "'empty'" in ddl and "'error'" in ddl
    rec.check("SCHEMA-2a", has_check, "outcome CHECK ('ok','empty','error') present in DDL")
    rec.check(
        "SCHEMA-2b",
        "template_shortcircuited" not in ddl,
        "outcome CHECK not widened with a short-circuit value",
    )
    sv = conn.execute("SELECT value FROM obs_meta WHERE key='schema_version'").fetchone()
    rec.check("SCHEMA-2c", sv is not None and str(sv[0]) == "1", f"schema_version={sv[0] if sv else None}")
    conn.close()

    # ---- SCHEMA-3: old sidecar (no impl column) migrates in place ----------
    old = tmp / "old_obs.db"
    s1 = ObsStore(old)
    assert s1.check() == ""
    for i in range(2):
        ev = _event()
        if hasattr(ev, "impl"):
            ev.impl = ""
        s1.insert_event(ev)
    n_before = s1.count_events()
    s1.close()
    conn = sqlite3.connect(str(old))
    ncols_before = len(_cols(conn))
    conn.execute("ALTER TABLE recall_event DROP COLUMN impl")
    ncols_dropped = len(_cols(conn))
    # an old-style row: explicit column list without impl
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
    rec.check("SCHEMA-3-prep", ncols_dropped == ncols_before - 1, f"cols {ncols_before} -> {ncols_dropped}")

    s2 = ObsStore(old)
    err2 = s2.check()
    rec.check("SCHEMA-3a", err2 == "", f"reopen old sidecar: {err2!r}")
    rows = s2.all_events()
    rec.check(
        "SCHEMA-3b",
        len(rows) == n_before + 1 and all(getattr(r, "impl", None) == "" for r in rows),
        f"rows={len(rows)} expected={n_before + 1}; impl values={sorted({getattr(r, 'impl', None) for r in rows})}",
    )
    s2.close()
    conn = sqlite3.connect(str(old))
    rec.check(
        "SCHEMA-3c",
        "impl" in {c["name"] for c in _cols(conn)},
        "impl column re-added by lazy migration",
    )
    ncols_after = len(_cols(conn))
    conn.close()
    s3 = ObsStore(old)
    err3 = s3.check()
    s3.close()
    conn = sqlite3.connect(str(old))
    ncols_again = len(_cols(conn))
    n_rows_again = conn.execute("SELECT COUNT(*) FROM recall_event").fetchone()[0]
    conn.close()
    rec.check(
        "SCHEMA-3d",
        err3 == "" and ncols_again == ncols_after and n_rows_again == n_before + 1,
        f"second reopen idempotent: cols {ncols_after}/{ncols_again}, rows {n_rows_again}",
    )

    # ---- SCHEMA-4 / SCHEMA-5: value domain + SQL slicing -------------------
    import inspect

    dom = tmp / "domain_obs.db"
    sd = ObsStore(dom)
    assert sd.check() == ""
    valid = list(om.IMPLS)
    accepts_impl = "impl" in inspect.signature(om.build_event).parameters
    if not accepts_impl or not hasattr(_event(), "impl"):
        rec.red("SCHEMA-4a", "build_event has no impl passthrough (value domain not delivered)")
    else:
        for value in valid + ["garbage", "x" * 40]:
            ev = om.build_event(
                NOW, "b7s", "query text", [], None,
                {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "",
                profile="b7p", project="b7proj", impl=value,
            )
            sd.insert_event(ev)
        conn = sqlite3.connect(str(dom))
        got = dict(conn.execute("SELECT impl, COUNT(*) FROM recall_event GROUP BY impl").fetchall())
        conn.close()
        allowed = set(om.IMPLS)
        stray = {k: v for k, v in got.items() if k not in allowed}
        maxlen = max(len(k) for k in got)
        want = {v: 1 for v in valid if v}
        want[""] = 3  # explicit '' + garbage + over-long garbage coerced by build_event
        rec.check("SCHEMA-4a", not stray, f"build_event write path domain: by impl={got}")
        rec.check("SCHEMA-4b", maxlen <= 18, f"max impl len={maxlen} (<=18)")
        rec.check("SCHEMA-5", got == want, f"GROUP BY impl counts match writes: got={got} want={want}")

        # result-object passthrough with an out-of-domain value is coerced too
        from core.models import TieredResult

        if "impl" in getattr(TieredResult, "__dataclass_fields__", {}):
            ev_bad = om.build_event(
                NOW, "b7s", "query text", [], TieredResult(query="query text", impl="garbage"),
                {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "",
            )
            rec.check(
                "SCHEMA-4c",
                getattr(ev_bad, "impl", "?") == "",
                f"build_event(result.impl='garbage').impl={getattr(ev_bad, 'impl', '?')!r} (coerced to '')",
            )

    # A5: the value-domain normalisation runs at every write point (build_event,
    # RecallEvent.to_row, ObsStore.insert_event).  A directly constructed
    # RecallEvent(impl='garbage') must land as '' (no DB CHECK involved), while
    # a valid value written the same way survives.
    if hasattr(_event(), "impl"):
        hard = tmp / "hardening_obs.db"
        sh = ObsStore(hard)
        assert sh.check() == ""
        impl_idx = list(om.ROW_COLUMNS).index("impl")
        ev_bad = _event()
        ev_bad.impl = "garbage"
        row_bad = str(ev_bad.to_row()[impl_idx])
        sh.insert_event(ev_bad)
        ev_ok = _event()
        ev_ok.impl = "rust"
        row_ok = str(ev_ok.to_row()[impl_idx])
        sh.insert_event(ev_ok)
        conn = sqlite3.connect(str(hard))
        rows_raw = [r[0] for r in conn.execute("SELECT impl FROM recall_event ORDER BY id")]
        conn.close()
        read_back = [e.impl for e in sh.all_events()]
        rec.check(
            "SCHEMA-4d",
            row_bad == "" and row_ok == "rust" and rows_raw == ["", "rust"]
            and sorted(read_back) == ["", "rust"],
            f"RecallEvent(impl='garbage') -> to_row={row_bad!r} db={rows_raw!r} read_back={read_back!r}; "
            f"valid 'rust' preserved (row={row_ok!r})",
        )
        rec.info(
            "SCHEMA-4e",
            f"normalize_impl present={hasattr(om, 'normalize_impl')} "
            f"(A5 write-side normalisation; no DB CHECK)",
        )
        sh.close()

    # ---- SCHEMA-6: phase_json frozen key set -------------------------------
    phase_in = {
        "prepare_ms": 1.0,
        "lock_wait_ms": 2.0,
        "tiers_ms": 3.0,
        "other_ms": 4.0,
        "sync": "clean",
        "dirty": "none",
        "impl": "rust",
        "budget_source": "client",
        "client_budget_ms": 7000,
    }
    ev_phase = _event(phase=phase_in)
    pj = ev_phase.phase
    rec.check("SCHEMA-6a", "impl" not in pj, f"phase keys after build_event: {sorted(pj)}")
    allowed_phase = set(om.PHASE_KEYS) | {"budget_source", "client_budget_ms"}
    rec.check(
        "SCHEMA-6b",
        set(pj) <= allowed_phase,
        f"phase keys subset of frozen set: extra={sorted(set(pj) - allowed_phase)}",
    )
    if hasattr(om, "phase_projection"):
        proj = om.phase_projection(phase_in)
        rec.check("SCHEMA-6c", "impl" not in proj, f"phase_projection drops impl: {sorted(proj)}")

    # ---- SCHEMA-7: ROW_COLUMNS / to_row / row_to_event ---------------------
    rec.check("SCHEMA-7a", "impl" in om.ROW_COLUMNS, "ROW_COLUMNS contains impl")
    ev_row = _event()
    if hasattr(ev_row, "impl"):
        ev_row.impl = "rust"
        row = ev_row.to_row()
        rec.check(
            "SCHEMA-7b",
            len(row) == len(om.ROW_COLUMNS)
            and row[list(om.ROW_COLUMNS).index("impl")] == "rust",
            f"to_row len={len(row)} cols={len(om.ROW_COLUMNS)}",
        )
        sd2 = ObsStore(tmp / "roundtrip_obs.db")
        assert sd2.check() == ""
        eid = sd2.insert_event(ev_row)
        conn = sqlite3.connect(str(tmp / "roundtrip_obs.db"))
        conn.row_factory = sqlite3.Row
        dbrow = conn.execute("SELECT * FROM recall_event WHERE id = ?", (eid,)).fetchone()
        conn.close()
        rt = om.row_to_event(dbrow)
        rec.check("SCHEMA-7c", rt.impl == "rust", f"row_to_event impl={rt.impl!r}")
        sd2.close()
    else:
        rec.red("SCHEMA-7a", "RecallEvent has no impl field")

    # ---- SCHEMA-8: impl passthrough from result ----------------------------
    from core.models import TieredResult

    fields = getattr(TieredResult, "__dataclass_fields__", {})
    if "impl" not in fields:
        rec.red("SCHEMA-8a", "TieredResult has no impl field (impl passthrough not delivered)")
    else:
        res = TieredResult(query="query text", impl="rust")
        ev_res = om.build_event(
            NOW, "b7s", "query text", [], res,
            {"duration_ms": 1.0, "search_ms": 1.0, "source": "search"}, "",
        )
        rec.check("SCHEMA-8a", getattr(ev_res, "impl", None) == "rust", f"event.impl={getattr(ev_res, 'impl', None)!r} from TieredResult.impl")
        from core.models import SearchResult

        sfields = getattr(SearchResult, "__dataclass_fields__", {})
        rec.check(
            "SCHEMA-8b",
            "impl" in sfields,
            f"SearchResult.impl present={('impl' in sfields)}",
        )

    payload = {"probe": "p1_impl_schema", "rows": rec.rows}
    _p, fails, _red = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
