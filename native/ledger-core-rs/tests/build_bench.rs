//! Local build-cost benchmark (ignored by default): synthetic 5000-row corpus
//! shaped like the live ledger (mostly 2-char CJK bigrams, ~10% ASCII words).
use ledger_core_rs::kernel::{Kernel, KernelConfig};
use std::time::Instant;

fn make_docs(n_docs: usize, per_doc: usize) -> Vec<(String, Vec<u8>)> {
    // 20k distinct CJK bigrams + 4k ASCII-ish words, zipf-ish by index.
    let mut vocab: Vec<String> = Vec::new();
    for i in 0..20000u32 {
        let a = char::from_u32(0x4E00 + (i / 200)).unwrap();
        let b = char::from_u32(0x4E00 + (i % 200)).unwrap();
        vocab.push(format!("{a}{b}"));
    }
    for i in 0..4000u32 {
        vocab.push(format!("word{i}"));
    }
    let mut docs = Vec::with_capacity(n_docs);
    let mut state: u64 = 88172645463325252;
    let mut next = move || {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        state
    };
    for d in 0..n_docs {
        let mut toks: Vec<&str> = Vec::with_capacity(per_doc);
        for _ in 0..per_doc {
            let r = next() % 100_000;
            let idx = ((r as f64 * r as f64) / 1e10) as usize % vocab.len();
            toks.push(&vocab[idx]);
        }
        docs.push((format!("d{d}"), toks.join("\n").into_bytes()));
    }
    docs
}

#[test]
#[ignore]
fn build_cost() {
    for (n_docs, per_doc) in [(5003usize, 388usize)] {
        let docs = make_docs(n_docs, per_doc);
        let tokens: usize = docs.iter().map(|(_, b)| b.iter().filter(|x| **x == b'\n').count() + 1).sum();
        let t0 = Instant::now();
        let k = Kernel::from_docs(KernelConfig::default(), docs);
        let dt = t0.elapsed().as_secs_f64() * 1000.0;
        println!("docs={n_docs} tokens={tokens} build={dt:.1}ms len={}", k.len());
    }
}
