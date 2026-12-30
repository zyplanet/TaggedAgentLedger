"""Scoring backend: the Rust kernel when available, vendored Python BM25 otherwise.

Contract (batch6 §7.2-§7.4):

* tokenisation stays in Python: this module only moves *tokens* into the kernel
  at build time and *normalised query terms* at search time;
* ``core/retrieval.py::build_index`` and ``store.search`` keep their signatures —
  the backend is attached to the index object built by ``build_index`` and
  consulted at the single scoring boundary (``search``);
* one probe per process at attach time (import + ABI check). A failed probe
  locks the whole process to Python for its lifetime — it is never retried per
  call, and the reason (``fallback-import`` / ``fallback-abi``) is carried by
  every event through ``impl``;
* a single Rust call that raises is caught here, the same request is scored
  immediately in Python and the event records ``impl='fallback-error'``;
  three consecutive errors trip a circuit breaker that locks Python (one
  WARNING) and stops trying;
* fallback never changes a result: both paths implement the same reference
  semantics (see ``native/ledger-core-rs/src/kernel.rs``).

The injected implementation value is always one of ``IMPLS`` (defined in
``core/obs/model.py``); ``''`` means no scoring ran (short-circuited event or
old row).
"""

from __future__ import annotations

import importlib.util
import logging
import re
import threading
from pathlib import Path
from typing import Any, Iterable, Sequence

from core.obs.model import (
    IMPL_FALLBACK_ABI,
    IMPL_FALLBACK_ERROR,
    IMPL_FALLBACK_IMPORT,
    IMPL_PYTHON,
    IMPL_RUST,
    IMPLS,
)

logger = logging.getLogger(__name__)

MODULE_NAME = "ledger_core_rs"
#: ABI tag compiled into the extension (``abi_probe()``); the probe asserts it.
ABI_TAG = "ledger_core_rs/abi3-py311/1"
#: Consecutive Rust-call errors that trip the circuit breaker for the process.
BREAKER_THRESHOLD = 3

_VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor" / "ledger_core_rs"


def artifact_candidates() -> list[Path]:
    """Built extension modules under ``vendor/ledger_core_rs/`` (.pyd/.so)."""
    if not _VENDOR_DIR.is_dir():
        return []
    found: list[Path] = []
    for suffix in (".pyd", ".so"):
        found.extend(sorted(_VENDOR_DIR.glob(f"{MODULE_NAME}*{suffix}")))
    return found


def config_of(index: Any) -> dict[str, Any]:
    """Scoring configuration read off a vendor BM25 index."""
    keys = (
        "k1",
        "b",
        "fuzzy",
        "phrase_bonus",
        "proximity_bonus",
        "proximity_window",
        "proximity_min_terms",
        "proximity_min_doc_tokens",
    )
    return {k: getattr(index, k) for k in keys if hasattr(index, k)}


def merge_impls(impls: Iterable[str]) -> str:
    """One ``impl`` value for a search that scored several sub-indexes.

    All parts agreeing -> that value. Otherwise the event is *not* reported as
    ``rust`` (acceptance slices on ``impl='rust'`` must mean every scored part
    ran in Rust): a mixed run records ``fallback-error`` when one part hit the
    error path, otherwise ``python``.
    """
    values = [str(v) for v in impls if v]
    if not values:
        return ""
    first = values[0]
    if all(v == first for v in values):
        return first
    if IMPL_FALLBACK_ERROR in values:
        return IMPL_FALLBACK_ERROR
    return IMPL_PYTHON


def _python_search(index: Any, query: str, top_k: int) -> list:
    """Vendor Python scoring for ``index`` (never recurses into the backend)."""
    fn = getattr(index, "_python_search", None)
    if fn is not None:
        return fn(query, top_k)
    from core.retrieval import b4a_tok  # local import: retrieval imports us

    return b4a_tok.BM25.search(index, query, top_k)


#: Every character Python treats as whitespace except the ``\n`` separator
#: (built from ``str.isspace`` so the set cannot drift from the language).
_WS_OTHER = re.compile(
    "[" + "".join(re.escape(chr(cp)) for cp in range(0x3100) if chr(cp).isspace() and cp != 0x0A) + "]"
)


#: Keep-set for the fast `token_blob` validation pass: ASCII whitespace bytes
#: plus the UTF-8 lead bytes of non-ASCII whitespace characters.
_KEEP_BYTES = frozenset(b" \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\xc2\xe1\xe2\xe3")
_DROP_BYTES = bytes(b for b in range(256) if b not in _KEEP_BYTES)


def token_blob(tokens: "str | Sequence[str]") -> bytes:
    """Token blob for the Rust kernel (contract A1 / A7 addendum).

    ``str`` input is a raw ``memories.tokens`` string: returned UTF-8 encoded
    as-is (no join) and the kernel splits it on runs of Python whitespace,
    exactly like ``str.split()``. A token sequence is joined with ``\\n`` and
    validated first: the kernel treats every non-separator character as part
    of a token, so whitespace inside a token would make the two backends
    diverge silently. Any whitespace in a token (``\\n``, space, tab, any
    ``str.isspace`` character) raises ``ValueError`` — a build failure the
    backend counts as ``fallback-error`` (A4).

    Bytes, not str: pyo3 borrows a PyBytes payload straight from Python,
    while a non-ASCII Python str costs a per-document transcode there.
    """
    if type(tokens) is str:
        # Raw persisted `memories.tokens` string (contract A7 addendum): no
        # join here; the kernel splits it on runs of Python whitespace, which
        # is exactly ``str.split()``, so this equals the list entry's blob.
        return tokens.encode("utf-8")
    text = "\n".join(tokens)
    blob = text.encode("utf-8")
    # Fast validation pass: delete every byte except ASCII whitespace and the
    # UTF-8 lead bytes that can start a non-ASCII whitespace character
    # (C2/E1/E2/E3 cover U+0080..U+0FFF, which holds every one of them). Valid
    # input leaves exactly the `len(tokens) - 1` newline separators. Anything
    # else — other ASCII whitespace, a newline inside a token, or a lead byte
    # — falls back to the exact per-character scan below.
    expected = max(0, len(tokens) - 1)
    kept = blob.translate(None, _DROP_BYTES)
    if len(kept) != expected or kept.count(b"\n") != expected:
        if blob.count(b"\n") != expected:
            raise ValueError("token contains a newline")
        if _WS_OTHER.search(text):
            raise ValueError("token contains whitespace")
    return blob


class Backend:
    """Probe + kernel attach + per-call dispatch + circuit breaker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._probed = False
        self._module: Any = None
        self._reason = ""  # "" while available / not yet probed
        self._consecutive_errors = 0
        self._tripped = False
        # Set by any Rust failure after a successful probe (build_kernel,
        # from_snapshot, search); cleared only by a successful Rust scoring
        # (contract A4). While set, Python-scored events record
        # impl='fallback-error'.
        self._error_latch = False
        self.last_error = ""
        self.last_probe_path = ""

    # -- state -------------------------------------------------------------
    @property
    def available(self) -> bool:
        """True when the process is scoring in Rust right now."""
        return self._module is not None and not self._tripped

    @property
    def reason(self) -> str:
        """Why the backend is not in Rust: '' (available), fallback-import,
        fallback-abi, or 'breaker' after three consecutive call errors."""
        if self._tripped:
            return "breaker"
        if self._module is not None:
            return ""
        return self._reason

    @property
    def consecutive_errors(self) -> int:
        return self._consecutive_errors

    def impl_value(self) -> str:
        """The ``impl`` value an event scored right now would carry (A4).

        ``fallback-error`` while the breaker is latched or a Rust error is
        pending; ``fallback-import`` / ``fallback-abi`` when the probe failed;
        ``rust`` when the kernel is healthy; ``''`` before any probe.
        """
        if self._tripped:
            return IMPL_FALLBACK_ERROR
        if self._module is None:
            return self._reason or ""
        if self._error_latch:
            return IMPL_FALLBACK_ERROR
        return IMPL_RUST

    # -- probe -------------------------------------------------------------
    def probe(self) -> bool:
        """One assembly probe per process: import + ABI check."""
        with self._lock:
            if self._probed:
                return self._module is not None
            self._probed = True
            self._module = None
            self._reason = IMPL_FALLBACK_IMPORT
            paths = artifact_candidates()
            if not paths:
                self.last_error = f"no {MODULE_NAME} artifact under {_VENDOR_DIR}"
                return False
            path = paths[0]
            self.last_probe_path = str(path)
            try:
                spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
                if spec is None or spec.loader is None:
                    raise ImportError(f"cannot load {path.name}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception as exc:  # noqa: BLE001 - any load failure is a fallback
                self.last_error = f"import {path.name}: {type(exc).__name__}: {exc}"
                return False
            self._reason = IMPL_FALLBACK_ABI
            try:
                tag = str(module.abi_probe())
                if tag != ABI_TAG:
                    raise RuntimeError(f"abi tag {tag!r} != {ABI_TAG!r}")
                cfg = {
                    "k1": 1.5, "b": 0.75, "fuzzy": True, "phrase_bonus": 0.3,
                    "proximity_bonus": 1.5, "proximity_window": 40,
                    "proximity_min_terms": 5, "proximity_min_doc_tokens": 0,
                }
                probe_kernel = module.Kernel(["probe"], [b"alpha"], cfg)
                probe_kernel.search(["alpha"], 1)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"abi {path.name}: {type(exc).__name__}: {exc}"
                module = None
                return False
            self._module = module
            self._reason = ""
            return True

    # -- rust error accounting (A4) -----------------------------------------
    def _note_rust_error(self, where: str, exc: Exception) -> None:
        """Count one Rust failure after a successful probe (A4).

        Covers `build_kernel`, `from_snapshot` and `search`. Increments the
        consecutive counter, latches `fallback-error` for Python-scored events
        until a Rust scoring succeeds, and trips the breaker at three.
        """
        self._consecutive_errors += 1
        self._error_latch = True
        self.last_error = f"{where}: {type(exc).__name__}: {exc}"
        logger.warning(
            "ledger scoring: rust %s failed (%d/%d), python fallback: %s",
            where,
            self._consecutive_errors,
            BREAKER_THRESHOLD,
            exc,
        )
        if self._consecutive_errors >= BREAKER_THRESHOLD:
            self._trip()

    # -- build kernel (attach) ---------------------------------------------
    def build_kernel(self, prepared: Sequence[tuple[str, Sequence[str]]], config: dict) -> Any:
        """Build a Rust kernel from ``(doc_id, raw index tokens)`` pairs.

        Returns None (Python index path) when the probe failed, or when the
        kernel refuses the data / ``token_blob`` rejects a token; a failure
        after a successful probe counts as a Rust error (A4: impl becomes
        ``fallback-error`` and the consecutive counter moves).
        """
        if not self.probe():
            return None
        try:
            ids = [doc_id for doc_id, _tokens in prepared]
            blobs = [token_blob(tokens) for _doc, tokens in prepared]
            return self._module.Kernel(ids, blobs, config)
        except Exception as exc:  # noqa: BLE001
            self._note_rust_error("build", exc)
            return None

    # -- snapshot (scored views) -------------------------------------------
    def _snapshot_args(self, view: Any) -> tuple:
        ids = [str(x) for x in view._ids]
        lens = [int(x) for x in view._lens]
        df_order = [(str(term), int(df)) for term, df in view._df.items()]
        postings = {
            str(term): [[int(i), int(tf)] for i, tf in plist]
            for term, plist in view._postings.items()
        }
        pair_postings = {
            str(key): [int(i) for i in docs] for key, docs in view._pair_postings.items()
        }
        seqs = [list(seq) for seq in view._seqs[: len(ids)]]
        seqs_ok = len(view._seqs) == int(view._n)
        return (
            ids,
            lens,
            df_order,
            postings,
            pair_postings,
            seqs,
            seqs_ok,
            int(view._n),
            float(view._avgdl),
            config_of(view),
        )

    @staticmethod
    def _view_signature(view: Any) -> tuple:
        """Statistics the view kernel was built from (cheap staleness guard).

        A scored view is a plain copy; tests and callers may still swap a
        table on it (``plain._seqs = []`` to model proximity off). Comparing
        these four values catches that without re-transferring any table.
        """
        return (int(view._n), float(view._avgdl), len(view._seqs), id(view._df))

    def _kernel_for(self, index: Any) -> Any:
        is_view = bool(getattr(index, "_rs_view", False))
        kernel = getattr(index, "_rs_kernel", None)
        if kernel is not None:
            if not is_view:
                return kernel
            if getattr(index, "_rs_kernel_sig", None) == self._view_signature(index):
                return kernel
        if not is_view or not self.available:
            return None
        with self._lock:
            kernel = getattr(index, "_rs_kernel", None)
            sig = self._view_signature(index)
            if kernel is not None and getattr(index, "_rs_kernel_sig", None) == sig:
                return kernel
            try:
                args = self._snapshot_args(index)
                kernel = self._module.Kernel.from_snapshot(*args)
            except Exception as exc:  # noqa: BLE001
                self._note_rust_error("snapshot", exc)
                return None
            index._rs_kernel = kernel
            index._rs_kernel_sig = sig
            return kernel

    # -- dispatch ----------------------------------------------------------
    def _trip(self) -> None:
        if not self._tripped:
            self._tripped = True
            logger.warning(
                "ledger scoring: rust backend circuit breaker tripped after %d "
                "consecutive errors; locked to python for this process (%s)",
                self._consecutive_errors,
                self.last_error,
            )

    def search(self, index: Any, query: str, top_k: int) -> tuple[list, str]:
        """Score ``query`` and return ``(hits, impl)``; never raises for Rust."""
        if self.available:
            kernel = self._kernel_for(index)
            if kernel is not None:
                try:
                    q_terms = [index.normalize(t) for t in index.query_fn(query)]
                    raw = kernel.search(q_terms, int(top_k))
                    hits = [(str(mid), float(score)) for mid, score in raw]
                    # One successful Rust scoring clears the counter and latch.
                    self._consecutive_errors = 0
                    self._error_latch = False
                    return hits, IMPL_RUST
                except Exception as exc:  # noqa: BLE001 - the single boundary
                    self._note_rust_error("search", exc)
                    return _python_search(index, query, top_k), IMPL_FALLBACK_ERROR
            # Rust is up but this index has no kernel: a plain Python index
            # scores in Python (impl 'python'), unless a Rust error already
            # put the process in the fallback-error state (A4: an index whose
            # kernel build failed scores as fallback-error).
            impl = IMPL_FALLBACK_ERROR if self._error_latch else IMPL_PYTHON
            return _python_search(index, query, top_k), impl
        # Probe failed (fallback-import / fallback-abi) or the breaker is
        # latched (fallback-error): the reason travels with every event.
        return _python_search(index, query, top_k), self.impl_value() or IMPL_PYTHON

_BACKEND = Backend()


def backend() -> Backend:
    """Process-wide backend (probe state and breaker live here)."""
    return _BACKEND


def reset_backend() -> Backend:
    """Test hook: drop probe/breaker state so the next attach probes again."""
    global _BACKEND
    _BACKEND = Backend()
    return _BACKEND


__all__ = [
    "ABI_TAG",
    "BREAKER_THRESHOLD",
    "Backend",
    "IMPLS",
    "IMPL_FALLBACK_ABI",
    "IMPL_FALLBACK_ERROR",
    "IMPL_FALLBACK_IMPORT",
    "IMPL_PYTHON",
    "IMPL_RUST",
    "artifact_candidates",
    "backend",
    "config_of",
    "merge_impls",
    "reset_backend",
    "token_blob",
]
