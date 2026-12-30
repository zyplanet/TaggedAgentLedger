"""Regenerate tests/golden/golden_v1.json from the Python reference (B4A).

Run with the pytest interpreter (system python3, which has jieba):

    python3 tests/golden/gen_golden.py            # writes golden_v1.json
    python3 tests/golden/gen_golden.py --check    # exits 1 if file would change

Why a frozen file instead of computing "expected" inside the test: comparing a
live run against an expectation computed in the same process can be a
tautology.  The frozen artifact is reviewed data; a semantic change in the
vendored scorer shows up as a mismatch in tests/golden/test_b7_golden.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent
ROOT = GOLDEN_DIR.parents[1]
for _p in (str(GOLDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import b7_support as S  # noqa: E402
import corpus as C  # noqa: E402

GOLDEN_PATH = GOLDEN_DIR / "golden_v1.json"


def _annotation(boundary: dict, query_name: str, branch: str) -> str | None:
    tied = boundary["tied_outside"]
    if not tied:
        return None
    return (
        f"explicit boundary tie ({branch}/{query_name}): ids {tied} ranked after "
        f"top_k={boundary['top_k']} share boundary score {boundary['boundary_score_hex']} "
        f"with the last kept position; cross-cut order is not compared (issue #4 claim 3)"
    )


def build_document() -> dict:
    from core import retrieval  # inserts vendor/ on sys.path

    from brain4agent import tokenize as b4a_tok

    out: dict = {
        "schema": "b7-golden-v1",
        "generated_by": "tests/golden/gen_golden.py",
        "note": (
            "Frozen Python B4A reference for issue #4. Scores are float.hex() "
            "bit-exact. Do not hand-edit; regenerate with gen_golden.py."
        ),
        "python_version": sys.version.split()[0],
        "jieba_version": getattr(__import__("jieba"), "__version__", "absent"),
        "params": {
            "k1": retrieval.BM25_K1,
            "b": retrieval.BM25_B,
            "phrase_bonus": retrieval.PHRASE_BONUS,
            "proximity_bonus": retrieval.PROXIMITY_BONUS,
            "proximity_window": retrieval.PROXIMITY_WINDOW,
            "proximity_min_terms": retrieval.PROXIMITY_MIN_TERMS,
            "proximity_min_doc_tokens": retrieval.PROXIMITY_MIN_DOC_TOKENS,
            "fuzzy": True,
            "normalize": "brain4agent.tokenize.stem_term",
            "en_stopwords": "on",
            "zh_stopwords": "on",
        },
        "corpus_sha": _corpus_sha(),
        "branches": {},
        "coverage": {},
    }
    coverage: dict[str, list[list[str]]] = {k: [] for k in C.COVERAGE}

    with S.pinned_env():
        for branch in ("bigram", "jieba"):
            if branch == "jieba":
                if b4a_tok.load_jieba() is None:
                    raise SystemExit(
                        "jieba not importable: run gen_golden.py with the pytest "
                        "interpreter (system python3, has jieba 0.42.1). Silent "
                        "bigram fallback would fake jieba coverage."
                    )
            index = S.build_shipped_index(branch)
            queries: dict[str, dict] = {}
            annotated = 0
            strict = 0
            for name, query in C.QUERIES.items():
                full = index.search(query, top_k=max(1, len(index)))
                boundary = S.boundary_report(full, C.BOUNDARY_TOP_K[name])
                annotation = _annotation(boundary, name, branch)
                flags = S.path_flags(branch, query)
                expect_empty = name in C.COVERAGE["empty_result"]
                if expect_empty:
                    if full:
                        raise SystemExit(f"{branch}/{name}: expected empty, got {len(full)} hits")
                elif not full:
                    raise SystemExit(f"{branch}/{name}: unexpected empty result")
                if boundary["tied_outside"]:
                    annotated += 1
                elif boundary["cut_reached"]:
                    strict += 1
                queries[name] = {
                    "query": query,
                    "ranking": S.ranking_hex(full),
                    "boundary_top_k": C.BOUNDARY_TOP_K[name],
                    "boundary": boundary,
                    "annotation": annotation,
                    "paths": flags,
                    "expect_empty": expect_empty,
                }
                # coverage bookkeeping
                if name in C.COVERAGE["phrase"] and flags["phrase"]:
                    coverage["phrase"].append([branch, name])
                if name in C.COVERAGE["proximity"] and flags["proximity"]:
                    coverage["proximity"].append([branch, name])
                if name in C.COVERAGE["fuzzy"] and flags["expanded"]:
                    coverage["fuzzy"].append([branch, name])
                if name in C.COVERAGE["no_phrase_after_expand"] and (
                    flags["phrase"] is False and bool(flags["expanded"])
                ):
                    coverage["no_phrase_after_expand"].append([branch, name])
                if name in C.COVERAGE["cjk"] and (
                    any(ord(ch) > 0x2E80 for ch in query) and flags["hits"] > 0
                ):
                    coverage["cjk"].append([branch, name])
                if name in C.COVERAGE["empty_result"] and flags["hits"] == 0:
                    coverage["empty_result"].append([branch, name])
                scores = [s for _, s in full]
                if name in C.COVERAGE["tie"] and len(set(scores)) < len(scores):
                    coverage["tie"].append([branch, name])
            if annotated < 1 or strict < 1:
                raise SystemExit(
                    f"{branch}: fixture must exercise both boundary layers "
                    f"(annotated={annotated}, strict={strict})"
                )
            out["branches"][branch] = {
                "tokenizer_branch": branch,
                "docs": len(C.DOCS),
                "vocab": len(index._df),
                "queries": queries,
            }

    out["coverage"] = coverage
    # every declared path must be covered on BOTH branches
    for path, expected in C.COVERAGE.items():
        for branch in ("bigram", "jieba"):
            hit = [q for b, q in coverage[path] if b == branch]
            if not hit:
                raise SystemExit(f"path {path!r} not covered for branch {branch}")
            missing = [q for q in expected if q not in hit]
            if missing:
                raise SystemExit(f"path {path!r} missing expected queries on {branch}: {missing}")
    return out


def _corpus_sha() -> str:
    import hashlib

    h = hashlib.sha256()
    for doc_id, text in C.DOCS:
        h.update(doc_id.encode("utf-8") + b"\x00" + text.encode("utf-8") + b"\x01")
    for name, query in C.QUERIES.items():
        h.update(name.encode("utf-8") + b"\x00" + query.encode("utf-8") + b"\x01")
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    document = build_document()
    text = json.dumps(document, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if "--check" in argv:
        if not GOLDEN_PATH.exists():
            print(f"MISSING {GOLDEN_PATH}")
            return 1
        current = GOLDEN_PATH.read_text(encoding="utf-8")
        if current != text:
            print(f"STALE {GOLDEN_PATH}: regenerate with gen_golden.py")
            return 1
        print(f"OK {GOLDEN_PATH}")
        return 0
    GOLDEN_PATH.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {GOLDEN_PATH} ({len(text)} bytes)")
    cov = {k: len(v) for k, v in document["coverage"].items()}
    print("coverage:", cov)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
