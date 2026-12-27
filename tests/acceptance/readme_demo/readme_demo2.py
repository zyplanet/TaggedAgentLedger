"""Clean-demo part 2: provider-level prefetch -> real recall_event -> obs health output."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("B3_ROOT", "D:/hermes-workspace/hermes-memory"))
HERMES_AGENT = Path(os.environ.get("HERMES_AGENT_ROOT", os.path.expandvars(r"%LOCALAPPDATA%\hermes\hermes-agent")))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERMES_AGENT))

DEMO = Path(os.environ.get("DEMO_DIR", str(Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes\cache\scratch")) / "readme_demo_db2")))
if DEMO.exists():
    shutil.rmtree(DEMO, ignore_errors=True)
DEMO.mkdir(parents=True)
HOME = DEMO / "hermes_home"
HOME.mkdir()
os.environ["HERMES_MEMORY_DB"] = str(DEMO / "ledger.db")
os.environ["HERMES_MEMORY_HOME"] = str(DEMO)
os.environ["HERMES_MEMORY_OBS_DB"] = str(DEMO / "ledger_obs.db")

from adapter.provider import LedgerProvider  # noqa: E402

p = LedgerProvider()
p.initialize("demo-sess", hermes_home=str(HOME), platform="cli", agent_context="primary",
             agent_workspace="hermes", cwd="C:/work/demo", resumed=False, message_count=0)
rows = [
    ("preference", ["project:demo", "profile:dev"], "训练偏好：用 WSL 跑训练，日志放 ~/train/logs"),
    ("fact", ["project:demo"], "训练脚本入口：python train.py --config configs/tiny.yaml"),
    ("procedure", ["project:demo", "profile:dev"], "起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0"),
]
for kind, tags, text in rows:
    r0 = p.handle_tool_call("memory_add", {"kind": kind, "tags": tags, "text": text})
    print("memory_add ->", str(r0)[:120])
print("== prefetch('我平时怎么跑训练的') ==")
out = p.prefetch("我平时怎么跑训练的", session_id="demo-sess")
print(out[:400] if out else "(empty)")
print("\n== memory_stats (excerpt) ==")
import json
st = p.handle_tool_call("memory_stats", {})
d = json.loads(st) if isinstance(st, str) else st
print(json.dumps({k: d.get(k) for k in ("count", "by_kind", "graveyard", "last_recall") if k in d}, ensure_ascii=False)[:500])
p.shutdown()
print("\n== obs cli health (clean demo db, 1 event) ==")
env = dict(os.environ)
env["PYTHONPATH"] = str(ROOT)
r = subprocess.run([sys.executable, "-m", "core.obs.cli", "health",
                    "--obs-db", str(DEMO / "ledger_obs.db"),
                    "--main-db", str(DEMO / "ledger.db")],
                   cwd=str(ROOT), capture_output=True, text=True, env=env)
print(r.stdout[:1500])
print("exit", r.returncode)
