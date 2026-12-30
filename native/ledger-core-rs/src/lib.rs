//! `ledger_core_rs`: the Rust half of TaggedAgentLedger's BM25 scoring kernel.
//!
//! Pure scoring lives in [`kernel`] and has no pyo3 dependency, so
//! `cargo test --no-default-features` runs the unit tests without linking
//! libpython. The `python` feature (default) adds the pyo3 extension module
//! built by `tools/build_rust.py`.

pub mod kernel;

#[cfg(feature = "python")]
mod pyglue;
