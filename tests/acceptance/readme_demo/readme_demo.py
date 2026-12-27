"""Reproducible clean-demo for README 'see it run' section (no real user data).

Runs against a fresh temporary ledger db + obs sidecar under the caller's
scratch dir, prints the real outputs (paths shortened) ready to paste.
Usage: python readme_demo.py
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(os.environ.get("B3_ROOT", "D:/hermes-workspace/hermes-memory"))
sys.path.insert(0, str(ROOT))

DEMO = Path(os.environ.get("DEMO_DIR", str(Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes\profiles\verifier\cache\scratch")) / "readme_demo_db")))
if DEMO.exists():
    shutil.rmtree(DEMO, ignore_errors=True)
DEMO.mkdir(parents=True)
os.environ["HERMES_MEMORY_DB"] = str(DEMO / "ledger.db")
os.environ["HERMES_MEMORY_HOME"] = str(DEMO)
os.environ["HERMES_MEMORY_OBS_DB"] = str(DEMO / "ledger_obs.db")

from core.store import LedgerStore  # noqa: E402
from core.query_clean import clean_prefetch_query  # noqa: E402

st = LedgerStore(DEMO / "ledger.db", force_branch="bigram")

print("$ python demo_step   # memory_add x3 + memory_search (clean temp db)\n")
rows = [
    ("preference", ["project:demo", "profile:dev"], "训练偏好：用 WSL 跑训练，日志放 ~/train/logs"),
    ("fact", ["project:demo"], "训练脚本入口：python train.py --config configs/tiny.yaml"),
    ("procedure", ["project:demo"], "起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0"),
]
for kind, tags, text in rows:
    m = st.add(kind=kind, tags=tags, text=text, project="demo", profile="dev")
    print(f"memory_add({kind!r}, tags={tags}) -> id={m.id}")
print()
q = "我平时怎么跑训练的"
st.start_prewarm(scopes=[])
st.wait_warm(timeout=30)
res = st.tiered_search(clean_prefetch_query(q).text, session_id="demo-sess", project="demo",
                       profile="dev", min_coverage=0.0)
print(f"memory_search({q!r}) -> count={len(res.evidence)} deadline_hit={res.deadline_hit} warm_ready={res.warm_ready} duration_ms={res.duration_ms}")
for ev in res.evidence:
    print(f"  [{ev.tier}] score={ev.score:.2f} coverage={ev.coverage:.2f} kind={ev.kind} text={ev.content[:40]}")
print("\ntables:", sorted(r[0] for r in st.conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()))
st.close()
