"""Probe C5/C6 — vendored jieba 0.42.1 packaging + min_coverage untouched +
dual-branch coverage baseline (contract §4 C5/C6).

Checks:
  C5-0   vendor/jieba present
  C5-1   vendor/jieba/__init__.py, MIT LICENSE, NOTICE mentions jieba 0.42.1
  C5-2   dict.txt sha256 == upstream jieba 0.42.1 checksum (pinned) and NOTES
         records the same hash
  C5-3   fresh subprocess with vendor/ on sys.path[0]: import jieba resolves to
         vendor/jieba (not site-packages), lcut works; import + first-lcut
         times recorded (INFO)
  C5-4   plugin/install.py staging carries vendor/jieba/{__init__.py,dict.txt,
         LICENSE}; staged / vendor sizes recorded (INFO)
  C6-1   DEFAULT_MIN_COVERAGE == 0.0 and parse_min_coverage default unchanged
  C6-2   dual-branch (bigram / jieba) coverage baseline on a fixed fixture
         corpus (INFO table: p50/p10/min, share <0.15)
  C6-3   tests/golden (if merged) still green via subprocess pytest

Run:  python3 tests/acceptance/b7_issue1/p6_jieba_vendor.py [--json OUT]
"""

from __future__ import annotations

import hashlib
import json
import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json, reset_retrieval_caches  # noqa: E402

sys.path.insert(0, str(ROOT))

# Upstream jieba 0.42.1 dict.txt (site-packages copy on this machine, 5,071,852 bytes)
UPSTREAM_DICT_SHA256 = "7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8"

FIXTURE_DOCS = [
    "部署脚本修改之后日志出现大量超时报警需要排查连接池参数",
    "连接池参数过小会导致服务超时缓存预热策略也很关键",
    "数据库索引重建耗时较长检索延迟需要优化",
    "晚餐吃了番茄炒蛋今天天气不错",
    "gateway prefetch timeout 控制管道掉线 ledger 检索 预算",
]


def _dir_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def _coverage_stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    vals = sorted(values)
    p50 = statistics.median(vals)
    p10 = vals[max(0, int(round(0.1 * (len(vals) - 1))))]
    return {
        "n": len(vals),
        "p50": round(p50, 3),
        "p10": round(p10, 3),
        "min": round(vals[0], 3),
        "lt_015": round(sum(1 for v in vals if v < 0.15) / len(vals), 3),
    }


def _fresh_import_time(vendor_dir: Path) -> tuple[float, float, str]:
    """Subprocess: import jieba from vendor only; return (import_ms, lcut_ms, file)."""
    script = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(vendor_dir)!r})\n"
        "import importlib\n"
        "t0=time.perf_counter()\n"
        "import jieba\n"
        "t1=time.perf_counter()\n"
        "out=jieba.lcut('部署脚本超时排查')\n"
        "t2=time.perf_counter()\n"
        "print((t1-t0)*1000.0, (t2-t1)*1000.0, jieba.__file__, '|'.join(out))\n"
    )
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=120)
    if proc.returncode != 0:
        return -1.0, -1.0, f"ERROR: {(proc.stderr or proc.stdout)[-300:]}"
    line = proc.stdout.strip().splitlines()[-1]
    parts = line.split(" ", 3)
    return float(parts[0]), float(parts[1]), parts[2] + " | " + parts[3]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p6_jieba_vendor")

    vendor = ROOT / "vendor"
    jieba_dir = vendor / "jieba"
    tmp = Path(tempfile.mkdtemp(prefix="b7i1_p6_"))
    has_vendor = (jieba_dir / "__init__.py").exists()
    if not has_vendor:
        rec.red("C5-0", f"{jieba_dir} missing (jieba vendor not delivered)")
    else:
        # ---- C5-1 files / license / NOTICE --------------------------------------
        license_txt = (jieba_dir / "LICENSE")
        notice_txt = (ROOT / "NOTICE")
        lic = license_txt.read_text(encoding="utf-8", errors="ignore") if license_txt.exists() else ""
        notice = notice_txt.read_text(encoding="utf-8", errors="ignore") if notice_txt.exists() else ""
        rec.check("C5-1a", license_txt.exists() and "MIT License" in lic,
                  f"vendor/jieba/LICENSE exists={license_txt.exists()} contains 'MIT License'={'MIT License' in lic}")
        rec.check("C5-1b", "jieba" in notice and "0.42.1" in notice,
                  "NOTICE mentions jieba 0.42.1")

        # ---- C5-2 dict checksum -------------------------------------------------
        dict_path = jieba_dir / "dict.txt"
        if not dict_path.exists():
            rec.fail("C5-2a", "vendor/jieba/dict.txt missing")
        else:
            sha = hashlib.sha256(dict_path.read_bytes()).hexdigest()
            rec.check(
                "C5-2a",
                sha == UPSTREAM_DICT_SHA256,
                f"dict.txt sha256={sha} (upstream jieba 0.42.1 = {UPSTREAM_DICT_SHA256}, size={dict_path.stat().st_size})",
            )
            notes = (ROOT / "NOTES.md").read_text(encoding="utf-8", errors="ignore")
            rec.check("C5-2b", sha in notes, f"NOTES.md records dict.txt sha256={sha in notes}")

        # ---- C5-3 vendor import in a fresh interpreter --------------------------
        imp_ms, lcut_ms, info = _fresh_import_time(vendor)
        ok_import = str(jieba_dir).replace("\\", "/") in info.replace("\\", "/")
        rec.check("C5-3a", ok_import and "ERROR" not in info,
                  f"fresh subprocess import jieba from vendor: {info[:160]}")
        rec.info("C5-3b", f"fresh import jieba={imp_ms:.1f}ms, first lcut={lcut_ms:.1f}ms (offline env, no proxy)")

        # ---- C5-4 install staging carries vendor/jieba --------------------------
        staging = tmp / "staging_home"
        staging.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "plugin" / "install.py"), str(staging)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=180,
        )
        staged_plugin = staging / "plugins" / "ledger"
        staged_jieba = staged_plugin / "vendor" / "jieba"
        needed = ["__init__.py", "dict.txt", "LICENSE"]
        missing = [n for n in needed if not (staged_jieba / n).exists()]
        rec.check(
            "C5-4a",
            proc.returncode == 0 and not missing,
            f"install.py staging rc={proc.returncode}; staged vendor/jieba missing={missing}; "
            f"tail={(proc.stdout or proc.stderr).strip().splitlines()[-1:]}",
        )
        if staged_plugin.exists():
            rec.info(
                "C5-4b",
                f"staged plugin size={_dir_size(staged_plugin)/1e6:.1f}MB, "
                f"vendor size={_dir_size(staged_plugin/'vendor')/1e6:.1f}MB, "
                f"vendor/jieba size={_dir_size(staged_jieba)/1e6 if staged_jieba.exists() else 0:.1f}MB",
            )

    # ---- C6-1 min_coverage untouched ----------------------------------------
    try:
        from adapter import provider as prov

        rec.check(
            "C6-1a",
            abs(prov.DEFAULT_MIN_COVERAGE - 0.0) < 1e-12
            and prov.parse_min_coverage(None) == (0.0, None)
            and prov.parse_min_coverage("")[0] == 0.0,
            f"DEFAULT_MIN_COVERAGE={prov.DEFAULT_MIN_COVERAGE} "
            f"parse_min_coverage(None)={prov.parse_min_coverage(None)}",
        )
    except Exception as exc:  # noqa: BLE001
        rec.red("C6-1a", f"provider min_coverage constants not importable: {type(exc).__name__}: {exc}")

    # ---- C6-2 dual-branch coverage baseline (INFO) --------------------------
    from core import retrieval
    from core.store import LedgerStore

    cov_tables: dict[str, dict] = {}
    saved_env = os.environ.get("LEDGER_TOKENIZER_BRANCH")
    os.environ["LEDGER_TOKENIZER_BRANCH"] = "bigram"
    reset_retrieval_caches()
    try:
        for branch in ("bigram", "jieba"):
            if branch == "jieba" and not retrieval.tokenizer_available():
                continue
            db = tmp / f"cov_{branch}.db"
            st = LedgerStore(db, force_branch=branch)
            try:
                with st.batch():
                    for text in FIXTURE_DOCS:
                        st.add(kind="fact", tags=["project:p1"], text=text)
                st.start_prewarm()
                st.wait_warm(30)
                query = "部署脚本 超时 连接池 预算 检索"
                res = st.tiered_search(
                    query, session_id="s1", project="p1", profile="u1", warm_wait_ms=4000
                )
                covs = [float(ev.coverage) for ev in res.evidence]
                cov_tables[branch] = {
                    **_coverage_stats(covs),
                    "evidence": len(res.evidence),
                    "corpus_missing": list(res.corpus_missing),
                }
            finally:
                st.close()
    finally:
        if saved_env is None:
            os.environ.pop("LEDGER_TOKENIZER_BRANCH", None)
        else:
            os.environ["LEDGER_TOKENIZER_BRANCH"] = saved_env
        reset_retrieval_caches()
    rec.info("C6-2", f"dual-branch coverage baseline (fixture corpus): {json.dumps(cov_tables, ensure_ascii=False)}")
    rec.check(
        "C6-2a",
        set(cov_tables) == {"bigram", "jieba"}
        and all(v.get("evidence", 0) > 0 for v in cov_tables.values()),
        f"both branches returned evidence: { {k: v.get('evidence') for k, v in cov_tables.items()} }",
    )

    # ---- C6-3 tests/golden still green (if merged on this branch) -----------
    if (ROOT / "tests" / "golden" / "test_b7_golden.py").exists():
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/golden", "-q"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=300,
        )
        tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-1:] or [""]
        rec.check("C6-3", proc.returncode == 0, f"tests/golden rc={proc.returncode}: {tail[0]}")
    else:
        rec.info("C6-3", "tests/golden not present on this branch (verifier merges test/b7-golden at formal acceptance)")

    return _finish(rec, json_out)


def _finish(rec: Recorder, json_out: str | None) -> int:
    payload = {"probe": "p6_jieba_vendor", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
