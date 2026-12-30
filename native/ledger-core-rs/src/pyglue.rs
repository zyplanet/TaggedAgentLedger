//! pyo3 glue: exposes the pure kernel to Python as `ledger_core_rs`.
//!
//! Entry points (batch6 §7):
//!   * `Kernel(ids, blobs, config)` – production build: an index from the
//!     persisted raw index tokens (one UTF-8 blob per document, same order as
//!     `ids`; tokens are separated by Python whitespace — a `"\n"`-joined
//!     token list and a raw `memories.tokens` string tokenise identically);
//!   * `Kernel.search(query_terms, top_k)` – score already-tokenised,
//!     already-normalised query terms and return `[(doc_id, score), ...]`;
//!   * `Kernel.add_document(doc_id, blob)` / `Kernel.set_document(doc_id, blob)`
//!     – mirror the reference's in-place updates so the kernel tracks the
//!     Python index between full rebuilds;
//!   * `Kernel.from_snapshot(...)` – immutable kernel for a scored view
//!     (overlay layer with overridden corpus statistics).
//!
//! Plus `abi_probe()` / `ABI_TAG`, read once by `core/_backend.py` when the
//! backend is attached.

use pyo3::exceptions::PyKeyError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};

use crate::kernel::{Kernel as CoreKernel, KernelConfig};

/// Tag asserted by `core/_backend.py`; bump together with ABI-affecting
/// snapshot changes.
pub const ABI_TAG: &str = "ledger_core_rs/abi3-py311/1";

#[pyclass]
struct Kernel {
    inner: CoreKernel,
}

fn cfg_f64(data: &Bound<'_, PyDict>, key: &str, default: f64) -> PyResult<f64> {
    match data.get_item(key)? {
        Some(v) => v.extract::<f64>(),
        None => Ok(default),
    }
}

fn cfg_usize(data: &Bound<'_, PyDict>, key: &str, default: usize) -> PyResult<usize> {
    match data.get_item(key)? {
        Some(v) => v.extract::<usize>(),
        None => Ok(default),
    }
}

fn read_config(data: Option<&Bound<'_, PyDict>>) -> PyResult<KernelConfig> {
    let d = KernelConfig::default();
    let Some(data) = data else { return Ok(d) };
    let fuzzy = match data.get_item("fuzzy")? {
        Some(v) => v.extract::<bool>()?,
        None => d.fuzzy,
    };
    Ok(KernelConfig {
        k1: cfg_f64(data, "k1", d.k1)?,
        b: cfg_f64(data, "b", d.b)?,
        fuzzy,
        phrase_bonus: cfg_f64(data, "phrase_bonus", d.phrase_bonus)?,
        proximity_bonus: cfg_f64(data, "proximity_bonus", d.proximity_bonus)?,
        proximity_window: cfg_usize(data, "proximity_window", d.proximity_window)?,
        proximity_min_terms: cfg_usize(data, "proximity_min_terms", d.proximity_min_terms)?,
        proximity_min_doc_tokens: cfg_usize(
            data,
            "proximity_min_doc_tokens",
            d.proximity_min_doc_tokens,
        )?,
    })
}

fn read_postings(obj: &Bound<'_, PyAny>) -> PyResult<std::collections::HashMap<String, Vec<(u32, u32)>>> {
    let dict = obj.cast::<PyDict>()?;
    let mut out = std::collections::HashMap::with_capacity(dict.len());
    for (k, v) in dict.iter() {
        let term = k.extract::<String>()?;
        let vlist = v.cast::<PyList>()?;
        let mut plist = Vec::with_capacity(vlist.len());
        for item in vlist.iter() {
            let pair = item.cast::<PyList>()?;
            plist.push((
                pair.get_item(0)?.extract::<u32>()?,
                pair.get_item(1)?.extract::<u32>()?,
            ));
        }
        out.insert(term, plist);
    }
    Ok(out)
}

fn read_pair_postings(obj: &Bound<'_, PyAny>) -> PyResult<std::collections::HashMap<String, Vec<u32>>> {
    let dict = obj.cast::<PyDict>()?;
    let mut out = std::collections::HashMap::with_capacity(dict.len());
    for (k, v) in dict.iter() {
        let key = k.extract::<String>()?;
        let vlist = v.cast::<PyList>()?;
        let mut plist = Vec::with_capacity(vlist.len());
        for item in vlist.iter() {
            plist.push(item.extract::<u32>()?);
        }
        out.insert(key, plist);
    }
    Ok(out)
}

#[pymethods]
impl Kernel {
    #[new]
    #[pyo3(signature = (ids, blobs, config=None))]
    fn new(
        py: Python<'_>,
        ids: Vec<String>,
        blobs: &Bound<'_, PyAny>,
        config: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<Self> {
        // `blobs` is an iterable of bytes objects (one per doc). Extract them
        // with a borrowed `PyBytes::as_bytes` + one copy each instead of the
        // generic `Vec<Vec<u8>>` conversion, which walks every byte through
        // the extractor (12 MB corpus: ~10 ms -> ~3 ms).
        let mut handles: Vec<Bound<'_, PyBytes>> = Vec::with_capacity(ids.len());
        for item in blobs.try_iter()? {
            handles.push(item?.cast::<PyBytes>()?.clone());
        }
        if ids.len() != handles.len() {
            return Err(PyKeyError::new_err(
                "ids and blobs must have the same length",
            ));
        }
        let cfg = read_config(config)?;
        let pairs: Vec<(&str, &[u8])> = ids
            .iter()
            .map(|s| s.as_str())
            .zip(handles.iter().map(|h| h.as_bytes()))
            .collect();
        let inner = py.detach(|| CoreKernel::from_docs_refs(cfg, pairs));
        Ok(Kernel { inner })
    }

    /// Immutable kernel for a scored view: layer documents plus overridden
    /// corpus statistics (`df_order`/`n`/`avgdl`, `seqs_ok`).
    #[staticmethod]
    #[pyo3(signature = (ids, lens, df_order, postings, pair_postings, seqs, seqs_ok, n, avgdl, config=None))]
    #[allow(clippy::too_many_arguments)]
    fn from_snapshot(
        ids: Vec<String>,
        lens: Vec<u32>,
        df_order: Vec<(String, u32)>,
        postings: &Bound<'_, PyAny>,
        pair_postings: &Bound<'_, PyAny>,
        seqs: Vec<Vec<String>>,
        seqs_ok: bool,
        n: u32,
        avgdl: f64,
        config: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<Self> {
        let cfg = read_config(config)?;
        Ok(Kernel {
            inner: CoreKernel::from_snapshot(
                cfg,
                ids,
                lens,
                df_order,
                read_postings(postings)?,
                read_pair_postings(pair_postings)?,
                seqs,
                seqs_ok,
                n,
                avgdl,
            ),
        })
    }

    /// Reference `BM25.add_document`; False when the id is already indexed.
    fn add_document(&mut self, doc_id: &str, blob: &[u8]) -> bool {
        self.inner.add_document(doc_id, blob)
    }

    /// Reference `BM25.set_document`; False when the id is unknown.
    fn set_document(&mut self, doc_id: &str, blob: &[u8]) -> bool {
        self.inner.set_document(doc_id, blob)
    }

    /// Score already-tokenised, already-normalised query terms.
    #[pyo3(signature = (query_terms, top_k=10))]
    fn search(
        &self,
        py: Python<'_>,
        query_terms: Vec<String>,
        top_k: usize,
    ) -> PyResult<Vec<(String, f64)>> {
        Ok(py.detach(|| self.inner.search(&query_terms, top_k)))
    }

    /// Diagnostic/probe entry point: expanded query terms.
    fn expand_terms(&self, terms: Vec<String>) -> Vec<String> {
        self.inner.expand_terms(&terms)
    }

    /// Reference `BM25._idf_of`.
    fn idf_of(&self, term: &str) -> f64 {
        self.inner.idf_of(term)
    }

    fn doc_ids(&self) -> Vec<String> {
        self.inner.doc_ids()
    }

    fn lens_list(&self) -> Vec<u32> {
        self.inner.lens_list()
    }

    fn total_len(&self) -> u64 {
        self.inner.total_len()
    }

    fn df_items(&self) -> Vec<(String, u32)> {
        self.inner.df_items()
    }

    fn doc_len(&self, doc_id: &str) -> Option<u32> {
        self.inner.doc_len(doc_id)
    }

    fn doc_term_counts(&self, doc_id: &str) -> Option<Vec<(String, u32)>> {
        self.inner.doc_term_counts(doc_id)
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }
}

#[pyfunction]
fn abi_probe() -> &'static str {
    ABI_TAG
}

#[pymodule]
fn ledger_core_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("ABI_TAG", ABI_TAG)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(abi_probe, m)?)?;
    m.add_class::<Kernel>()?;
    Ok(())
}
