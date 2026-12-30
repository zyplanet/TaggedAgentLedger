//! Pure BM25 kernel: the scoring half of `vendor/brain4agent/tokenize.py`
//! (Apache-2.0, see `vendor/brain4agent/LICENSE`), ported to Rust.
//!
//! Scope (batch6 §7.2): tokenisation stays in Python. There are two ways a
//! kernel is created, both pure (no I/O, no env, no network):
//!
//! * `Kernel::from_docs` (+ `add_document` / `set_document`): the production
//!   path. The caller hands over the persisted raw index tokens once per build;
//!   the kernel applies the reference `normalize` (`stem_term`), counts, builds
//!   postings/pair postings/sequences and tracks later in-place writes exactly
//!   like the reference `add_document` / `set_document`.
//! * `Kernel::from_snapshot`: an immutable kernel for a *scored view* — the
//!   store's overlay layers score a layer index through a copy-on-view that
//!   overrides the corpus statistics (`_n`, `_df`, `_avgdl`, padded `_seqs`).
//!   The snapshot carries those overridden statistics plus the layer's own
//!   postings, so the view scores in Rust with the same numbers as the
//!   reference view.
//!
//! Faithful to the reference:
//! * `(-score, insertion order)` tie-break on both the plain and the proximity
//!   path;
//! * ASCII-only `_phrasable` for phrase pairs and proximity windows;
//! * proximity's two gates (`min_terms`, three-window document floor) and the
//!   `len(_seqs) == _n` gate;
//! * pairs and proximity distinct terms are taken from the question *before*
//!   fuzzy expansion (the reference builds both from the pre-expansion terms);
//! * `_expand`: six-letter minimum for query words, five-letter minimum for
//!   vocabulary candidates, best-by-df, first word in `_df` order wins a tie,
//!   `_within_one_edit` shapes;
//! * per-document score added term by term in `q_terms` order, so the
//!   floating-point sum happens in the reference's order;
//! * `add_document` / `set_document` mirror the reference's in-place updates
//!   (df bookkeeping, posting append/replace, pair postings, `_df` insertion
//!   order reset when a term's df drops to zero and comes back).
//!
//! Deliberate difference (documented in NOTES.md):
//! * `_expand` visits unknown query words in first-appearance order; the
//!   reference iterates a `set`, whose order varies with `PYTHONHASHSEED`.
//!   The word chosen per unknown is identical.
//! * the fuzzy candidate table is a deletion-signature index instead of the
//!   reference's full-vocabulary scan (issue #3 entry gate). The candidate
//!   superset is filtered by the same predicate and visited in `_df` order, so
//!   the selection is identical.

use std::borrow::Cow;
use std::collections::HashMap;
use std::sync::{Arc, Mutex};


/// Fast non-cryptographic hasher for the kernel's integer/short-string keys
/// (the default SipHash dominated the 5000-row build budget). Purely internal:
/// nothing here is persisted or exposed.
#[derive(Default, Clone, Copy)]
pub struct FxHasher {
    hash: u64,
}

const FX_SEED: u64 = 0x51_7c_c1_b7_27_22_0a_95;

impl FxHasher {
    #[inline]
    fn add(&mut self, word: u64) {
        self.hash = (self.hash.rotate_left(5) ^ word).wrapping_mul(FX_SEED);
    }
}

impl std::hash::Hasher for FxHasher {
    #[inline]
    fn write(&mut self, bytes: &[u8]) {
        let mut chunks = bytes.chunks_exact(8);
        for c in &mut chunks {
            self.add(u64::from_le_bytes(c.try_into().unwrap_or([0; 8])));
        }
        let rem = chunks.remainder();
        if !rem.is_empty() {
            let mut buf = [0u8; 8];
            buf[..rem.len()].copy_from_slice(rem);
            self.add(u64::from_le_bytes(buf));
        }
    }
    #[inline]
    fn write_u32(&mut self, i: u32) {
        self.add(i as u64);
    }
    #[inline]
    fn write_u64(&mut self, i: u64) {
        self.add(i);
    }
    #[inline]
    fn write_usize(&mut self, i: usize) {
        self.add(i as u64);
    }
    #[inline]
    fn finish(&self) -> u64 {
        self.hash
    }
}

pub type FastMap<K, V> = std::collections::HashMap<K, V, std::hash::BuildHasherDefault<FxHasher>>;
pub type FastSet<K> = std::collections::HashSet<K, std::hash::BuildHasherDefault<FxHasher>>;

#[inline]
fn fx_hash(bytes: &[u8]) -> u32 {
    let mut h: u64 = 0;
    let mut chunks = bytes.chunks_exact(8);
    for c in &mut chunks {
        h = (h.rotate_left(5) ^ u64::from_le_bytes(c.try_into().unwrap_or([0; 8])))
            .wrapping_mul(FX_SEED);
    }
    let rem = chunks.remainder();
    if !rem.is_empty() {
        let mut buf = [0u8; 8];
        buf[..rem.len()].copy_from_slice(rem);
        h = (h.rotate_left(5) ^ u64::from_le_bytes(buf)).wrapping_mul(FX_SEED);
    }
    (h ^ (h >> 32)) as u32
}

/// Open-addressed term dictionary: bytes live in one arena, slots store
/// `(hash32 << 32) | (id + 1)`. Hashing + one probe over a compact table is
/// what keeps the 5000-row build inside its budget (a `HashMap<String, u32>`
/// touches 4 MB of scattered buckets per lookup).
pub struct Interner {
    /// Open-addressing slot table: 0 = empty, else `(hash << 32) | (id + 1)`.
    /// The 32-bit hash tag filters probes without touching the term bytes.
    slots: Vec<u64>,
    mask: usize,
    arena: Vec<u8>,
    spans: Vec<(u32, u32)>,
    hashes: Vec<u32>,
}

impl Interner {
    fn new() -> Self {
        Self::with_capacity(512)
    }

    /// Interner with a slot table sized for `terms` entries (load <= 0.7), so
    /// a bulk merge can skip the incremental grow/rehash chain.
    fn with_capacity(terms: usize) -> Self {
        let mut slots = 1024usize;
        while slots * 7 / 10 < terms {
            slots *= 2;
        }
        Interner {
            slots: vec![0u64; slots],
            mask: slots - 1,
            arena: Vec::new(),
            spans: Vec::new(),
            hashes: Vec::new(),
        }
    }

    /// Term text for `id` (UTF-8 by construction).
    #[inline]
    fn str_of(&self, id: u32) -> &str {
        let (offset, len) = self.spans[id as usize];
        std::str::from_utf8(&self.arena[offset as usize..(offset + len) as usize]).unwrap_or("")
    }

    #[inline]
    fn bytes(&self, id: u32) -> &[u8] {
        let (offset, len) = self.spans[id as usize];
        &self.arena[offset as usize..(offset + len) as usize]
    }

    #[inline]
    fn get(&self, token: &str) -> Option<u32> {
        self.get_hash(token, fx_hash(token.as_bytes()))
    }

    /// Lookup with the token's hash already computed by the caller.
    #[inline]
    fn get_hash(&self, token: &str, hash: u32) -> Option<u32> {
        let bytes = token.as_bytes();
        let mut idx = (hash as usize) & self.mask;
        loop {
            let slot = self.slots[idx];
            if slot == 0 {
                return None;
            }
            if (slot >> 32) as u32 == hash {
                let id = (slot as u32) - 1;
                if self.bytes(id) == bytes {
                    return Some(id);
                }
            }
            idx = (idx + 1) & self.mask;
        }
    }

    #[inline]
    fn insert(&mut self, token: &str) -> u32 {
        let hash = fx_hash(token.as_bytes());
        self.insert_hash(token, hash)
    }

    /// Insert with the token's hash already computed by the caller.
    #[inline]
    fn insert_hash(&mut self, token: &str, hash: u32) -> u32 {
        let bytes = token.as_bytes();
        if (self.spans.len() + 1) * 10 >= self.slots.len() * 7 {
            self.grow();
        }
        let id = self.spans.len() as u32;
        let offset = self.arena.len() as u32;
        self.arena.extend_from_slice(bytes);
        self.spans.push((offset, bytes.len() as u32));
        self.hashes.push(hash);
        self.place(hash, id);
        id
    }

    fn place(&mut self, hash: u32, id: u32) {
        let mut idx = (hash as usize) & self.mask;
        loop {
            let slot = self.slots[idx];
            if slot == 0 {
                self.slots[idx] = ((hash as u64) << 32) | (id as u64 + 1);
                return;
            }
            if (slot >> 32) as u32 == hash && self.bytes((slot as u32) - 1) == self.bytes(id) {
                return; // already present
            }
            idx = (idx + 1) & self.mask;
        }
    }

    fn grow(&mut self) {
        let new_len = self.slots.len() * 2;
        self.slots = vec![0u64; new_len];
        self.mask = new_len - 1;
        for id in 0..self.spans.len() as u32 {
            let hash = self.hashes[id as usize];
            let mut idx = (hash as usize) & self.mask;
            loop {
                if self.slots[idx] == 0 {
                    self.slots[idx] = ((hash as u64) << 32) | (id as u64 + 1);
                    break;
                }
                idx = (idx + 1) & self.mask;
            }
        }
    }

    /// Rebuild an interner from a finished parallel merge: the slot table is
    /// sized for `spans.len()` entries and filled in one linear pass.
    fn from_parts(arena: Vec<u8>, spans: Vec<(u32, u32)>, hashes: Vec<u32>) -> Self {
        let n = spans.len();
        let mut slots = 1024usize;
        while slots * 7 / 10 < n {
            slots *= 2;
        }
        let mut ix = Interner {
            slots: vec![0u64; slots],
            mask: slots - 1,
            arena,
            spans,
            hashes,
        };
        for id in 0..n as u32 {
            let hash = ix.hashes[id as usize];
            ix.place(hash, id);
        }
        ix
    }

    pub fn len(&self) -> usize {
        self.spans.len()
    }

    pub fn is_empty(&self) -> bool {
        self.spans.is_empty()
    }
}

/// Shapes a (normalised) term may have to join an ASCII phrase/proximity set.
pub fn phrasable(term: &str) -> bool {
    term.is_ascii() && term.len() >= 2 && term.bytes().all(|b| b.is_ascii_alphabetic())
}

fn is_ascii_alpha(term: &str) -> bool {
    !term.is_empty() && term.bytes().all(|b| b.is_ascii_alphabetic())
}

/// Port of `brain4agent.tokenize.stem_term` (English inflection folding).
/// ASCII alphabetic terms of four letters or more; everything else passes
/// through untouched, which is why the Latin fold table is not needed here
/// (folding happens in Python tokenisation).
pub fn stem_term(term: &str) -> Cow<'_, str> {
    if term.len() < 4 || !term.is_ascii() || !term.bytes().all(|b| b.is_ascii_alphabetic()) {
        return Cow::Borrowed(term);
    }
    if term.ends_with("ies") && term.len() > 5 {
        let mut s = String::with_capacity(term.len() - 2);
        s.push_str(&term[..term.len() - 3]);
        s.push('y');
        return Cow::Owned(s);
    }
    if term.ends_with("sses") || term.ends_with("shes") || term.ends_with("ches") {
        return Cow::Borrowed(&term[..term.len() - 2]);
    }
    if term.ends_with("ing") && term.len() > 6 {
        let mut stem = &term[..term.len() - 3];
        let b = stem.as_bytes();
        if stem.len() > 3 && b[b.len() - 1] == b[b.len() - 2] {
            stem = &stem[..stem.len() - 1];
        }
        return Cow::Borrowed(stem);
    }
    if term.ends_with("ed") && term.len() > 5 {
        return Cow::Borrowed(&term[..term.len() - 2]);
    }
    if term.ends_with('s') && !term.ends_with("ss") && term.len() > 4 {
        return Cow::Borrowed(&term[..term.len() - 1]);
    }
    Cow::Borrowed(term)
}

/// True when `a` and `b` differ by at most one edit: one substitution, one
/// adjacent transposition, or one insertion/deletion. Mirrors
/// `brain4agent.tokenize._within_one_edit`.
fn within_one_edit_slice<T: PartialEq>(a: &[T], b: &[T]) -> bool {
    if a == b {
        return true;
    }
    let (la, lb) = (a.len(), b.len());
    if la.abs_diff(lb) > 1 {
        return false;
    }
    if la == lb {
        let mut diffs: [usize; 3] = [0; 3];
        let mut nd = 0usize;
        for i in 0..la {
            if a[i] != b[i] {
                if nd == 2 {
                    return false;
                }
                diffs[nd] = i;
                nd += 1;
            }
        }
        if nd == 1 {
            return true;
        }
        return nd == 2
            && diffs[1] == diffs[0] + 1
            && a[diffs[0]] == b[diffs[1]]
            && a[diffs[1]] == b[diffs[0]];
    }
    let (short, long) = if la < lb { (a, b) } else { (b, a) };
    let mut i = 0usize;
    while i < short.len() && short[i] == long[i] {
        i += 1;
    }
    short[i..] == long[i + 1..]
}

/// ASCII input (the only shape the fuzzy path lets through) is compared
/// bytewise, matching the reference's per-code-point comparison for ASCII
/// exactly; anything else is compared per code point.
pub fn within_one_edit(a: &str, b: &str) -> bool {
    if a.is_ascii() && b.is_ascii() {
        return within_one_edit_slice(a.as_bytes(), b.as_bytes());
    }
    let ac: Vec<char> = a.chars().collect();
    let bc: Vec<char> = b.chars().collect();
    within_one_edit_slice(&ac, &bc)
}

/// Deletion signatures of ASCII `term`: the term itself plus every
/// single-deletion string. Two terms within one edit always share at least
/// one signature (substitution/transposition: delete one of the swapped or
/// differing positions; insertion/deletion: the shorter term is the longer
/// term's own signature).
fn signatures(term: &str, out: &mut Vec<String>) {
    out.clear();
    out.push(term.to_string());
    let bytes = term.as_bytes();
    for i in 0..bytes.len() {
        let mut sig = String::with_capacity(bytes.len() - 1);
        // `term` is ASCII here, so every byte slice is valid UTF-8.
        sig.push_str(std::str::from_utf8(&bytes[..i]).unwrap_or(""));
        sig.push_str(std::str::from_utf8(&bytes[i + 1..]).unwrap_or(""));
        out.push(sig);
    }
    out.sort_unstable();
    out.dedup();
}

/// Fraction of distinct query terms that share one window-token span. Mirrors
/// `brain4agent.tokenize.window_proximity`. `q_distinct` keeps `None` for a
/// phrasable query term this index does not contain: it still counts in the
/// denominator (as the reference's `want` does) and never matches a token.
pub fn window_proximity(q_distinct: &[Option<u32>], tokens: &[u32], window: usize) -> f64 {
    if q_distinct.is_empty() || window < 1 {
        return 0.0;
    }
    let mut want: Vec<Option<u32>> = Vec::new();
    let mut wanted: FastSet<Option<u32>> = FastSet::default();
    for t in q_distinct {
        if wanted.insert(*t) {
            want.push(*t);
        }
    }
    if want.is_empty() {
        return 0.0;
    }
    let positions: Vec<usize> = tokens
        .iter()
        .enumerate()
        .filter(|(_, t)| wanted.contains(&Some(**t)))
        .map(|(i, _)| i)
        .collect();
    if positions.is_empty() {
        return 0.0;
    }
    let mut counts: FastMap<u32, i64> = FastMap::default();
    let mut best = 0usize;
    let mut left = 0usize;
    for &pos in &positions {
        let term = tokens[pos];
        *counts.entry(term).or_insert(0) += 1;
        while pos - positions[left] >= window {
            let old = tokens[positions[left]];
            if let Some(e) = counts.get_mut(&old) {
                *e -= 1;
                if *e == 0 {
                    counts.remove(&old);
                }
            }
            left += 1;
        }
        if counts.len() > best {
            best = counts.len();
        }
    }
    best as f64 / want.len() as f64
}

/// Configuration mirrored from the Python index (`retrieval.build_index`).
#[derive(Clone, Copy, Debug)]
pub struct KernelConfig {
    pub k1: f64,
    pub b: f64,
    pub fuzzy: bool,
    pub phrase_bonus: f64,
    pub proximity_bonus: f64,
    pub proximity_window: usize,
    pub proximity_min_terms: usize,
    pub proximity_min_doc_tokens: usize,
}

impl Default for KernelConfig {
    fn default() -> Self {
        KernelConfig {
            k1: 1.5,
            b: 0.75,
            fuzzy: true,
            phrase_bonus: 0.3,
            proximity_bonus: 1.5,
            proximity_window: 40,
            proximity_min_terms: 5,
            proximity_min_doc_tokens: 0,
        }
    }
}

#[derive(Clone)]
struct TermInfo {
    df: u32,
    /// `_df` insertion counter: bumped when df moves 0 -> 1, so sorting by it
    /// reproduces the reference Counter's key order after deletions.
    order_key: u64,
    phrasable: bool,
}

/// Deletion-signature index over the fuzzy vocabulary (`len >= 5`, ASCII
/// alphabetic), kept in the effective `_df` insertion order.
struct FuzzyIndex {
    vocab: Vec<(String, u32)>, // (word, df) in `_df` order
    buckets: FastMap<String, Vec<u32>>,
}

impl FuzzyIndex {
    fn build(words: &[(String, u32)]) -> Self {
        let mut vocab: Vec<(String, u32)> = Vec::with_capacity(words.len());
        let mut buckets: FastMap<String, Vec<u32>> = FastMap::default();
        let mut sigs: Vec<String> = Vec::new();
        for (text, df) in words {
            let vi = vocab.len() as u32;
            vocab.push((text.clone(), *df));
            signatures(text, &mut sigs);
            for sig in sigs.iter() {
                buckets.entry(sig.clone()).or_default().push(vi);
            }
        }
        FuzzyIndex { vocab, buckets }
    }

    /// Best one-edit candidate for `term`. Candidates are visited in `_df`
    /// order (vocab index order), and the first one with the strictly largest
    /// df wins — the reference's loop, exactly.
    fn best_match(&self, term: &str, scratch: &mut Vec<String>, seen: &mut Vec<u32>) -> Option<&str> {
        signatures(term, scratch);
        seen.clear();
        for sig in scratch.iter() {
            if let Some(bucket) = self.buckets.get(sig) {
                seen.extend_from_slice(bucket);
            }
        }
        if seen.is_empty() {
            return None;
        }
        seen.sort_unstable();
        seen.dedup();
        let term_len = term.len();
        let mut best: Option<&str> = None;
        let mut best_df: i64 = -1;
        for &vi in seen.iter() {
            let (candidate, df) = &self.vocab[vi as usize];
            if candidate.len().abs_diff(term_len) > 1 {
                continue;
            }
            if (*df as i64) <= best_df {
                continue;
            }
            if within_one_edit(term, candidate) {
                best = Some(candidate.as_str());
                best_df = *df as i64;
            }
        }
        best
    }
}

/// Number of doc ranges for the parallel build. Both the per-chunk
/// tokenisation and the vocabulary merge are parallel, so one range per
/// thread is the right granularity.
fn choose_chunks(docs: &[(&str, &[u8])], threads: usize) -> usize {
    // Measured on the frozen 5000-row corpus (1.9M tokens / 110k terms):
    // 4 chunks 66 ms, 8 chunks 53 ms, 16 chunks 55 ms of Rust build. Eight
    // chunks keeps the per-chunk dictionary small without over-splitting the
    // partition merge.
    threads.min(8).min(docs.len().max(1)).max(1)
}

/// UTF-8 sequence length from the lead byte.
#[inline]
fn utf8_len(b: u8) -> usize {
    if b < 0x80 {
        1
    } else if b < 0xE0 {
        2
    } else if b < 0xF0 {
        3
    } else {
        4
    }
}

/// Python's whitespace set (`Py_UNICODE_ISSPACE`), i.e. exactly what
/// `str.split()` splits on: ASCII `\t \n \v \f \r`, space, the C0
/// separators `\x1c..\x1f`, the Unicode space separators and NEL.
#[inline]
fn is_py_whitespace(c: char) -> bool {
    if c.is_ascii() {
        matches!(c, '\t' | '\n' | '\u{0b}' | '\u{0c}' | '\r' | ' ' | '\u{1c}'..='\u{1f}')
    } else {
        matches!(
            c,
            '\u{85}'
                | '\u{a0}'
                | '\u{1680}'
                | '\u{2000}'..='\u{200a}'
                | '\u{2028}'
                | '\u{2029}'
                | '\u{202f}'
                | '\u{205f}'
                | '\u{3000}'
        )
    }
}

const fn ascii_ws_table() -> [bool; 256] {
    let mut t = [false; 256];
    let bytes = [0x09u8, 0x0a, 0x0b, 0x0c, 0x0d, 0x20, 0x1c, 0x1d, 0x1e, 0x1f];
    let mut i = 0;
    while i < bytes.len() {
        t[bytes[i] as usize] = true;
        i += 1;
    }
    t
}
const ASCII_WS: [bool; 256] = ascii_ws_table();

/// Split a blob on runs of Python whitespace, skipping leading/trailing ones
/// — identical to `str.split()` on the same text (contract A7 addendum). A
/// list-entry blob is `"\n"`-joined whitespace-free tokens; a str-entry blob
/// is the raw `memories.tokens` string, so both entries tokenise the same.
struct PyTokens<'a> {
    text: &'a str,
    pos: usize,
}

impl<'a> Iterator for PyTokens<'a> {
    type Item = &'a str;

    #[inline]
    fn next(&mut self) -> Option<&'a str> {
        let bytes = self.text.as_bytes();
        let n = bytes.len();
        let mut pos = self.pos;
        loop {
            if pos >= n {
                self.pos = pos;
                return None;
            }
            let b = bytes[pos];
            if b < 0x80 {
                if ASCII_WS[b as usize] {
                    pos += 1;
                    continue;
                }
                break;
            }
            if b < 0xC2 || b > 0xE3 {
                break; // cannot start a whitespace char: the token begins here
            }
            let ch = self.text[pos..].chars().next()?;
            if is_py_whitespace(ch) {
                pos += ch.len_utf8();
                continue;
            }
            break;
        }
        let start = pos;
        loop {
            if pos >= n {
                self.pos = pos;
                return Some(&self.text[start..pos]);
            }
            let b = bytes[pos];
            if b < 0x80 {
                if ASCII_WS[b as usize] {
                    self.pos = pos;
                    return Some(&self.text[start..pos]);
                }
                pos += 1;
            } else if b < 0xC2 || b > 0xE3 {
                pos += utf8_len(b);
            } else {
                let ch = self.text[pos..].chars().next()?;
                if is_py_whitespace(ch) {
                    self.pos = pos;
                    return Some(&self.text[start..pos]);
                }
                pos += ch.len_utf8();
            }
        }
    }
}

#[inline]
fn split_py_tokens(text: &str) -> PyTokens<'_> {
    PyTokens { text, pos: 0 }
}

/// One worker's partial index over a contiguous range of documents.
struct ChunkOut {
    n_docs: usize,
    /// Local term dictionary (text lives in the interner arena, not in a
    /// String per term: a 16-chunk build interns ~1.6M term slots).
    interner: Interner,
    phrasable: Vec<bool>,
    /// Flat postings in doc order: (local term id, local doc, tf).
    postings: Vec<(u32, u32, u32)>,
    df: Vec<u32>,
    seqs: Vec<Vec<u32>>,
    /// (local pair key, local doc position), doc order, one per doc per pair.
    pairs: Vec<(u64, u32)>,
}

/// Index one contiguous doc range with its own interner (local term ids in
/// first-appearance order across the range).
fn build_chunk(docs: &[(&str, &[u8])], phrase_bonus: f64) -> ChunkOut {
    let mut interner = Interner::new();
    let mut phr_flags: Vec<bool> = Vec::new();
    let mut postings: Vec<(u32, u32, u32)> = Vec::new();
    let mut df: Vec<u32> = Vec::new();
    let mut seqs: Vec<Vec<u32>> = Vec::with_capacity(docs.len());
    let mut seen_pos: Vec<u32> = Vec::new();
    let mut pairs: Vec<(u64, u32)> = Vec::new();
    let mut pair_seen: FastSet<u64> = FastSet::default();
    for (local_doc, (_doc_id, blob)) in docs.iter().enumerate() {
        let mut seq: Vec<u32> = Vec::new();
        let mut counts: Vec<(u32, u32)> = Vec::new();
        if !blob.is_empty() {
            if let Ok(text) = std::str::from_utf8(blob) {
                let seps = text.bytes().filter(|b| ASCII_WS[*b as usize]).count();
                seq.reserve(seps + 1);
                counts.reserve(seps + 1);
                for raw in split_py_tokens(text) {
                    let norm = stem_term(raw);
                    let id = match interner.get(norm.as_ref()) {
                        Some(id) => id,
                        None => {
                            let phr = phrasable(norm.as_ref());
                            let id = interner.insert(norm.as_ref());
                            phr_flags.push(phr);
                            df.push(0);
                            seen_pos.push(0);
                            id
                        }
                    };
                    seq.push(id);
                    let pos = seen_pos[id as usize];
                    if pos == 0 {
                        seen_pos[id as usize] = counts.len() as u32 + 1;
                        counts.push((id, 1));
                    } else {
                        counts[pos as usize - 1].1 += 1;
                    }
                }
                for &(id, _) in counts.iter() {
                    seen_pos[id as usize] = 0;
                }
            }
        }
        for &(id, tf) in counts.iter() {
            df[id as usize] += 1;
            postings.push((id, local_doc as u32, tf));
        }
        if phrase_bonus > 0.0 && seq.len() >= 2 {
            pair_seen.clear();
            for w in seq.windows(2) {
                let (a, b) = (w[0], w[1]);
                if phr_flags[a as usize] && phr_flags[b as usize] {
                    let key = pair_key(a, b);
                    if pair_seen.insert(key) {
                        pairs.push((key, local_doc as u32));
                    }
                }
            }
        }
        seqs.push(seq);
    }
    ChunkOut {
        n_docs: docs.len(),
        interner,
        phrasable: phr_flags,
        postings,
        df,
        seqs,
        pairs,
    }
}

/// Posting buffers for the parallel scatter: each entry is the raw start of a
/// `Vec<(u32, u32)>` with capacity == df; worker threads write disjoint ranges
/// and the lengths are set once every thread has joined.
struct SendPtrs(Vec<*mut (u32, u32)>);
unsafe impl Send for SendPtrs {}
unsafe impl Sync for SendPtrs {}

/// Raw base pointer of a pre-reserved `Vec<T>` shared across scoped threads;
/// every thread writes a disjoint index range and the length is published
/// (`set_len`) only after all of them have joined.
struct SendBase<T>(*mut T);
unsafe impl<T> Send for SendBase<T> {}
unsafe impl<T> Sync for SendBase<T> {}

pub struct Kernel {
    cfg: KernelConfig,
    ids: Vec<String>,
    order_map: FastMap<String, u32>,
    /// Per document: normalised token sequence as term ids.
    seqs: Vec<Vec<u32>>,
    lens: Vec<u32>,
    terms: Vec<TermInfo>,
    /// Term dictionary (all terms ever interned; a term is in the reference
    /// `_df` exactly while its df > 0).
    interner: Interner,
    /// Postings by term id (dense, indexed like `terms`): no hash lookups on
    /// the 1.2M posting appends of a 5000-row build.
    postings: Vec<Vec<(u32, u32)>>,
    /// Adjacent phrasable pair (a << 32 | b) -> doc positions, one entry per
    /// document per pair, in insertion order.
    pair_postings: FastMap<u64, Vec<u32>>,
    next_order_key: u64,
    /// Per-document `term id -> position in counts + 1` scratch array (0 =
    /// absent); cleared from the document's own counts, dense like postings.
    seen_pos: Vec<u32>,
    /// Snapshot/scored-view overrides: the effective corpus statistics.
    n_override: Option<u32>,
    avgdl_override: Option<f64>,
    external_df: Option<FastMap<String, u32>>,
    external_df_order: Vec<(String, u32)>,
    seqs_ok: bool,
    fuzzy_cache: Mutex<Option<Arc<FuzzyIndex>>>,
}

impl Kernel {
    pub fn new(cfg: KernelConfig) -> Self {
        Kernel {
            cfg,
            ids: Vec::new(),
            order_map: FastMap::default(),
            seqs: Vec::new(),
            lens: Vec::new(),
            terms: Vec::new(),
            interner: Interner::new(),
            postings: Vec::new(),
            pair_postings: FastMap::default(),
            next_order_key: 0,
            seen_pos: Vec::new(),
            n_override: None,
            avgdl_override: None,
            external_df: None,
            external_df_order: Vec::new(),
            seqs_ok: true,
            fuzzy_cache: Mutex::new(None),
        }
    }

    /// Build a kernel from `(doc_id, raw index tokens)` in insertion order.
    /// Equivalent to the reference `index_tokens`: normalises every token,
    /// counts, builds postings and the pair index.
    pub fn from_docs(cfg: KernelConfig, docs: Vec<(String, Vec<u8>)>) -> Self {
        let refs: Vec<(&str, &[u8])> = docs
            .iter()
            .map(|(id, blob)| (id.as_str(), blob.as_slice()))
            .collect();
        Self::from_docs_refs(cfg, refs)
    }

    /// Build from borrowed `(id, blob)` pairs — the pyo3 entry point can pass
    /// slices straight out of the `PyBytes` objects (no 12 MB copy per build).
    /// The build is synchronous and finishes inside the caller's scope.
    pub fn from_docs_refs(cfg: KernelConfig, docs: Vec<(&str, &[u8])>) -> Self {
        let n_docs = docs.len();
        let threads = std::thread::available_parallelism()
            .map(|v| v.get())
            .unwrap_or(1)
            .clamp(1, 16);
        if n_docs < 256 || threads <= 1 {
            return Self::from_docs_sequential_ref(cfg, docs);
        }
        Self::from_docs_parallel(cfg, docs, threads)
    }

    /// Single-threaded build (reference order: doc by doc, `push_doc`).
    pub fn from_docs_sequential(cfg: KernelConfig, docs: Vec<(String, Vec<u8>)>) -> Self {
        let refs: Vec<(&str, &[u8])> = docs
            .iter()
            .map(|(id, blob)| (id.as_str(), blob.as_slice()))
            .collect();
        Self::from_docs_sequential_ref(cfg, refs)
    }

    fn from_docs_sequential_ref(cfg: KernelConfig, docs: Vec<(&str, &[u8])>) -> Self {
        let mut k = Kernel::new(cfg);
        for (doc_id, blob) in docs {
            k.push_doc(doc_id, blob);
        }
        k
    }

    /// Parallel build: contiguous doc ranges are indexed by independent
    /// workers (own interner, flat postings and sequences); the vocabularies
    /// are then merged by hash partition in parallel and the per-term posting
    /// buffers filled straight from the flat chunk postings.
    ///
    /// The result is identical to the sequential build: global term ids and
    /// their `order_key` follow first appearance across the doc stream (the
    /// key is the composite `(chunk index, local id)` of the first chunk that
    /// sees the term, which is unique and monotonic in first appearance),
    /// posting lists are written in chunk/doc order, `_df` order comes from
    /// sorting by `order_key`, pair postings are rebuilt from the merged
    /// sequences.
    fn from_docs_parallel(cfg: KernelConfig, docs: Vec<(&str, &[u8])>, threads: usize) -> Self {
        use std::sync::atomic::{AtomicU32, AtomicUsize, Ordering};
        let n_docs = docs.len();
        let total_bytes: usize = docs.iter().map(|(_, blob)| blob.len()).sum();
        let chunk_count = choose_chunks(&docs, threads);
        let target = total_bytes / chunk_count + 1;
        let mut ranges: Vec<(usize, usize)> = Vec::with_capacity(chunk_count);
        let mut start = 0usize;
        let mut acc = 0usize;
        for i in 0..n_docs {
            acc += docs[i].1.len();
            if acc >= target && ranges.len() + 1 < chunk_count {
                ranges.push((start, i + 1));
                start = i + 1;
                acc = 0;
            }
        }
        ranges.push((start, n_docs));

        // Phase 1 (parallel): per-chunk tokenisation with a local dictionary;
        // postings are a flat (local term, local doc, tf) list in doc order.
        let outs: Vec<ChunkOut> = std::thread::scope(|scope| {
            let handles: Vec<_> = ranges
                .iter()
                .map(|&(a, b)| {
                    let slice = &docs[a..b];
                    scope.spawn(move || build_chunk(slice, cfg.phrase_bonus))
                })
                .collect();
            handles
                .into_iter()
                .map(|h| h.join().expect("ledger-core-rs chunk build panicked"))
                .collect()
        });
        let n_chunks = outs.len();
        // Phase 2 (parallel): merge the vocabularies by hash partition. Every
        // local term of every chunk lands in exactly one of 64 buckets, so a
        // partition task dedupes and assigns global ids for its terms alone;
        // ids come from one atomic counter (their numeric order is not the
        // `_df` order) and each term keeps its `(chunk, local)` order key.
        const PARTITIONS: usize = 64;
        let buckets: Vec<Vec<Vec<u32>>> = std::thread::scope(|scope| {
            let handles: Vec<_> = outs
                .iter()
                .map(|out| {
                    scope.spawn(move || {
                        let mut b: Vec<Vec<u32>> = (0..PARTITIONS).map(|_| Vec::new()).collect();
                        for local in 0..out.interner.len() as u32 {
                            let h = out.interner.hashes[local as usize];
                            b[(h as usize) & (PARTITIONS - 1)].push(local);
                        }
                        b
                    })
                })
                .collect();
            handles
                .into_iter()
                .map(|h| h.join().expect("ledger-core-rs vocab bucket panicked"))
                .collect()
        });
        let upper: usize = outs.iter().map(|o| o.interner.len()).sum();
        let arena_cap: usize = outs.iter().map(|o| o.interner.arena.len()).sum();
        let mut g_terms: Vec<TermInfo> = Vec::with_capacity(upper);
        let mut g_spans: Vec<(u32, u32)> = Vec::with_capacity(upper);
        let mut g_hashes: Vec<u32> = Vec::with_capacity(upper);
        let mut arena: Vec<u8> = Vec::with_capacity(arena_cap);
        let mut chunk_maps: Vec<Vec<u32>> = outs
            .iter()
            .map(|o| Vec::with_capacity(o.interner.len()))
            .collect();
        let mut chunk_starts: Vec<Vec<u32>> = outs
            .iter()
            .map(|o| Vec::with_capacity(o.interner.len()))
            .collect();
        let terms_base = SendBase(g_terms.as_mut_ptr());
        let spans_base = SendBase(g_spans.as_mut_ptr());
        let hashes_base = SendBase(g_hashes.as_mut_ptr());
        let arena_base = SendBase(arena.as_mut_ptr());
        let map_bases: Vec<SendBase<u32>> = chunk_maps
            .iter_mut()
            .map(|v| SendBase(v.as_mut_ptr()))
            .collect();
        let start_bases: Vec<SendBase<u32>> = chunk_starts
            .iter_mut()
            .map(|v| SendBase(v.as_mut_ptr()))
            .collect();
        let next_id = AtomicU32::new(0);
        let arena_bump = AtomicUsize::new(0);
        struct PartEntry {
            gid: u32,
            df: u32,
        }
        std::thread::scope(|scope| {
            // One worker per thread; worker w handles partitions w, w+threads, ...
            for w in 0..threads.min(PARTITIONS) {
                let outs_ref = &outs;
                let buckets_ref = &buckets;
                let map_bases_ref = &map_bases;
                let start_bases_ref = &start_bases;
                let terms_base = &terms_base;
                let spans_base = &spans_base;
                let hashes_base = &hashes_base;
                let arena_base = &arena_base;
                let next_id = &next_id;
                let arena_bump = &arena_bump;
                scope.spawn(move || {
                    for p in (w..PARTITIONS).step_by(threads.max(1)) {
                    let mut local: FastMap<&str, u32> = FastMap::default();
                    let mut entries: Vec<PartEntry> = Vec::new();
                    for (ci, out) in outs_ref.iter().enumerate() {
                        for &lid in buckets_ref[ci][p].iter() {
                            let hash = out.interner.hashes[lid as usize];
                            let text = out.interner.str_of(lid);
                            let ei = match local.get(text) {
                                Some(&i) => i as usize,
                                None => {
                                    let gid = next_id.fetch_add(1, Ordering::Relaxed);
                                    let off = arena_bump.fetch_add(text.len(), Ordering::Relaxed);
                                    unsafe {
                                        std::ptr::copy_nonoverlapping(
                                            text.as_ptr(),
                                            arena_base.0.add(off),
                                            text.len(),
                                        );
                                        *spans_base.0.add(gid as usize) =
                                            (off as u32, text.len() as u32);
                                        *hashes_base.0.add(gid as usize) = hash;
                                        *terms_base.0.add(gid as usize) = TermInfo {
                                            df: 0,
                                            order_key: ((ci as u64) << 40) | (lid as u64),
                                            phrasable: out.phrasable[lid as usize],
                                        };
                                    }
                                    let i = entries.len() as u32;
                                    entries.push(PartEntry { gid, df: 0 });
                                    local.insert(text, i);
                                    i as usize
                                }
                            };
                            let e = &mut entries[ei];
                            unsafe {
                                *map_bases_ref[ci].0.add(lid as usize) = e.gid;
                                *start_bases_ref[ci].0.add(lid as usize) = e.df;
                            }
                            e.df += out.df[lid as usize];
                        }
                    }
                    for e in entries.iter() {
                        unsafe {
                            (*terms_base.0.add(e.gid as usize)).df = e.df;
                        }
                    }
                    }
                });
            }
        });
        let n_terms = next_id.load(Ordering::Relaxed) as usize;
        unsafe {
            g_terms.set_len(n_terms);
            g_spans.set_len(n_terms);
            g_hashes.set_len(n_terms);
            arena.set_len(arena_bump.load(Ordering::Relaxed));
            for (m, o) in chunk_maps.iter_mut().zip(outs.iter()) {
                m.set_len(o.interner.len());
            }
            for (m, o) in chunk_starts.iter_mut().zip(outs.iter()) {
                m.set_len(o.interner.len());
            }
        }
        let mut k = Kernel::new(cfg);
        k.terms = g_terms;
        k.interner = Interner::from_parts(arena, g_spans, g_hashes);
        k.seen_pos = vec![0u32; n_terms];

        // Phase 3 (parallel): allocate each term's posting buffer with exact
        // capacity, scatter the flat chunk postings straight into their slots
        // and remap sequences and pairs to global ids.
        let mut postings: Vec<Vec<(u32, u32)>> = vec![Vec::new(); n_terms];
        {
            let step = (n_terms + threads - 1) / threads.max(1);
            std::thread::scope(|scope| {
                for (ps, ts) in postings
                    .chunks_mut(step.max(1))
                    .zip(k.terms.chunks(step.max(1)))
                {
                    scope.spawn(move || {
                        for (v, t) in ps.iter_mut().zip(ts.iter()) {
                            *v = Vec::with_capacity(t.df as usize);
                        }
                    });
                }
            });
        }
        let ptrs: Vec<*mut (u32, u32)> = postings.iter_mut().map(|v| v.as_mut_ptr()).collect();
        let mut offsets: Vec<u32> = Vec::with_capacity(n_chunks);
        let mut off = 0u32;
        for out in outs.iter() {
            offsets.push(off);
            off += out.n_docs as u32;
        }
        struct RemapOut {
            seqs: Vec<Vec<u32>>,
            pairs: Vec<(u64, u32)>,
        }
        let ptrs = SendPtrs(ptrs);
        let remapped: Vec<RemapOut> = std::thread::scope(|scope| {
            let handles: Vec<_> = outs
                .iter()
                .enumerate()
                .map(|(ci, out)| {
                    let map = &chunk_maps[ci];
                    let st = &chunk_starts[ci];
                    let doc_off = offsets[ci];
                    let ptrs = &ptrs;
                    scope.spawn(move || {
                        let mut cursor: Vec<u32> = st.clone();
                        for &(local, ldoc, tf) in out.postings.iter() {
                            let li = local as usize;
                            let gid = map[li] as usize;
                            let pos = cursor[li] as usize;
                            cursor[li] += 1;
                            unsafe {
                                *ptrs.0[gid].add(pos) = (ldoc + doc_off, tf);
                            }
                        }
                        let seqs: Vec<Vec<u32>> = out
                            .seqs
                            .iter()
                            .map(|seq| seq.iter().map(|&li| map[li as usize]).collect())
                            .collect();
                        let pairs: Vec<(u64, u32)> = out
                            .pairs
                            .iter()
                            .map(|&(key, ldoc)| {
                                let a = map[(key >> 32) as usize];
                                let b = map[(key as u32) as usize];
                                (pair_key(a, b), ldoc + doc_off)
                            })
                            .collect();
                        RemapOut { seqs, pairs }
                    })
                })
                .collect();
            handles
                .into_iter()
                .map(|h| h.join().expect("ledger-core-rs remap panicked"))
                .collect()
        });
        // Every slot below df was written above; publish the lengths.
        for (v, t) in postings.iter_mut().zip(k.terms.iter()) {
            unsafe {
                v.set_len(t.df as usize);
            }
        }
        k.postings = postings;
        k.seqs = Vec::with_capacity(n_docs);
        k.lens = Vec::with_capacity(n_docs);
        for ro in remapped.into_iter() {
            for seq in ro.seqs.into_iter() {
                k.lens.push(seq.len() as u32);
                k.seqs.push(seq);
            }
            for (key, doc) in ro.pairs.into_iter() {
                k.pair_postings.entry(key).or_default().push(doc);
            }
        }
        k.ids = docs.iter().map(|(id, _)| id.to_string()).collect();
        for (idx, id) in k.ids.iter().enumerate() {
            k.order_map.insert(id.clone(), idx as u32);
        }
        // Terms added later (add_document/set_document) join `_df` at the end.
        k.next_order_key = ((n_chunks as u64) + 1) << 40;
        k
    }

    /// Immutable kernel for a scored view (overlay layer with overridden
    /// corpus statistics). Mirrors `_scored_view` in `core/index_registry.py`:
    /// ids/lens/seqs/postings are the layer's own, `df_order`/`n`/`avgdl` are
    /// the union statistics and `seqs_ok` is `len(view._seqs) == view._n`.
    pub fn from_snapshot(
        cfg: KernelConfig,
        ids: Vec<String>,
        lens: Vec<u32>,
        df_order: Vec<(String, u32)>,
        postings: HashMap<String, Vec<(u32, u32)>>,
        pair_postings: HashMap<String, Vec<u32>>,
        seqs: Vec<Vec<String>>,
        seqs_ok: bool,
        n: u32,
        avgdl: f64,
    ) -> Self {
        let mut k = Kernel::new(cfg);
        k.n_override = Some(n);
        k.avgdl_override = Some(avgdl);
        k.seqs_ok = seqs_ok;
        let mut df_map: FastMap<String, u32> = FastMap::with_capacity_and_hasher(df_order.len(), Default::default());
        for (term, df) in df_order.iter() {
            df_map.insert(term.clone(), *df);
        }
        k.external_df_order = df_order;
        k.external_df = Some(df_map);
        k.order_map = ids
            .iter()
            .enumerate()
            .map(|(i, s)| (s.clone(), i as u32))
            .collect();
        k.ids = ids;
        k.lens = lens;
        // Term ids for the layer's own vocabulary come from its postings keys;
        // their df is the effective (union) df, which is what idf must use.
        let mut pending_postings: Vec<(u32, Vec<(u32, u32)>)> = Vec::with_capacity(postings.len());
        for (text, plist) in postings.into_iter() {
            let df = k
                .external_df
                .as_ref()
                .and_then(|m| m.get(&text).copied())
                .unwrap_or(0);
            let phr = phrasable(&text);
            let id = k.interner.insert(&text);
            k.terms.push(TermInfo {
                df,
                order_key: 0,
                phrasable: phr,
            });
            pending_postings.push((id, plist));
        }
        for (key, docs) in pair_postings.into_iter() {
            if let Some((a, b)) = key.split_once(' ') {
                if let (Some(ai), Some(bi)) = (k.interner.get(a), k.interner.get(b)) {
                    k.pair_postings.insert(pair_key(ai, bi), docs);
                }
            }
        }
        let cap = k.terms.len();
        for seq in seqs.into_iter() {
            let mut ids: Vec<u32> = Vec::with_capacity(seq.len());
            for tok in seq.into_iter() {
                let id = match k.interner.get(&tok) {
                    Some(id) => id,
                    None => {
                        // A token whose postings entry was dropped (should not
                        // happen for a layer index); keep the sequence length.
                        let id = k.interner.insert(&tok);
                        let phr = phrasable(&tok);
                        k.terms.push(TermInfo {
                            df: 0,
                            order_key: 0,
                            phrasable: phr,
                        });
                        id
                    }
                };
                ids.push(id);
            }
            k.seqs.push(ids);
        }
        let _ = cap;
        k.postings = vec![Vec::new(); k.terms.len()];
        for (id, plist) in pending_postings {
            k.postings[id as usize] = plist;
        }
        k.seen_pos = vec![0; k.terms.len()];
        k
    }

    #[inline]
    fn n(&self) -> u32 {
        self.n_override.unwrap_or(self.ids.len() as u32)
    }

    pub fn len(&self) -> usize {
        self.n() as usize
    }

    pub fn is_empty(&self) -> bool {
        self.n() == 0
    }

    fn invalidate_fuzzy(&self) {
        if let Ok(mut guard) = self.fuzzy_cache.lock() {
            *guard = None;
        }
    }

    /// Activate a pending term: df 0 -> 1, joins `_df` at the end (the
    /// reference Counter inserts new keys at the end of its order).
    fn activate(&mut self, id: u32) {
        let key = self.next_order_key;
        self.next_order_key += 1;
        let info = &mut self.terms[id as usize];
        info.df = 1;
        info.order_key = key;
    }

    /// Tokenise a blob (tokens separated by Python whitespace) into
    /// normalised term ids.
    /// `counts` receives `(term_id, tf)` in first-occurrence order, exactly
    /// like the reference `Counter(seq).items()`.
    fn encode(&mut self, blob: &[u8]) -> (Vec<u32>, Vec<(u32, u32)>) {
        let mut seq: Vec<u32> = Vec::new();
        let mut counts: Vec<(u32, u32)> = Vec::new();
        if blob.is_empty() {
            return (seq, counts);
        }
        let text = match std::str::from_utf8(blob) {
            Ok(t) => t,
            Err(_) => return (seq, counts), // callers always send UTF-8
        };
        let seps = text.bytes().filter(|b| ASCII_WS[*b as usize]).count();
        seq.reserve(seps + 1);
        counts.reserve(seps + 1);
        for raw in split_py_tokens(text) {
            let norm = stem_term(raw);
            let id = match self.interner.get(norm.as_ref()) {
                Some(id) => id,
                None => {
                    let phr = phrasable(norm.as_ref());
                    let id = self.interner.insert(norm.as_ref());
                    self.terms.push(TermInfo {
                        df: 0,
                        order_key: 0,
                        phrasable: phr,
                    });
                    self.postings.push(Vec::new());
                    self.seen_pos.push(0);
                    id
                }
            };
            seq.push(id);
            let pos = self.seen_pos[id as usize];
            if pos == 0 {
                self.seen_pos[id as usize] = counts.len() as u32 + 1;
                counts.push((id, 1));
            } else {
                counts[pos as usize - 1].1 += 1;
            }
        }
        for &(id, _) in counts.iter() {
            self.seen_pos[id as usize] = 0;
        }
        (seq, counts)
    }

    fn apply_counts(&mut self, idx: u32, counts: &[(u32, u32)]) {
        for &(id, tf) in counts {
            if self.terms[id as usize].df == 0 {
                self.activate(id);
            } else {
                self.terms[id as usize].df += 1;
            }
            self.postings[id as usize].push((idx, tf));
        }
    }

    /// Pair postings for one document's sequence (first-occurrence order,
    /// one entry per pair per document).
    fn pairs_of_ids(&self, seq: &[u32]) -> Vec<u64> {
        let mut out: Vec<u64> = Vec::new();
        if self.cfg.phrase_bonus <= 0.0 || seq.len() < 2 {
            return out;
        }
        let mut seen: FastSet<u64> = FastSet::default();
        for w in seq.windows(2) {
            let (a, b) = (w[0], w[1]);
            if self.terms[a as usize].phrasable && self.terms[b as usize].phrasable {
                let key = pair_key(a, b);
                if seen.insert(key) {
                    out.push(key);
                }
            }
        }
        out
    }

    fn push_doc(&mut self, doc_id: &str, blob: &[u8]) {
        let idx = self.ids.len() as u32;
        let (seq, counts) = self.encode(blob);
        self.apply_counts(idx, &counts);
        let pairs = self.pairs_of_ids(&seq);
        for key in pairs {
            self.pair_postings.entry(key).or_default().push(idx);
        }
        self.ids.push(doc_id.to_string());
        self.order_map.insert(doc_id.to_string(), idx);
        self.lens.push(seq.len() as u32);
        self.seqs.push(seq);
        self.invalidate_fuzzy();
    }

    /// Reference `BM25.add_document`: append one document, False when the id
    /// is already indexed (or the kernel is an immutable snapshot).
    pub fn add_document(&mut self, doc_id: &str, blob: &[u8]) -> bool {
        if self.n_override.is_some() || self.order_map.contains_key(doc_id) {
            return false;
        }
        self.push_doc(doc_id, blob);
        true
    }

    /// Reference `BM25.set_document`: replace a document's terms in place,
    /// touching only the terms that differ. False when the id is unknown (or
    /// the kernel is an immutable snapshot).
    pub fn set_document(&mut self, doc_id: &str, blob: &[u8]) -> bool {
        if self.n_override.is_some() {
            return false;
        }
        let idx = match self.order_map.get(doc_id) {
            Some(v) => *v,
            None => return false,
        };
        let old_seq = self.seqs[idx as usize].clone();
        let (new_seq, new_counts) = self.encode(blob);
        let old_counts = counts_of(&old_seq);
        let new_set: FastSet<u32> = new_counts.iter().map(|(id, _)| *id).collect();
        let old_set: FastSet<u32> = old_counts.iter().map(|(id, _)| *id).collect();
        // Terms that left the document.
        for &(id, _) in old_counts.iter() {
            if new_set.contains(&id) {
                continue;
            }
            self.terms[id as usize].df -= 1;
            let posting = &mut self.postings[id as usize];
            if let Some(pos) = posting.iter().position(|(doc, _)| *doc == idx) {
                posting.remove(pos);
            }
        }
        // Terms that entered or changed frequency.
        for &(id, tf) in new_counts.iter() {
            if old_set.contains(&id) {
                for entry in self.postings[id as usize].iter_mut() {
                    if entry.0 == idx {
                        entry.1 = tf;
                        break;
                    }
                }
            } else {
                if self.terms[id as usize].df == 0 {
                    self.activate(id);
                } else {
                    self.terms[id as usize].df += 1;
                }
                self.postings[id as usize].push((idx, tf));
            }
        }
        if self.cfg.phrase_bonus > 0.0 {
            let old_pairs: FastSet<u64> = self.pairs_of_ids(&old_seq).into_iter().collect();
            let new_pairs_list = self.pairs_of_ids(&new_seq);
            let new_pairs: FastSet<u64> = new_pairs_list.iter().copied().collect();
            for key in old_pairs.difference(&new_pairs) {
                if let Some(docs) = self.pair_postings.get_mut(key) {
                    if let Some(pos) = docs.iter().position(|d| *d == idx) {
                        docs.remove(pos);
                    }
                    if docs.is_empty() {
                        self.pair_postings.remove(key);
                    }
                }
            }
            for key in new_pairs_list {
                if old_pairs.contains(&key) {
                    continue;
                }
                self.pair_postings.entry(key).or_default().push(idx);
            }
        }
        self.seqs[idx as usize] = new_seq;
        self.lens[idx as usize] = self.seqs[idx as usize].len() as u32;
        self.invalidate_fuzzy();
        true
    }

    /// Effective df of a query/vocabulary term: the union `_df` for a snapshot
    /// view, the active-term table otherwise. `None` = the reference `_df`
    /// does not contain the term.
    fn df_of_text(&self, text: &str) -> Option<u32> {
        if let Some(map) = &self.external_df {
            return map.get(text).copied().filter(|d| *d > 0);
        }
        self.interner
            .get(text)
            .map(|id| self.terms[id as usize].df)
            .filter(|d| *d > 0)
    }

    fn fuzzy_index(&self) -> Arc<FuzzyIndex> {
        {
            let guard = self.fuzzy_cache.lock().unwrap();
            if let Some(ix) = guard.as_ref() {
                return ix.clone();
            }
        }
        // Eligible vocabulary in `_df` order: the reference
        // `_fuzzy_candidates()` filter (len >= 5, ASCII alphabetic).
        let mut words: Vec<(String, u32)> = Vec::new();
        if let Some(map) = &self.external_df {
            for (term, df) in self.external_df_order.iter() {
                if *df == 0 {
                    continue;
                }
                if term.len() < 5 || !term.is_ascii() || !is_ascii_alpha(term) {
                    continue;
                }
                let _ = map;
                words.push((term.clone(), *df));
            }
        } else {
            let mut active: Vec<(u64, &str, u32)> = self
                .terms
                .iter()
                .enumerate()
                .filter(|(i, t)| {
                    t.df > 0 && {
                        let s = self.interner.str_of(*i as u32);
                        s.len() >= 5 && s.is_ascii() && is_ascii_alpha(s)
                    }
                })
                .map(|(i, t)| (t.order_key, self.interner.str_of(i as u32), t.df))
                .collect();
            active.sort_unstable_by_key(|w| w.0);
            words.reserve(active.len());
            for (_, text, df) in active {
                words.push((text.to_string(), df));
            }
        }
        let ix = Arc::new(FuzzyIndex::build(&words));
        let mut guard = self.fuzzy_cache.lock().unwrap();
        *guard = Some(ix.clone());
        ix
    }

    /// Unknown-term eligibility of reference `_expand`.
    fn expandable(&self, term: &str) -> bool {
        self.cfg.fuzzy
            && self.df_of_text(term).is_none()
            && term.len() >= 6
            && term.is_ascii()
            && is_ascii_alpha(term)
    }

    fn best_expansion(&self, term: &str) -> Option<String> {
        let ix = self.fuzzy_index();
        let mut scratch: Vec<String> = Vec::new();
        let mut seen: Vec<u32> = Vec::new();
        ix.best_match(term, &mut scratch, &mut seen)
            .map(|s| s.to_string())
    }

    /// Reference `_idf_of`: 0.0 for a term the corpus does not contain.
    pub fn idf_of(&self, term: &str) -> f64 {
        let n = self.n();
        if n == 0 {
            return 0.0;
        }
        match self.df_of_text(term) {
            None => 0.0,
            Some(df) => {
                let nf = n as f64;
                let dff = df as f64;
                (1.0 + (nf - dff + 0.5) / (dff + 0.5)).ln()
            }
        }
    }

    /// Document ids in insertion order (`_ids` / `_order` keys).
    pub fn doc_ids(&self) -> Vec<String> {
        self.ids.clone()
    }

    /// Document lengths in insertion order (`_lens`).
    pub fn lens_list(&self) -> Vec<u32> {
        self.lens.clone()
    }

    /// `sum(_lens)` (OverlayLayer.fresh / overlay union statistics).
    pub fn total_len(&self) -> u64 {
        self.lens.iter().map(|x| *x as u64).sum()
    }

    /// Effective `_df` in `_df` insertion order: `(term, df)` pairs.
    pub fn df_items(&self) -> Vec<(String, u32)> {
        if self.external_df.is_some() {
            return self
                .external_df_order
                .iter()
                .filter(|(_, df)| *df > 0)
                .cloned()
                .collect();
        }
        let mut v: Vec<(u64, String, u32)> = self
            .terms
            .iter()
            .enumerate()
            .filter(|(_, t)| t.df > 0)
            .map(|(i, t)| (t.order_key, self.interner.str_of(i as u32).to_string(), t.df))
            .collect();
        v.sort_unstable_by_key(|x| x.0);
        v.into_iter().map(|(_, t, d)| (t, d)).collect()
    }

    /// Document length by id (`_lens[_order[id]]`), None when unknown.
    pub fn doc_len(&self, doc_id: &str) -> Option<u32> {
        self.order_map
            .get(doc_id)
            .map(|i| self.lens[*i as usize])
    }

    /// Per-document term counts by id in first-occurrence order (the
    /// reference `_docs[pos]` Counter), None when the document is unknown.
    pub fn doc_term_counts(&self, doc_id: &str) -> Option<Vec<(String, u32)>> {
        let idx = *self.order_map.get(doc_id)? as usize;
        let seq = self.seqs.get(idx)?;
        let counts = counts_of(seq);
        Some(
            counts
                .into_iter()
                .map(|(id, tf)| (self.interner.str_of(id).to_string(), tf))
                .collect(),
        )
    }

    /// Diagnostic/probe entry point: expanded term list (reference `_expand`
    /// with canonical first-appearance visit order).
    pub fn expand_terms(&self, terms: &[String]) -> Vec<String> {
        if !self.cfg.fuzzy {
            return terms.to_vec();
        }
        let mut out: Vec<String> = terms.to_vec();
        let mut visited: FastSet<&str> = FastSet::default();
        for term in terms {
            if !visited.insert(term.as_str()) || !self.expandable(term) {
                continue;
            }
            if let Some(best) = self.best_expansion(term) {
                if !out.iter().any(|x| *x == best) {
                    out.push(best);
                }
            }
        }
        out
    }

    pub fn search(&self, query_terms: &[String], top_k: usize) -> Vec<(String, f64)> {
        let n = self.n();
        if n == 0 || top_k == 0 || query_terms.is_empty() {
            return Vec::new();
        }
        // Pairs and proximity terms come from the question as asked (the
        // reference builds both from `q_terms` before `_expand`).
        let mut q_pairs: Vec<(String, String)> = Vec::new();
        if self.cfg.phrase_bonus > 0.0 {
            for w in query_terms.windows(2) {
                if phrasable(&w[0]) && phrasable(&w[1]) {
                    q_pairs.push((w[0].clone(), w[1].clone()));
                }
            }
        }
        let mut q_distinct: Vec<Option<u32>> = Vec::new();
        if self.cfg.proximity_bonus > 0.0 {
            let mut seen: FastSet<&str> = FastSet::default();
            for t in query_terms {
                if phrasable(t) && seen.insert(t.as_str()) {
                    q_distinct.push(self.interner.get(t.as_str()));
                }
            }
        }
        let mut q_terms: Vec<String> = query_terms.to_vec();
        if self.cfg.fuzzy {
            let mut visited: FastSet<&str> = FastSet::default();
            for t in query_terms {
                if !visited.insert(t.as_str()) || !self.expandable(t) {
                    continue;
                }
                if let Some(best) = self.best_expansion(t) {
                    if !q_terms.iter().any(|x| *x == best) {
                        q_terms.push(best);
                    }
                }
            }
        }
        // Candidate documents: postings of every term this index knows.
        let mut candidates: FastSet<u32> = FastSet::default();
        for term in q_terms.iter() {
            if let Some(id) = self.interner.get(term.as_str()) {
                for (idx, _) in self.postings[id as usize].iter() {
                    candidates.insert(*idx);
                }
            }
        }
        if candidates.is_empty() {
            return Vec::new();
        }
        // avgdl: reference `_touch_stats` = sum(lens) / n (exact integer sum);
        // a snapshot carries the view's own value.
        let avgdl = match self.avgdl_override {
            Some(v) => {
                if v != 0.0 {
                    v
                } else {
                    1.0
                }
            }
            None => {
                let total: u64 = self.lens.iter().map(|x| *x as u64).sum();
                let value = total as f64 / n as f64;
                if value != 0.0 {
                    value
                } else {
                    1.0
                }
            }
        };
        let nf = n as f64;
        let mut idf: FastMap<&str, f64> = FastMap::default();
        for term in q_terms.iter() {
            if idf.contains_key(term.as_str()) {
                continue;
            }
            let value = match self.df_of_text(term) {
                None => 0.0,
                Some(df) => {
                    let dff = df as f64;
                    (1.0 + (nf - dff + 0.5) / (dff + 0.5)).ln()
                }
            };
            idf.insert(term.as_str(), value);
        }
        let mut pair_bonus: FastMap<u32, f64> = FastMap::default();
        for (a, b) in q_pairs.iter() {
            let (ai, bi) = match (self.interner.get(a.as_str()), self.interner.get(b.as_str())) {
                (Some(a), Some(b)) => (a, b),
                _ => continue,
            };
            if let Some(posts) = self.pair_postings.get(&pair_key(ai, bi)) {
                let weight = idf.get(a.as_str()).copied().unwrap_or(0.0)
                    + idf.get(b.as_str()).copied().unwrap_or(0.0);
                for idx in posts {
                    *pair_bonus.entry(*idx).or_insert(0.0) += weight;
                }
            }
        }
        // Per-document score accumulated term by term in `q_terms` order.
        let (k1, b) = (self.cfg.k1, self.cfg.b);
        let mut norms: FastMap<u32, f64> = FastMap::with_capacity_and_hasher(candidates.len(), Default::default());
        for idx in candidates.iter() {
            let dl = self.lens[*idx as usize] as f64;
            norms.insert(*idx, k1 * (1.0 - b + b * dl / avgdl));
        }
        let mut scores: FastMap<u32, f64> = FastMap::default();
        for term in q_terms.iter() {
            let term_idf = idf.get(term.as_str()).copied().unwrap_or(0.0);
            if term_idf == 0.0 {
                continue;
            }
            let id = match self.interner.get(term.as_str()) {
                Some(id) => id,
                None => continue,
            };
            {
                let posting = &self.postings[id as usize];
                for (idx, tf) in posting {
                    if !candidates.contains(idx) {
                        continue;
                    }
                    let tf = *tf as f64;
                    let norm = norms[idx];
                    let add = term_idf * (tf * (k1 + 1.0)) / (tf + norm);
                    *scores.entry(*idx).or_insert(0.0) += add;
                }
            }
        }
        let mut ranked: Vec<(u32, f64)> = Vec::with_capacity(candidates.len());
        for idx in candidates.iter() {
            let mut score = scores.get(idx).copied().unwrap_or(0.0);
            if !pair_bonus.is_empty() {
                score += self.cfg.phrase_bonus * pair_bonus.get(idx).copied().unwrap_or(0.0);
            }
            if score > 0.0 {
                ranked.push((*idx, score));
            }
        }
        if self.cfg.proximity_bonus > 0.0
            && q_distinct.len() >= self.cfg.proximity_min_terms
            && self.seqs_ok
        {
            let floor = if self.cfg.proximity_min_doc_tokens != 0 {
                self.cfg.proximity_min_doc_tokens
            } else {
                self.cfg.proximity_window * 3
            };
            let alpha = self.cfg.proximity_bonus;
            for item in ranked.iter_mut() {
                let idx = item.0 as usize;
                if idx < self.seqs.len() && self.lens[idx] as usize >= floor {
                    let prox =
                        window_proximity(&q_distinct, &self.seqs[idx], self.cfg.proximity_window);
                    item.1 *= 1.0 + alpha * prox;
                }
            }
        }
        // `(-score, insertion order)`: the doc position is the insertion order
        // for every corpus built by `index_tokens` / `add_document`.
        ranked.sort_by(|x, y| {
            y.1.partial_cmp(&x.1)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| x.0.cmp(&y.0))
        });
        ranked
            .into_iter()
            .take(top_k)
            .map(|(idx, score)| (self.ids[idx as usize].clone(), score))
            .collect()
    }
}

fn pair_key(a: u32, b: u32) -> u64 {
    ((a as u64) << 32) | b as u64
}

/// `Counter(seq).items()` order: first occurrence order with frequencies.
fn counts_of(seq: &[u32]) -> Vec<(u32, u32)> {
    let mut out: Vec<(u32, u32)> = Vec::new();
    let mut pos: FastMap<u32, usize> = FastMap::default();
    for id in seq {
        match pos.get(id) {
            Some(&p) => out[p].1 += 1,
            None => {
                pos.insert(*id, out.len());
                out.push((*id, 1));
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    fn blob(tokens: &[&str]) -> Vec<u8> {
        tokens.join("\n").into_bytes()
    }

    #[test]
    fn one_edit_shapes() {
        assert!(within_one_edit("typescript", "typescript"));
        assert!(within_one_edit("typescript", "typescnipt"));
        assert!(within_one_edit("typsecript", "typescript"));
        assert!(within_one_edit("typscript", "typescript"));
        assert!(within_one_edit("mongod", "mongodb"));
        assert!(within_one_edit("mongodb", "mongod"));
        assert!(!within_one_edit("typescript", "typscrpt"));
        assert!(!within_one_edit("abcdef", "abcfeg"));
        assert!(!within_one_edit("abcdef", "abcxyz"));
        assert!(within_one_edit("中文词", "中文词"));
        assert!(within_one_edit("中文词", "中文词汇"));
        assert!(within_one_edit("中文词", "中文字"));
        assert!(!within_one_edit("中文词汇", "中文字"));
    }

    #[test]
    fn stem_matches_reference_rules() {
        assert_eq!(stem_term("camped"), "camp");
        assert_eq!(stem_term("camping"), "camp");
        assert_eq!(stem_term("camps"), "camp");
        assert_eq!(stem_term("stories"), "story");
        assert_eq!(stem_term("classes"), "class");
        assert_eq!(stem_term("running"), "run");
        assert_eq!(stem_term("is"), "is");
        assert_eq!(stem_term("bus"), "bus");
        assert_eq!(stem_term("中文词"), "中文词");
        assert_eq!(stem_term("Ledger"), "Ledger");
    }

    #[test]
    fn phrasable_is_ascii_alpha_only() {
        assert!(phrasable("ab"));
        assert!(phrasable("gateway"));
        assert!(!phrasable("a"));
        assert!(!phrasable(""));
        assert!(!phrasable("中文"));
        assert!(!phrasable("a1"));
        assert!(!phrasable("a-b"));
    }

    #[test]
    fn window_proximity_counts_distinct_terms_in_one_window() {
        let q = vec![Some(1u32), Some(2), Some(3)];
        let tokens: Vec<u32> = vec![9, 1, 9, 2, 9, 9, 9, 3];
        assert!((window_proximity(&q, &tokens, 4) - 2.0 / 3.0).abs() < 1e-12);
        assert!((window_proximity(&q, &tokens, 8) - 1.0).abs() < 1e-12);
        assert_eq!(window_proximity(&q, &tokens, 0), 0.0);
        assert_eq!(window_proximity(&[], &tokens, 8), 0.0);
    }

    #[test]
    fn unknown_terms_never_enter_the_window() {
        let q = vec![Some(1u32), None];
        let tokens: Vec<u32> = vec![1, 1, 1];
        assert_eq!(window_proximity(&q, &tokens, 40), 1.0 / 2.0);
        let q2 = vec![Some(1u32)];
        assert_eq!(window_proximity(&q2, &tokens, 40), 1.0);
    }

    fn brute_best(terms: &[(String, u32)], probe: &str) -> Option<String> {
        let mut best: Option<String> = None;
        let mut best_df: i64 = -1;
        for (term, df) in terms {
            if term.len() < 5 || !term.is_ascii() || !is_ascii_alpha(term) {
                continue;
            }
            if term.len().abs_diff(probe.len()) > 1 {
                continue;
            }
            if within_one_edit(probe, term) && (*df as i64) > best_df {
                best = Some(term.clone());
                best_df = *df as i64;
            }
        }
        best
    }

    #[test]
    fn fuzzy_index_matches_brute_force_including_ties() {
        // `prefetching` and `prefetch` tie on df=3: the earlier `_df` entry
        // (prefetching, first seen) must win.
        let docs = vec![
            (
                "d0".to_string(),
                blob(&["prefetching", "prefetching", "prefetching", "timeout"]),
            ),
            ("d1".to_string(), blob(&["prefetching", "prefetch"])),
            ("d2".to_string(), blob(&["prefetch", "prefetch"])),
            ("d3".to_string(), blob(&["timeout", "timeout", "gateway"])),
            ("d4".to_string(), blob(&["gateways", "gateway"])),
            ("d5".to_string(), blob(&["ledgerx"])),
        ];
        let k = Kernel::from_docs(KernelConfig::default(), docs);
        let df_order: Vec<(String, u32)> = {
            let mut v: Vec<(u64, String, u32)> = k
                .terms
                .iter()
                .enumerate()
                .filter(|(_, t)| t.df > 0)
                .map(|(i, t)| (t.order_key, k.interner.str_of(i as u32).to_string(), t.df))
                .collect();
            v.sort_by_key(|x| x.0);
            v.into_iter().map(|(_, t, d)| (t, d)).collect()
        };
        for probe in [
            "prefetchin",
            "prefetcing",
            "prefetch",
            "timoutn",
            "timeouts",
            "gateway",
            "gateways",
            "ledger",
            "zzzzzz",
            "abcdefg",
        ] {
            let got = k.best_expansion(probe);
            assert_eq!(got, brute_best(&df_order, probe), "probe={probe}");
        }
    }

    #[test]
    fn expand_terms_canonical_order_and_guards() {
        let docs = vec![
            ("d0".to_string(), blob(&["timeout", "gateway", "ledger"])),
            ("d1".to_string(), blob(&["typescript", "prefetch"])),
        ];
        let k = Kernel::from_docs(KernelConfig::default(), docs);
        // six-letter minimum: `timout` (6) expands, `gatewy` (6) expands,
        // `ledgr` (5) does not.
        assert_eq!(
            k.expand_terms(&s(&["timout", "gatewy", "ledgr", "known"])),
            s(&["timout", "gatewy", "ledgr", "known", "timeout", "gateway"])
        );
        assert_eq!(k.expand_terms(&s(&["timeout"])), s(&["timeout"]));
    }

    #[test]
    fn search_orders_by_score_then_insertion() {
        let docs = vec![
            ("b".to_string(), blob(&["alpha", "beta"])),
            ("a".to_string(), blob(&["alpha", "beta"])),
            (
                "c".to_string(),
                blob(&["alpha", "gamma", "delta"]),
            ),
        ];
        let k = Kernel::from_docs(KernelConfig::default(), docs);
        let out = k.search(&s(&["alpha"]), 10);
        // `b` comes before `a` on the identical score: insertion order.
        assert_eq!(out[0].0, "b");
        assert_eq!(out[1].0, "a");
        assert_eq!(out[0].1, out[1].1);
        let one = k.search(&s(&["alpha"]), 1);
        assert_eq!(one.len(), 1);
        assert_eq!(one[0].0, "b");
    }

    #[test]
    fn parallel_build_matches_sequential_build() {
        // 300 docs crosses the parallel threshold (>= 256).
        let words: Vec<String> = (0..400)
            .map(|i| format!("w{:05}", i) )
            .chain(["timeout", "gateway", "prefetch", "ledger"].iter().map(|x| x.to_string()))
            .collect();
        let mut state: u64 = 0x9E3779B97F4A7C15;
        let mut docs: Vec<(String, Vec<u8>)> = Vec::new();
        for d in 0..300 {
            let mut toks: Vec<String> = Vec::new();
            for _ in 0..60 {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
                let pick = (state % words.len() as u64) as usize;
                toks.push(words[pick].clone());
                if state % 7 == 0 {
                    toks.push(format!("中文{}", pick % 50));
                }
            }
            docs.push((format!("doc{d}"), toks.join("\n").into_bytes()));
        }
        let seq = Kernel::from_docs_sequential(KernelConfig::default(), docs.clone());
        let par = Kernel::from_docs(KernelConfig::default(), docs);
        assert_eq!(seq.df_items(), par.df_items());
        assert_eq!(seq.doc_ids(), par.doc_ids());
        assert_eq!(seq.lens_list(), par.lens_list());
        assert_eq!(seq.total_len(), par.total_len());
        // Global term ids are allocated atomically in the parallel build (only
        // their relative `_df` order is defined, via `order_key`), so compare
        // every term's posting list through its text.
        assert_eq!(seq.postings.len(), par.postings.len());
        for (text, _df) in seq.df_items() {
            let sid = seq.interner.get(&text).expect("term in sequential build");
            let pid = par.interner.get(&text).expect("term in parallel build");
            assert_eq!(
                seq.postings[sid as usize], par.postings[pid as usize],
                "postings {text}"
            );
        }
        for q in [
            &["timeout", "gateway"][..],
            &["prefetch", "ledger", "timeout"][..],
            &["timeout", "timout"][..],
            &["中文3", "中文7"][..],
        ] {
            let qv = s(q);
            assert_eq!(
                seq.search(&qv, 50).iter().map(|x| (x.0.clone(), x.1.to_bits())).collect::<Vec<_>>(),
                par.search(&qv, 50).iter().map(|x| (x.0.clone(), x.1.to_bits())).collect::<Vec<_>>(),
                "query {q:?}"
            );
        }
        // mutation continues correctly on the parallel-built kernel
        let mut par2 = par;
        assert!(par2.add_document("newdoc", &blob(&["timeout", "brandnew"])));
        assert_eq!(par2.doc_len("newdoc"), Some(2));
        assert!(par2.set_document("newdoc", &blob(&["gateway"])));
        assert_eq!(par2.doc_len("newdoc"), Some(1));
        assert!(par2.doc_term_counts("newdoc").unwrap().iter().any(|(t, tf)| t == "gateway" && *tf == 1));
    }

    #[test]
    fn add_and_set_document_keep_tables_consistent() {
        let mut k = Kernel::from_docs(
            KernelConfig::default(),
            vec![("d0".to_string(), blob(&["alpha", "beta"]))],
        );
        assert!(!k.add_document("d0", &blob(&["x"])));
        assert!(k.add_document("d1", &blob(&["gamma", "beta"])));
        assert_eq!(k.len(), 2);
        assert!(k.set_document("d1", &blob(&["delta"])));
        assert!(!k.set_document("nope", &blob(&["delta"])));
        let out = k.search(&s(&["beta"]), 10);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].0, "d0");
        let out = k.search(&s(&["delta"]), 10);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].0, "d1");
        let out = k.search(&s(&["gamma"]), 10);
        assert!(out.is_empty());
    }

    #[test]
    fn snapshot_view_uses_overridden_stats() {
        // Layer with docs d0 (alpha beta), d1 (alpha); view statistics claim
        // n=10, df(alpha)=5, df(beta)=2, avgdl=4.0 — the scores must follow
        // the view statistics, not the layer's own.
        let ids = vec!["d0".to_string(), "d1".to_string()];
        let lens = vec![2u32, 1u32];
        let df_order = vec![
            ("alpha".to_string(), 5u32),
            ("beta".to_string(), 2u32),
            ("gamma".to_string(), 1u32),
        ];
        let mut postings: HashMap<String, Vec<(u32, u32)>> = HashMap::new();
        postings.insert("alpha".to_string(), vec![(0, 1), (1, 1)]);
        postings.insert("beta".to_string(), vec![(0, 1)]);
        let seqs = vec![
            vec!["alpha".to_string(), "beta".to_string()],
            vec!["alpha".to_string()],
        ];
        let k = Kernel::from_snapshot(
            KernelConfig::default(),
            ids,
            lens,
            df_order,
            postings,
            HashMap::new(),
            seqs,
            true,
            10,
            4.0,
        );
        assert_eq!(k.len(), 10);
        let out = k.search(&s(&["alpha"]), 10);
        assert_eq!(out.len(), 2);
        // shorter doc d1 wins under the view's avgdl=4.0
        assert_eq!(out[0].0, "d1");
        // expected score: idf * tf*(k1+1)/(tf+norm)
        let nf = 10.0f64;
        let dff = 5.0f64;
        let idf = (1.0 + (nf - dff + 0.5) / (dff + 0.5)).ln();
        let norm0 = 1.5 * (1.0 - 0.75 + 0.75 * 2.0 / 4.0);
        let norm1 = 1.5 * (1.0 - 0.75 + 0.75 * 1.0 / 4.0);
        assert_eq!(out[0].1, idf * (1.0 * 2.5) / (1.0 + norm1));
        assert_eq!(out[1].1, idf * (1.0 * 2.5) / (1.0 + norm0));
        // a term only in the union vocabulary expands and matches nothing here
        assert!(k.expand_terms(&s(&["gammas"])).contains(&"gamma".to_string()));
        // an immutable snapshot refuses mutations
        let mut k2 = k;
        assert!(!k2.add_document("dx", &blob(&["z"])));
        assert!(!k2.set_document("d0", &blob(&["z"])));
    }
}
