"""Frozen gate corpus for the issue #3 performance gate (batch7 contract §A7).

Deterministic, no randomness, no external files: every row is generated from
fixed constants.  Tokens are *bigram-branch* token lists (ASCII words + CJK
character bigrams), i.e. what ``core.retrieval.tokenizers("bigram")[0]`` would
produce, already split so the generator does not depend on the tokenizer.

Frozen bands (checked by ``check_frozen_bands()`` so corpus drift fails fast):

* ``build_corpus(5000)``: 5000 rows, bigram token total 1.9M +/- 2%
  (1_862_000 .. 1_938_000), distinct term count 110k +/- 10%
  (99_000 .. 121_000) -- mirrors the live read-only copy 5011 rows /
  1.923M tokens / ~112k distinct terms from issue #3.
* ``build_corpus(10000)`` = 2x corpus (2x rows and tokens).
* ``build_stress_corpus(5000)`` = the 165k-vocabulary stress corpus; reported
  as STRESS-INFO only, never used for the gate.
"""

from __future__ import annotations

SYLLABLES = [
    "ba", "be", "bi", "bo", "bu", "ca", "ce", "ci", "co", "cu",
    "da", "de", "di", "do", "du", "fa", "fe", "fi", "fo", "fu",
    "ga", "ge", "gi", "go", "gu", "ha", "he", "hi", "ho", "hu",
    "ja", "je", "ji", "jo", "ju", "ka", "ke", "ki", "ko", "ku",
    "la", "le", "li", "lo", "lu", "ma", "me", "mi", "mo", "mu",
    "na", "ne", "ni", "no", "nu", "pa", "pe", "pi", "po", "pu",
    "ra", "re", "ri", "ro", "ru", "sa", "se", "si", "so", "su",
    "ta", "te", "ti", "to", "tu", "va", "ve", "vi", "vo", "vu",
    "wa", "we", "wi", "wo", "wu", "xa", "xe", "xi", "xo", "xu",
    "ya", "ye", "yi", "yo", "yu", "za", "ze", "zi", "zo", "zu",
]

CN_CHARS = (
    "的一是在不了有和人这中大为上个国我以要他时来用们生到作地于出就分对成会可主发年动同工也能下过子说产种面而方后多定行学法所民得经十三之进着等部度家电力里如水化高自二理起小物现实加量都两体制机当使点从业本去把性好应开它合还因由其些然前外天政四日那社义事平形相全表间样与关各重新线内数正心反你明看原又么利比或但质气第向道命此变条只没结解问意建月公无系军很情者最立代想已通并提直题党程展五果料象员革位入常文总次品式活设及管特件长求老头基资边流路级少图山统接知较将组见计别她手角期根论运农指几九区强放决西被干做必战先回则任取据处队南给色光门即保治北造百规热领七海口东导器压志世金增争济阶油思术极交受联什认六共权收证改清己美再采转更单风切打白教速花带安场身车例真务具万每目至达走积示议声报斗完类八离华名确才科张信马节话米整空元况今集温传土许步群广石记需段研界拉林律叫且究观越织装影算低持音众书布复容儿须际商非验连断深难近矿千周委素技备半办青省列习响约支般史感劳便团往酸历市克何除消构府称太准精值号率族维划选标写存候毛亲快效斯院查江型眼王按格养易置派层片始却专状育厂京识适属圆包火住调满县局照参红细引听该铁价严龙飞"
)

DOCS_ASCII_TOKENS = 20
DOCS_CN_CHARS = 361  # -> 360 CJK character bigrams per doc
TOTAL_TOKENS_PER_DOC = DOCS_ASCII_TOKENS + DOCS_CN_CHARS - 1  # 380

# Frozen gate corpus constants (110k distinct terms: 80k CJK bigrams + 30k ASCII)
GATE_ASCII_VOCAB = 30000
GATE_CN_ALPHABET = 400

# Stress corpus constants (165.7k distinct terms; STRESS-INFO only)
STRESS_ASCII_VOCAB = 40000
STRESS_CN_ALPHABET = 500

Q_LONG_TERMS = 120
GATE_BANDS = {
    "rows": 5000,
    "tokens_min": 1_862_000,
    "tokens_max": 1_938_000,
    "distinct_min": 99_000,
    "distinct_max": 121_000,
}


def _ascii_vocab(n: int) -> list[str]:
    """``n`` distinct 6-letter ASCII words (3 two-letter syllables)."""
    if n > 100 * 100 * 100:
        raise ValueError("vocab too large")
    words: list[str] = []
    for idx in range(n):
        a = idx % 100
        b = (idx // 100) % 100
        c = (idx // 10000) % 100
        words.append(SYLLABLES[a] + SYLLABLES[b] + SYLLABLES[c])
    return words


def _build(n_docs: int, ascii_vocab: int, cn_alphabet: int):
    vocab = _ascii_vocab(ascii_vocab)
    chars = CN_CHARS[:cn_alphabet]
    items: list[tuple[str, list[str]]] = []
    for i in range(n_docs):
        ascii_toks = [vocab[(i * 37 + k * 409) % ascii_vocab] for k in range(DOCS_ASCII_TOKENS)]
        cn_text = "".join(
            chars[(i * 7 + k * 11 + k * k * 3 + (i // 997) * 137) % cn_alphabet]
            for k in range(DOCS_CN_CHARS)
        )
        cn_toks = [cn_text[j : j + 2] for j in range(len(cn_text) - 1)]
        items.append((f"d{i:05d}", ascii_toks + cn_toks))
    return items, vocab


def build_corpus(n_docs: int) -> list[tuple[str, list[str]]]:
    """Frozen gate corpus: 5000 rows -> 1.9M tokens, 110k distinct terms."""
    items, _vocab = _build(n_docs, GATE_ASCII_VOCAB, GATE_CN_ALPHABET)
    return items


def build_stress_corpus(n_docs: int) -> list[tuple[str, list[str]]]:
    """165k-vocabulary stress corpus (STRESS-INFO only, never gates)."""
    items, _vocab = _build(n_docs, STRESS_ASCII_VOCAB, STRESS_CN_ALPHABET)
    return items


def corpus_stats(items) -> dict[str, int]:
    tokens = 0
    distinct: set[str] = set()
    for _doc_id, toks in items:
        tokens += len(toks)
        distinct.update(toks)
    return {"rows": len(items), "tokens": tokens, "distinct": len(distinct)}


def long_query_text(n_terms: int = Q_LONG_TERMS) -> str:
    """>=120 distinct ASCII terms, all present in the frozen corpus."""
    return " ".join(_ascii_vocab(GATE_ASCII_VOCAB)[:n_terms])


def typo_query() -> tuple[str, str]:
    """(base_word, one_substitution_typo) for the _expand path."""
    base = _ascii_vocab(GATE_ASCII_VOCAB)[0]
    return base, base[:-1] + "q"


def check_frozen_bands() -> dict[str, int]:
    stats = corpus_stats(build_corpus(GATE_BANDS["rows"]))
    if stats["rows"] != GATE_BANDS["rows"]:
        raise AssertionError(f"frozen corpus rows {stats['rows']} != {GATE_BANDS['rows']}")
    if not (GATE_BANDS["tokens_min"] <= stats["tokens"] <= GATE_BANDS["tokens_max"]):
        raise AssertionError(
            f"frozen corpus tokens {stats['tokens']} outside "
            f"[{GATE_BANDS['tokens_min']}, {GATE_BANDS['tokens_max']}]"
        )
    if not (GATE_BANDS["distinct_min"] <= stats["distinct"] <= GATE_BANDS["distinct_max"]):
        raise AssertionError(
            f"frozen corpus distinct {stats['distinct']} outside "
            f"[{GATE_BANDS['distinct_min']}, {GATE_BANDS['distinct_max']}]"
        )
    return stats


if __name__ == "__main__":
    import json

    print(json.dumps(
        {
            "frozen_5000": check_frozen_bands(),
            "frozen_10000": corpus_stats(build_corpus(10000)),
            "stress_5000": corpus_stats(build_stress_corpus(5000)),
            "long_query_terms": len(long_query_text().split()),
            "typo": typo_query(),
        },
        ensure_ascii=False,
    ))
