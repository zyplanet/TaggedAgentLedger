"""Red-line and dependency checks (architecture §9 / delta §6)."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_TABLES = {
    "memories",
    "graveyard",
    "injection_ledger",
    "archive_watermark",
    "tombstone",
    "sqlite_sequence",
}

FORBIDDEN_MODULE_FILES = (
    "evidence_graph.py",
    "subword.py",
    "marginal.py",
    "assembly.py",
    "funnel.py",
    "planner.py",
)


def test_only_expected_tables_exist(store):
    store.add(kind="fact", tags=["t"], text="建表清单")
    tables = {
        r[0]
        for r in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert tables == EXPECTED_TABLES
    # no co-occurrence / edge / ngram table by any spelling ("ledger" contains
    # "edge", so match whole words rather than substrings)
    banned_words = ("cooccurrence", "cooccur", "edges", "edge", "ngram", "graph")
    assert not any(
        word in t.lower().replace("ledger", " ").split("_") for t in tables for word in banned_words
    )


def test_no_grepgraph_optional_modules_in_repo():
    found = []
    for path in ROOT.rglob("*.py"):
        if any(part in (".git", "vendor", "_references") for part in path.parts):
            continue
        if path.name in FORBIDDEN_MODULE_FILES:
            found.append(str(path))
    assert not found, f"U2/U1/U3 modules must not exist here: {found}"


def test_core_has_no_hermes_or_network_imports():
    banned = ("hermes", "httpx", "requests", "urllib.request", "openai", "anthropic", "aiohttp")
    offenders = []
    for path in (ROOT / "core").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith(("import ", "from ")) and any(b in stripped for b in banned):
                offenders.append(f"{path.name}: {stripped}")
    assert not offenders, offenders


def test_runs_with_socket_blocked(tmp_path):
    """Zero network: importing the package and running a query with socket banned."""
    db = tmp_path / "offline.db"
    script = (
        "import sys; sys.modules['socket'] = None\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from core.store import LedgerStore\n"
        f"s = LedgerStore({str(db)!r}, force_branch='bigram')\n"
        "s.add(kind='fact', tags=['project:p'], text='断网也能检索 TPOT 延迟上限')\n"
        "r = s.search('TPOT 延迟上限', limit=3)\n"
        "t = s.tiered_search('TPOT 延迟上限', session_id='s', project='p', profile='d')\n"
        "print(len(r.evidence), len(t.evidence))\n"
        "s.close()\n"
    )
    env = {**os.environ, "HERMES_MEMORY_DB": str(db)}
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "1 1"


def test_python_version_floor():
    assert sys.version_info >= (3, 11)


def test_adapter_tool_schemas_has_no_core_or_vendor_imports():
    """Issue #6: adapter/tool_schemas.py is the single static source of the 8
    ledger tool schemas and must stay importable by the thin service adapter
    (copy/typing only — no core/vendor/agent/socket imports)."""
    path = ROOT / "adapter" / "tool_schemas.py"
    assert path.is_file()
    banned = ("core", "vendor", "agent", "socket", "http", "urllib", "requests")
    offenders = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")):
            mod = stripped.split()[1].split(".")[0]
            if mod in banned:
                offenders.append(stripped)
    assert not offenders, offenders
    from adapter.tool_schemas import TOOL_SCHEMAS, tool_schemas

    assert len(TOOL_SCHEMAS) == 8
    assert tool_schemas() == TOOL_SCHEMAS
    assert tool_schemas() is not TOOL_SCHEMAS  # deep copy

