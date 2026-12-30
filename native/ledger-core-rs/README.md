# ledger-core-rs

The Rust half of TaggedAgentLedger's BM25 scoring kernel (issue #3, batch7).

* `src/kernel.rs` – pure scoring kernel (no I/O, no env, no network, no pyo3):
  builds the index from persisted tokens, mirrors the reference BM25
  semantics, scores queries, tracks `add_document` / `set_document`.
* `src/pyglue.rs` – pyo3 binding (`ledger_core_rs` module, abi3-py311).
* `tests/build_bench.rs` – self-contained build-cost benchmark
  (`cargo test --release --no-default-features --test build_bench -- --ignored --nocapture`).

The unit tests run without linking libpython because the pyo3 dependency is an
optional feature:

```sh
cd native/ledger-core-rs
cargo test --no-default-features
```

Build the shipped extension from the repository root:

```sh
python3 tools/build_rust.py            # needs maturin + a Rust toolchain
```

It writes `vendor/ledger_core_rs/ledger_core_rs.abi3.{pyd,so}` (one abi3
artifact for CPython >= 3.11), which `plugin/install.py` ships with
`vendor/**`. Runtime needs neither cargo nor the network; when the artifact is
missing or fails its ABI probe, `core/_backend.py` falls back to the vendored
Python BM25.

Semantics are frozen against `vendor/brain4agent/tokenize.py`; see
`NOTES.md` ("Rust scoring kernel") for the two deliberate differences
(`_expand` visit order, deletion-signature candidate index) and the
`recall_event.impl` value domain.
