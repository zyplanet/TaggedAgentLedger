"""batch3 gate G5: unchanged external contracts (designer §6/§8.6).

  * recall_event columns unchanged (no candidate_cap / deadline_cut / new cols)
  * ADDITIVE_COLUMNS unchanged: warm_ready present, no candidate_cap/deadline_cut
  * phase_json key set == {prepare_ms, lock_wait_ms, tiers_ms, other_ms, sync, dirty}
  * tiers_json projection in adapter/provider.py has no candidate_cap/deadline_cut

Does NOT rewrite history: historical rows before deploy #11 keep warm_ready=0
by the additive default (designer ruling — the invariant only applies after
the new process StartTime, see reports/acceptance_batch2b §6).

Usage: python g5_invariants.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as C  # noqa: E402

EXPECTED_PHASE_KEYS = {"prepare_ms", "lock_wait_ms", "tiers_ms", "other_ms", "sync", "dirty"}


def run() -> int:
    chk = C.Checks("g5_invariants")
    root = C.ROOT
    import core.obs.model as OM
    import core.obs.store as OS

    chk.check("g5.ROW_COLUMNS_no_candidate_fields",
              "candidate_cap" not in OM.ROW_COLUMNS and "deadline_cut" not in OM.ROW_COLUMNS,
              f"n={len(OM.ROW_COLUMNS)}")
    chk.check("g5.warm_ready_in_ROW_COLUMNS", "warm_ready" in OM.ROW_COLUMNS)
    add = getattr(OS, "ADDITIVE_COLUMNS", {})
    flat = str(add)  # dict table -> tuple[(col, ddl), ...]
    chk.check("g5.ADDITIVE_COLUMNS_warm_ready_only",
              "warm_ready" in flat and "candidate_cap" not in flat and "deadline_cut" not in flat,
              f"tables={list(add.keys())} n_cols={sum(len(v) for v in add.values())}")

    prov = (root / "adapter" / "provider.py").read_text(encoding="utf-8")
    chk.check("g5.tiers_json_projection_no_new_keys",
              '"candidate_cap"' not in prov and '"deadline_cut"' not in prov)

    # phase_json key set from a real store call
    from core.store import LedgerStore

    with tempfile.TemporaryDirectory() as td:
        st = LedgerStore(Path(td) / "g5.db", force_branch="bigram")
        try:
            st.add(kind="fact", tags=["project:g5"], text="部署 脚本 日志 超时 校验")
            st.start_prewarm(scopes=[])
            assert st.wait_warm(timeout=30)
            res = st.tiered_search("部署 脚本 日志", session_id="s", project="g5", profile="dev",
                                   min_coverage=0.0)
            chk.check("g5.phase_json_keys_exact", set(res.phase) == EXPECTED_PHASE_KEYS,
                      f"{sorted(res.phase)}")
            t = res.tiers[0]
            chk.check("g5.TierTrace_attrs_kept",
                      all(hasattr(t, a) for a in ("tier", "budget", "effective_budget", "searched",
                                                  "candidates", "kept", "dropped_duplicate",
                                                  "duration_ms", "candidate_cap", "deadline_cut")))
        finally:
            st.close()

    # live obs schema check (copy of the real sidecar, opened read-only)
    obs = C.LIVE_OBS
    if obs.exists():
        c = sqlite3.connect(f"file:{obs}?mode=ro", uri=True)
        try:
            cols = [r[1] for r in c.execute("PRAGMA table_info(recall_event)")]
            row = c.execute("SELECT value FROM obs_meta WHERE key='schema_version'").fetchone()
            print(f"live obs: cols={len(cols)} warm_ready={'warm_ready' in cols} schema_version={row[0] if row else None}")
            chk.check("g5.live_obs_cols_le_36", len(cols) <= 36, f"cols={len(cols)}")
            chk.check("g5.live_obs_no_candidate_cols",
                      "candidate_cap" not in cols and "deadline_cut" not in cols)
            chk.check("g5.live_obs_schema_version_1", bool(row) and str(row[0]) == "1",
                      f"{row[0] if row else None}")
        finally:
            c.close()
    else:
        chk.check("g5.live_obs_exists", False, str(obs))
    return chk.summary()


if __name__ == "__main__":
    raise SystemExit(run())
