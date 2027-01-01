# TaggedAgentLedger

**Local long-term memory for AI agents: tag-gated, four-tier recall, and every recall on the record.**

![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003b57)
![Hermes Agent](https://img.shields.io/badge/Hermes%20Agent-memory%20provider-6b4fbb)

English | [简体中文](./README.zh-CN.md)

TaggedAgentLedger is a [Hermes Agent](https://github.com/NousResearch/hermes-agent) memory provider plugin. Every memory is a text row with a **kind** and **tags**, stored in local SQLite. Recall runs BM25 over four scopes — **session → project → profile → global** — and injects at most 10 memories per turn. The first three tiers are strictly tag-gated; the fourth, `global`, is the only cross-project channel (at most 3 rows by default). Each recall also writes one structured row to a sidecar database (`ledger_obs.db`): which tiers fired, what was dropped and why, how long it took — enough to answer “why was this memory not recalled”, “which queries keep coming back empty” and “which knob do I turn”. Everything is local: no network, no embeddings, no LLM calls.

On a ~5k-row library on one machine (bigram tokenizer branch), warm recall of an 8,000-character input is **p95 1,620 ms** (gate 3,000 ms), and 4 provider instances cold-starting on the same 6,976-row library came back with evidence **12/12** times. Gates, measured numbers and what they do not prove are in [Benchmarks](#benchmarks).

## See it in action

Real output from a clean temporary database (`tests/acceptance/readme_demo/readme_demo2.py`; ids shortened, nothing from a live library):

```text
$ python3 tests/acceptance/readme_demo/readme_demo2.py

== prefetch('我平时怎么跑训练的') ==
## ledger recall (session=demo-sess, count=3, ref=f27a02e7)
Recalled memory — use only if relevant to the current turn.
- [project] (preference) [作者:dev] 训练偏好：用 WSL 跑训练，日志放 ~/train/logs
- [project] (fact) 训练脚本入口：python train.py --config configs/tiny.yaml
- [project] (procedure) [作者:dev] 起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0
corpus missing terms: 我, 平时

== memory_stats (excerpt) ==
{"by_kind": {"fact": 1, "preference": 1, "procedure": 1}, "graveyard": 0, "last_recall": {"session_id": "demo-sess",
 "query": "我平时怎么跑训练的", "count": 3, "deadline_hit": false, "warm_ready": true, "injected_ids": [...]}}

== obs cli health (clean demo db, 1 event) ==
== Q1 HEALTH window=24h (2026-12-27 → 2026-12-28, raw_days=1, rolled_days=0, origins=live) ==
events          : 1  (ok=1 empty=0 error=0)
hit_rate        : 1.00   zero_hit=0.00   dedup_empty=0.00 (0)   error_rate=0.00
injected        : 3 rows / 1 events (avg 3.0)
drop_reason     : duplicate=6 low_coverage=0 budget=0 already_injected=0
tier_funnel     : session s/c/k 0/0/0 cut=0 | project s/c/k 3/3/3 cut=0 | profile s/c/k 3/3/0 cut=0 | global s/c/k 3/3/0 cut=0
top_missing     : 平时×3 我×3 跑×2 (n_terms=8, 模板疑似占比=0.0)
corpus_missing  : 平时×1 我×1 (n_terms=2)
long_query_low_cov: 0 / 0 (0.00)  cleaned=0 legacy=0  basis=raw_detail
dead_memories   : non_raw_live=3 eligible=0 dead=0 ratio=0.00 (grace=3d, no flag (denominator < min))  raw_turn live=0 (not counted as dead; retention window)
repeat_query    : 0 / 1 (0.00)  top: c81efc2e984ddf94×1
verdict         : insufficient_window (events=1 < 30)
```

Fields that are less obvious than they look:

- `count=3`, all from the `project` tier; `[author]` and `kind` are what the tag gate matched on.
- `corpus missing terms`: query terms that never occur in the whole corpus (bigram branch splits Chinese into character pairs; with `jieba` installed it is word-level and reports `我, 平时`).
- `duplicate=6`: the same three rows found again by the `profile` and `global` tiers were dropped by dedupe instead of spending budget.
- `long_query_low_cov` and `dead_memories` are the two observation rules added in rules v2.3: the low-coverage rate of long/multi-line queries counted on **raw detail** (`basis=raw_detail`; semantically cleaned and legacy events are split out), and stale non-`raw_turn` memories past a 3-day grace window (`raw_turn` is reported, never counted as dead).
- `verdict: insufficient_window (events=1 < 30)`: verdict rules need 30 events in the window; with one event the report says so instead of guessing.

<details>
<summary>Reproduce</summary>

```bash
git clone git@github.com:zyplanet/TaggedAgentLedger.git && cd TaggedAgentLedger
python3 tests/acceptance/readme_demo/readme_demo.py    # store level: 3× add + tiered_search
python3 tests/acceptance/readme_demo/readme_demo2.py   # provider level: prefetch + memory_stats + obs health
```

Both scripts create and wipe a scratch directory of their own (`DEMO_DIR` moves it); `readme_demo2.py` also needs a
local `hermes-agent` source tree (`HERMES_AGENT_ROOT`, default `%LOCALAPPDATA%\hermes\hermes-agent`), and a checkout
of this repository (`B3_ROOT`).

</details>

## Features

- **Four-tier recall**: `session → project → profile → global`, each with its own BM25 index and its own budget (default `2,3,2,3`); unused budget rolls over to the next tier. `jieba` is used when installed, bigram otherwise — both branches are tested.
- **Tag gating is mandatory**: a memory cannot be written without tags; the first three tiers only look inside their own scope, and cross-project memories only ever come from `global` (default cap 3).
- **Lifecycle**: `supersede` (version bump, old id redirects to the new one) / `delete` (into the graveyard, with a tombstone) / `restore` / `decay` / `prune` / `duplicates` (simhash + content-hash candidate groups).
- **Injection ledger**: remembers which version of which memory a session already received, so it is not delivered twice; carrier lines are reconciled after history compaction.
- **Incremental index with layers**: a write appends an immutable overlay *layer* and publishes a new snapshot; queries never hold a lock. Background maintenance merges comparable layers (binary-counter style) and rebuilds a layer only when its superseded copies outnumber the live documents elsewhere. Layer-chain scoring equals a single rebuilt overlay bit-for-bit.
- **Bounded warm-up**: the first query waits at most 7 s (`LEDGER_WARM_WAIT_MS`, capped by the 7 s entry budget); the global index is installed first, scope indexes are best-effort inside the same budget (after the global index is ready the extra wait for scope indexes is capped at 2.5 s, `SCOPE_WAIT_CAP_MS`; a requested scope with zero rows is ready immediately and builds no empty index). Warm-up cost is priced in tokens **per backend** (`est_build_ms = ceil(tokens/1000) × 1.2 ms` on the Python backend, `× 0.25 ms` when the Rust kernel probes OK; `stats()["warm_cost_backend"]`); a corpus beyond the budget is flagged (`warm_over_budget`) and degrades within budget instead of hanging. `jieba` on the Python backend is over budget on a 5.6 M-token library: it logs a WARNING and **keeps running the requested branch — there is no automatic rollback**; the operator fixes the Rust artifact or switches `LEDGER_TOKENIZER_BRANCH=bigram` by hand.
- **Observability sidecar + CLI**: `recall_event` kept 14 days, daily rollups 180 days, 20 MB cap; `health / advice / bad-queries / why-memory / why-query / trace` answer questions directly.
- **Archiver**: deterministically imports history from Hermes `state.db` (rolling 72 h window or a fixed day), idempotent watermark, per-session reconciliation; oversized messages are head-truncated with a marker.
- **`raw_turn` retention**: per-turn write capped at 8,000 chars; archived then trimmed by 7 days / 200 per session / 2 MB per session / 5,000 global, with tombstones so the next archive run does not re-insert trimmed rows.
- **Optional service transport**: `LEDGER_TRANSPORT=service` moves the ledger into a loopback HTTP service process (`python -m service run`); default is `inproc`.

## Architecture

```mermaid
flowchart LR
  subgraph host["Hermes Agent host process"]
    T["conversation turn"] --> P["LedgerProvider<br/>prefetch · sync_turn · 8 memory tools"]
  end

  subgraph plugin["plugins/ledger"]
    P --> S["LedgerStore<br/>four-tier BM25 · injection ledger · lifecycle"]
    P --> O["ObsStore<br/>recall_event · daily rollups"]
  end

  S --> DB[("ledger.db<br/>memories · graveyard · tombstone<br/>injection_ledger · archive_watermark")]
  O --> OBS[("ledger_obs.db<br/>recall_event · obs_daily")]

  SRC[("Hermes state.db")] -->|cron every 3 h| AR["Archiver<br/>window · idempotent · reconcile"] --> S
  OBS --> CLI["python -m core.obs.cli<br/>health · advice · why-memory"]
  P -.->|LEDGER_TRANSPORT=service| SVC["service · loopback HTTP<br/>single writer when on"]
```

- `core/` is a plain library: it imports no Hermes code, opens no network, calls no model, and is testable on its own.
- `adapter/` is host glue: `provider.py` implements Hermes' `MemoryProvider`, `archiver.py` imports history, `service_provider.py` is the service-mode client.
- `plugin/` holds the install entry and the cron task body; `vendor/brain4agent/` is a byte-identical third-party copy (tokenizer / simhash). The scoring kernel also ships as a prebuilt abi3 extension in `vendor/ledger_core_rs/` (source in `native/ledger-core-rs/`, built by `tools/build_rust.py`); without it the vendored Python BM25 scores and every recall event records `impl='python'`/`fallback-*` instead of `'rust'`.
- `core/index_registry.py` keeps one immutable `IndexState` per `(db path, tokenizer branch)` in the process, with single-flight warm-up; readers never take a lock.

## Quickstart

**Requirements**

- Python **3.11+** (uses `datetime.UTC` and `dataclass(slots=True)`)
- Optional `jieba`: word-level Chinese tokenization when installed, bigram fallback otherwise; both branches are tested

**1. Install as a Hermes Agent plugin**

```bash
python plugin/install.py <HERMES_HOME> --allow-real
# copies the plugin entry, core/, adapter/, vendor/, service/, README/NOTES into <HERMES_HOME>/plugins/ledger/
```

**2. Enable and restart Hermes**

In `<HERMES_HOME>/config.yaml`:

```yaml
memory:
  provider: ledger
  memory_enabled: true
```

> `install.py` only copies files and never edits config. Restart the host process afterwards; a running process does not hot-reload plugins.

> **Live additions survive a reinstall (issue #7).** `install.py` records the exact files it shipped in `<plugins/ledger>/.tal-install-manifest.json`. On the next install, any file or empty directory in the target that is **not** in that manifest is a repo-external addition (your own helper script, notes, an extra directory): it is staged next to the target, restored after the rebuild, verified byte-for-byte, and printed (`preserve: <path>` plus `preserved N repo-external path(s) not shipped by this install`). Files the previous manifest shipped but the current repo no longer ships are **not** additions — they are removed by the rebuild. `__pycache__`/`*.pyc`/`*.pyo` are never treated as additions (and are cleaned). A first install with no previous manifest compares against the current repo deploy list instead and prints `note: no previous install manifest; comparing against this repo deploy list`; the preserved list is printed so you can delete what you do not want, and the note is gone on the next install once a manifest exists.

**3. Check it works**

Tell the agent “记一下：我在用 WSL 跑训练”, then ask “我平时怎么跑训练的”, or have it call `memory_stats`.

**Where the data lives**: by default `%LOCALAPPDATA%\hermes-memory\ledger.db` (`~/.local/share/hermes-memory/` on POSIX). Precedence: explicit argument > `HERMES_MEMORY_DB` (full file path) > `HERMES_MEMORY_HOME` (directory) > default.

## Benchmarks

**Question**: on a few-thousand-row library in one process, how fast and how stable is recall — and does a concurrent cold start still come back empty?

Environment: Windows 11, one machine, gateway venv Python (no `jieba`, bigram branch), measured 2026-12-28 on the
frozen tree. `tools/release_gate.py` copies the live library and builds its own datasets: **1×** ≈ 5.0k rows,
**2×** = the same rows duplicated (≈ 10.1k rows).

**A. Hard gates, 1× library** — every row fails the run if exceeded (`tools/release_gate.py`)

| Metric | Gate | Measured |
|---|---|---|
| Warm-up (prewarm 1×: global + 3 scopes) | must complete | **1,884 ms** |
| Warm 8k-char input, `tiered_search` p95 (7 runs, p50 1,545 ms) | ≤ 3,000 ms | **1,620 ms** |
| Concurrent write max (20 adds under an 8k search; median 73.8, p95 216.3 ms) | ≤ 500 ms | **266 ms** |
| Event-loop heartbeat max gap | ≤ 1,000 ms | **93 ms** |
| Search lock wait p95 (max 89.5 ms) | ≤ 150 ms (target ≤ 50) | **26.7 ms** |
| 22 adversarial inputs (empty, 800-char boundary, 131k chars, code fences, NULs, 16k unbroken CJK, …) | all cleaned, no deadline hit | **22 / 22** |

Same run, informational — write-publish cost after 100 warm 8k `raw_turn` writes: **p50 17.0 ms, p95 142.3 ms** per
add (tokenize + insert + publish). Before the layer chain, every publish rebuilt the whole overlay: 32 / 64 / 128 /
200 short documents cost 2.4 / 6.1 / 18.5 / 31.9 ms, 512 / 1,000 cost 217 / 800 ms, and long `raw_turn` documents
(~6.8k tokens each) cost ≈ 1.1 ms × overlay size (300 documents → 335 ms). The two rows measure different things
(an overlay rebuild vs an end-to-end add) — compare shapes, not decimals.

**B. 2× library (≈ 10.1k rows): a capacity rule, not a bigger timeout**

Warm-up is priced in tokens (`est_build_ms = ceil(tokens/1000) × 1.2 ms`) against
`budget = min(warm_wait, entry − reserve) = 6,600 ms`:

| Item | Value | Meaning |
|---|---|---|
| `warm_tokens_global` (2×) | ≈ 3.86 M tokens | input to the cost model |
| `est_global_ms` | 4,636 ms | predicted global build |
| `t_global` (measured) | **4,748 ms** | ≤ 6,600 ms → `PASS prewarm_2x_global_within_est` |
| `t_all` (global + 3 scopes) | 7,571 ms | scopes are best-effort, never promised |
| `warm_over_budget` | false | flagged (WARNING + stats) when `est_global_ms > budget` |
| Warm 8k `tiered_search` p95 (2×) | 3,035 ms | **TARGET-OPEN** (goal < 1,500 ms) |
| Single vendor `index.search` call (2×) | 1,764 ms | **TARGET-OPEN** — pure-Python scoring is the floor |

**C. Same database, four provider instances cold-starting at once** (6,976-row frozen copy)

| Version | Empty recalls | Max wait | Note |
|---|---|---|---|
| before the shared registry (batch2 `1587f4c`) | 16 / 20 | 8,476 ms | each instance built its own index |
| shared index, budget clamped (batch2d `071083f`) | 7 / 8 | 6,618 ms | four cold builds still serialised under the GIL |
| batch3d `073d3cf` | **0 / 12** | 5,361 ms | one index per database; `warm_ready=1, deadline_hit=0, count=10`, `build_count=1` |

Source: `tests/acceptance/b3_index_registry/g1_cold4.py` ×3 rounds. The frozen clock also shows the degrade path:
holding the build lock in the clean state gives `lock_wait_ms = 0` with full evidence; holding it in the stale state
gives `lock_wait_ms ≈ 607 ms` with `deadline_hit=1, warm_ready=0` (evidence from the old snapshot, without new rows).

**D. Service transport** (`tools/release_gate.py --transport service`, INFO item, fresh 1× copy)

| Item | Value |
|---|---|
| IPC round-trip `tools.list` (10 calls) | p50 **0.39 ms**, p95 **1.13 ms** |
| First prefetch on a fresh service process (8k input) | 2,414 ms — prepare 1,890 ms + tiers 389 ms, returns **9 memories** |
| Warm repeated prefetch RPC (same query, same session) | **137–160 ms** per call, `deadline_hit=false`; tiers ≈ 130 ms, the rest is IPC |
| `count` on those repeats | 0 — the injection ledger refuses to deliver the same rows twice in one session |
| `tokenizer_branch` (`GET /v1/health`) | `bigram` (same as the gateway venv) |

**What this says, and what it does not**

- Hard gates (3,000 / 500 / 1,000 / 150 ms) are **regression gates inside `release_gate.py`**, not public SLOs. The 7 s entry budget, 4 s inner deadline and 7 s warm wait are **degradation budgets** — a different set of numbers; do not mix them.
- `concurrent write max` is dominated by GIL contention with the concurrent 8k search, not by the write path: with no search running the same adds take 4–5 ms. It measured 248–392 ms across runs — quote a run, not a constant.
- **TARGET-OPEN** rows (2× warm p95, the single vendor call) are known open targets recorded on every run; the gate does not fail on them. Closing them takes faster scoring (Rust/C), not a longer timeout.
- **2× warm-up does not always fit a 7 s budget.** Here (3.86 M tokens) the global phase fits (4,748 ms ≤ 6,600 ms) and only the best-effort scopes overrun. A doubled 6,976-row snapshot is 5.98 M tokens → `est_global ≈ 7.2 s > 6.6 s`: it would set `warm_over_budget`, degrade the first query inside the budget, and finish warming in the background. Raising the timeout only moves the timeout into the host's 8 s join.
- Table C is measured at `073d3cf`; later batches kept the shared-registry path and were gated on table A, but G1 itself was not re-measured afterwards.
- One machine, one ~5k–7k row library, bigram branch. Re-measure on your machine and library before quoting.

## Reproducing

```bash
python3 tools/release_gate.py                                    # tables A/B + the informational rows; own datasets (embeds b7_golden_gate.py --skip-probes as a hard gate)
python3 tools/b7_golden_gate.py                                  # BEFORE A RELEASE: full bit-exact golden gate incl. performance probes
python3 tools/release_gate.py --transport service --json g.json  # adds table D (spawns a local service)
python3 tests/acceptance/readme_demo/readme_demo2.py             # the clean-db demo above
python3 -m pytest tests -q                                       # full test suite
```

The 8k input is a fixed string in `tools/release_gate.py` (a 122-character Chinese paragraph repeated and cut to
8,000 chars) so numbers stay comparable:

```python
BASE = (
    "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警，"
    "需要你帮忙看一下是不是因为连接池参数的问题。另外顺便确认一下上次说的缓存预热策略，"
    "如果每次请求都要重新建立连接，延迟肯定下不来，麻烦给一个明确的排查顺序和验证方法。"
)
Q8K = (BASE * 100)[:8000]
assert hashlib.sha256(Q8K.encode()).hexdigest() == (
    "71cc84c8b980596c1aa4d77f3dc88adf6cdde601dc42b77392e1cb212623b10c"
)
```

Table C needs the 6,976-row frozen copy (`B3_SOURCE_DB`, default `_references/asof-6976-ledger.db`, not shipped): it
was taken with the SQLite backup API before `raw_turn` trimming; verify with `select count(*) from memories` = 6976.
Scripts write work databases to the system temp directory and do not dirty the checkout.

## Agent tools (8)

| Tool | Purpose |
|---|---|
| `memory_search` | Active search: `query` (over 2,000 chars head+tail truncated), optional `tags` / `kind` / `tiers=true` (all four tiers); default 2 s soft deadline, returns partial results on timeout |
| `memory_add` | Write one memory: `kind` + at least one `tag` + `text` (≤ 100k chars, error above) |
| `memory_supersede` | Replace with a new version; the old id redirects to the new one |
| `memory_delete` | Move to the graveyard (tombstone; the next archive run will not re-insert it) |
| `memory_restore` | Restore a row from the graveyard by id |
| `memory_duplicates` | Duplicate-candidate groups (≤ 200 groups; reports `count/returned/truncated`) |
| `memory_decay` | Optional weight decay and pruning (with guard thresholds) |
| `memory_stats` | Library overview, `last_recall`, 24 h observation summary, carrier reconciliation counts |

## Observability and tuning

Each `prefetch` writes one `recall_event` row into `ledger_obs.db`: the cleaned query actually searched, the
four-tier funnel, injected items, missing terms and corpus-missing terms, `deadline_hit` / `warm_ready` / `build_ms`
/ `phase_json`, and more. Delivery is kept in three states over `delivered_at` / `injected` (`undelivered` /
`injected_missing` / `recorded`; a NULL detail count is never read as 0), `health` reports `p50_exact` / `p95_exact`
with the linear `k=q*(n-1)` formula only when the window has no rolled day (excludes cold starts and template
short-circuits; histogram fields stay `_est` bucket estimates), and `join-claims` matches each event's expected injected ids against the claim ledger on `delivered_at`
(±120 s) by default. The whole observation path is fail-open: failures only bump `suppressed_writes` and never
touch recall.

```bash
# run from <HERMES_HOME>/plugins/ledger or the repository root
python -m core.obs.cli health             # last 24 h overall health (--window 7d|30d)
python -m core.obs.cli advice             # what to tune next: measured value, knob, evidence, re-check command
python -m core.obs.cli bad-queries        # which queries do worst (length / multi-line / repeats / tier)
python -m core.obs.cli why-memory <id>    # why this memory was or wasn't recalled (8-step funnel)
python -m core.obs.cli why-query --query "..."   # why a query came back empty
python -m core.obs.cli trace --memory-id <id>    # full trail of one memory
python -m core.obs.cli maintenance        # run rollup + retention/capacity cleanup once
```

Common switches: `--json` (same shape as text), `--include-origin replay,fixture` (live only by default),
`--obs-db`, `--main-db`, `--now <ISO>` (frozen clock for replay), `--session <sid>`. Exit codes: 0 ok, 1 error or
old schema, 2 no observation data. Events are kept 14 days, daily rollups 180 days, file cap 20 MB (the oldest whole
day is dropped first; today is never dropped).

`advice` maps symptoms to knobs with 9 rules (R1–R9): budget truncation, coverage/stopwords, long-query cleaning,
repeat queries, cross-tier duplicates, injection position and text length, latency regression, dead-memory
candidates, low-reference memories. Thresholds live in `core/obs/model.py`; exact rules and v2.3 changes (R3 buckets,
R8 grace window) are in [NOTES.md](./NOTES.md).

## Configuration (common environment variables)

Four time budgets each govern a different segment; the tightest one wins: **2 s soft tool deadline** (`memory_search`)
/ **7 s entry wall clock** (includes warm-up wait, degrades on timeout) / **4 s inner `tiered_search` deadline** /
**warm wait ≤ 7 s, capped by the remaining entry budget**.

| Variable | Default | Effect |
|---|---|---|
| `LEDGER_TIER_BUDGETS` | `2,3,2,3` | per-tier budget (session, project, profile, global) |
| `LEDGER_FINAL_LIMIT` | `10` | max injected rows per recall |
| `LEDGER_PER_TIER_LIMIT` | `8` | per-tier candidate cap |
| `LEDGER_MIN_COVERAGE` | `0` (off) | per-tier coverage admission threshold (0–1) |
| `LEDGER_SEARCH_DEADLINE_MS` | `4000` | inner `tiered_search` deadline (ms, `0` disables) |
| `LEDGER_WARM_WAIT_MS` | `7000` | budget for waiting on background warm-up (ms) |
| `LEDGER_ENTRY_BUDGET_MS` | `7000` | entry wall-clock backstop (ms, clamped to 500–30000) |
| `LEDGER_MEMORY_SEARCH_DEADLINE_MS` | `2000` | `memory_search` tool soft deadline (ms) |
| `LEDGER_EN_STOPWORDS` | `1` | English query function-word filtering |
| `LEDGER_ZH_STOPWORDS` | `1` | Chinese closed-class function-word filtering (query side only; invalid value falls back and records `config_warning`) |
| `LEDGER_TOKENIZER_BRANCH` | `bigram` | tokenizer branch: `bigram` (default) or `jieba` (vendored 0.42.1, explicit opt-in; never auto-selected even when the interpreter can import jieba). Invalid value or an unimportable jieba falls back to `bigram` and records `config_warning`. Switching branches re-tokenises every row in an abortable background job (`retokenize_branch` / `stats()["retokenize"]`) |
| `LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES` | empty | extra byte-exact head prefixes that short-circuit prefetch (separator `;` or newline, 4–64 chars, max 16; five built-in families already active — `[discussion:`, `[internal notification`, `[important: background process `, `[async delegation batch complete`, `@url:`; invalid entries are skipped and recorded in `config_warning`) |
| `HERMES_MEMORY_OBS` | `1` | observation master switch (`0` = no sidecar, no config reading) |
| `HERMES_MEMORY_OBS_DB` | `ledger_obs.db` beside the main db | sidecar path |
| `HERMES_MEMORY_OBS_CAP_BYTES` | `20MB` | sidecar hard size cap |
| `LEDGER_TRANSPORT` | `inproc` | `service` = loopback HTTP service |
| `LEDGER_TOKENIZER_BRANCH` | `bigram` | tokenizer branch for indexing and queries: `bigram` (default) or `jieba` (vendored 0.42.1, explicit opt-in — never auto-selected from what the interpreter can import); reported as `tokenizer_branch` by health/stats; invalid value or unimportable jieba falls back to `bigram` with `config_warning` |
| `LEDGER_ARCHIVE_*` | — | archive parameters (`ROOT`/`LOOKBACK_HOURS`/`DATE`/`REPORT_DIR`/`DRY_RUN`/`PROFILES`) |

Invalid values always fall back to the default and record the reason in `memory_stats.config_warning`; nothing takes
effect silently.

### Service mode (`LEDGER_TRANSPORT=service`)

The service process (`python -m service run --port 0 --state-dir <dir>`; writes `service.json` with port and token)
owns the library and the index. The gateway talks to it over loopback HTTP with a bearer token and a 7.6 s client
timeout (above the service's nominal 7.4 s entry ceiling, below the host's 8 s join); a prefetch passes its remaining
wall clock as `budget_ms`, and the service caps its entry budget to `min(7000, budget_ms − 200)` (floored at 1 ms,
never 0). Index state never leaves the service process, and the service process is the **single writer** of the
database. Service-side limits: request body ≤ 4 MB, `prefetch.query` ≤ 200,000 chars, `tool.call.args` ≤ 1 MB,
16 in-flight requests (`503 overloaded`, `service.stop` and health exempt), 32 instances (least-recently-used evicted).
In `service` mode the plugin entry loads only the thin loopback client inside its own package namespace: it adds nothing
to `sys.path` and claims no top-level `core`/`adapter`/`service` name, so a default-home copy and a `profiles/<name>`
copy can both be imported and registered in the same multiplexed gateway process (each profile keeps its own memory
provider). The client syncs the per-request timeout onto the reused keep-alive socket, so a short first request (e.g.
`initialize` at 3.0 s) no longer caps later `prefetch` calls (7.6 s budget).

#### Running the service at startup and keeping it alive

Service mode only helps if the service is actually up. Two things have to hold at once: after a reboot, or after
someone kills the process, the service comes back on its own — and when you stop it on purpose with
`python -m service stop`, it stays stopped. `tools/service_task.py` is a portable reference that gets both on Windows
using the Task Scheduler (stdlib only, no home-grown daemon); Linux and macOS use the native units at the end of this
section.

```powershell
# Replace the PATH\TO values with your own, then paste.

# install at user logon (default: no admin rights needed)
python tools\service_task.py install --plugin-root PATH\TO\plugin-root --state-dir PATH\TO\state-dir --port 18765 --python PATH\TO\python.exe --tokenizer-branch jieba --hermes-agent-root PATH\TO\hermes-agent

python tools\service_task.py status --json     # task mode, service.json meta (never the token), /v1/health, log tail
python tools\service_task.py uninstall         # remove the task

# run from the plugin root so that `python -m service` resolves
python -m service stop --state-dir PATH\TO\state-dir      # clean stop (rc=0): the supervisor exits and does not restart
python -m service restart --state-dir PATH\TO\state-dir   # stop then start a fresh process (still supervised)
```

`status` prints a short summary (and `--json` returns the same fields plus `supervisor_log_tail`; the bearer token
never appears):

```
task 'TAL_Ledger_Service': installed (mode=boot)
service: pid 24020 alive=True port 18765 started_at 2027-01-01T13:34:06+00:00
health : ok=True pid=24020 tokenizer_branch=jieba
```

- `--plugin-root` is the directory that contains `service/`, `core/` and `vendor/` (the repository root, or a deployed
  `plugins/ledger` directory). It is put on `PYTHONPATH` with `vendor` first so `import jieba` resolves to the vendored
  copy; add `--hermes-agent-root` when the service imports `agent.*`. `install --dry-run` prints the XML it would
  register and touches nothing.
- Supervision has two layers. The supervisor loop restarts the service after a non-zero exit (killed or crashed) after
  `--restart-delay` seconds (default 3); a clean exit (`rc=0`, which is what `python -m service stop` produces) stops the
  supervisor too. The task itself is kept alive and across reboots by `RestartOnFailure` (999 attempts, 1 minute) plus
  the trigger, with `ExecutionTimeLimit=PT0S`, `MultipleInstancesPolicy=IgnoreNew` and battery limits disabled. The
  supervisor log (`<state-dir>/service-supervisor.log`) is appended to and never rotated — delete or trim it if it
  grows. A service that keeps crashing is restarted indefinitely by default (every `--restart-delay` s); pass
  `--max-restarts N` to bound it, and look at the `status` log tail if the PID keeps changing. The bearer token in
  `service.json` is never printed or logged.
- **Choose a mode for what "startup" means.** `--mode logon` (default) registers `LogonTrigger` (15 s delay) +
  `InteractiveToken` + `LeastPrivilege`, so an ordinary user can install it; it runs when that user signs in to a
  desktop session. `--mode boot` registers `BootTrigger` (10 s delay) + `LogonTrigger` (15 s) with `LogonType=S4U` +
  `RunLevel=LeastPrivilege`, so the service starts without an interactive sign-in; registering it needs an elevated
  (Administrator) shell, and a non-elevated attempt exits with code 5 plus guidance instead of leaving a broken task.
  Replacing an existing task of the same name requires `--backup-dir <dir>`: the old XML is exported first and an
  existing backup file is never overwritten; without the flag install refuses (exit 2) without changing anything.
- **Tokenizer branch and first start.** Pass `--tokenizer-branch jieba` (or set `LEDGER_TOKENIZER_BRANCH` when
  installing) to store it in the service environment. Switching an existing library from `bigram` to `jieba`
  re-tokenises every row in an abortable background job — roughly 40–60 s for ~5k rows; recalls during that window fail
  open with empty results instead of hanging, and steady state resumes when it finishes.
- **Upgrades and reinstall.** Stop the service cleanly first: a running service (and a gateway in `inproc` mode) maps
  native extensions such as `vendor/ledger_core_rs/*.pyd`, and Windows cannot delete a mapped file. Run
  `python -m service stop --state-dir <state-dir>`, replace the files, then restart through the task
  (`schtasks /Run /TN <task-name>`) or `python -m service restart`.
- **What this does not cover.** It supervises the service only, not the gateway or Hermes itself; the tool is a Windows
  Task Scheduler wrapper (the systemd/launchd snippets below replace it elsewhere); `install --dry-run` prints the XML
  it would register and touches nothing.

On Linux/macOS use the native mechanisms instead of this tool (same `python -m service run` command, `vendor` first on
`PYTHONPATH`). Paths are examples; adjust them to match your install.

```ini
# /etc/systemd/system/tal-ledger.service (or ~/.config/systemd/user/tal-ledger.service)
[Unit]
Description=TAL ledger loopback service
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/tal-ledger
Environment=PYTHONPATH=/opt/tal-ledger/vendor:/opt/tal-ledger:/opt/hermes-agent
Environment=LEDGER_TOKENIZER_BRANCH=jieba
ExecStart=/usr/bin/python3 -m service run --port 18765 --state-dir /var/lib/tal-ledger
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```xml
<!-- ~/Library/LaunchAgents/com.example.tal-ledger.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.tal-ledger</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>-m</string><string>service</string>
    <string>run</string><string>--port</string><string>18765</string>
    <string>--state-dir</string><string>/var/lib/tal-ledger</string>
  </array>
  <key>WorkingDirectory</key><string>/opt/tal-ledger</string>
  <key>EnvironmentVariables</key><dict>
    <key>PYTHONPATH</key><string>/opt/tal-ledger/vendor:/opt/tal-ledger:/opt/hermes-agent</string>
    <key>LEDGER_TOKENIZER_BRANCH</key><string>jieba</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
</dict></plist>
```

`Restart=on-failure` and `KeepAlive` with `SuccessfulExit=false` restart only on abnormal exit, so a clean
`python -m service stop` keeps the service down until the next start.

## Archiving

```bash
# one-off backfill with a wide window (the watermark only moves forward; safe to repeat)
python -m adapter.archiver --hermes-root <HERMES_ROOT> --lookback-hours 168 --report report.md

# daily: rolling window (default 72 h, covers a night when the machine was off)
python -m adapter.archiver --hermes-root <HERMES_ROOT>
```

The cron task body is `plugin/ledger/cron/ledger_archive.py` (registered through Hermes' zero-model cron; every 3 h
on this machine). It is a thin client: it posts `POST /v1/maintenance.archive` to the local ledger service and never
opens the database itself — so **the cron path requires service mode to be running** (the service process archives
and also runs the obs rollup/retention; an obs failure does not affect the archive result). The window is
`[now−Nh, now)`; `--date YYYY-MM-DD` re-archives a fixed day. A single message longer than `MAX_CONTENT_CHARS`
(100,000) is head-truncated into the store (first 99,936 chars + marker `…[archiver truncated N chars]`) instead of
blocking the session; truncations are counted separately as `truncated_oversize` (not part of the reconciliation sum;
the message still counts as `inserted`).

## Design principles

- **Fail-open**: observation is fully wrapped; a failure only bumps `suppressed_writes`. Recall is never affected.
- **Bounded**: field lengths capped, sidecar hard-capped at 20 MB, retention windows and per-recall budgets as above; service requests have body, query, argument, concurrency and instance limits.
- **Diagnose, do not act**: reports give measured value + knob + evidence + re-check command; nothing rewrites memories or config on its own.
- **Reproducible numbers**: quantiles interpolate from fixed histogram buckets (flagged `_est`); raw events and daily rollups are never double-counted in one rate.
- **Old schema fails loudly**: schema drift reports `stale obs schema: missing …` instead of silently dropping events.

## Tests

```bash
python3 -m pytest tests -q      # full suite (Python 3.14, with jieba; current count in NOTES.md)
python tests/venv_smoke.py      # smoke test for bare standard-library environments (bigram branch)
```

One known flake: `tests/test_service_skeleton.py::test_auth_unknown_method_bad_request_and_body_limit` can abort on
Windows loopback (`ConnectionAbortedError: WinError 10053`) and fails that run; it passes on rerun (and did not
reproduce on the frozen-tree run).

`pytest` and `jieba` are both optional: without `jieba` the bigram branch runs. Two vendor-consistency tests skip
when the `_references` snapshot directory is absent. The suite covers retrieval semantics, bit-for-bit golden
regressions, incremental-vs-full-rebuild parity, layer-chain invariants (partial shadow, merge, rebuild),
token-priced warm-up capacity, service semantics (budget chain, resource limits, protocol compatibility fixtures),
archive idempotency, obs schema migration and CLI output. `tests/acceptance/` holds the acceptance scripts behind the
tables above (`b3_index_registry/` for table C, `readme_demo/` for [See it in action](#see-it-in-action)).

## Known boundaries

- Single user, single machine, local SQLite (WAL). Concurrency safety is single-process multi-threaded; this is not a distributed store or a multi-tenant service.
- Not a vector store: recall is BM25 plus tag gating; no embeddings, no model calls.
- Proxy signals (`lexical_reuse` / `searched_again`) are heuristics, not causal claims; dead/redundant memory rules produce candidate lists only.
- `why-memory` / `why-query` replay individual events only within the 14-day observation window; older days have rollups only.
- One shared index per database per process; **several *different* databases cold-loading at the same time do not share anything** and still contend.
- A 2× library (≈ 10k rows) passes the token-priced capacity check for the global index, but its warm 8k p95 (≈ 3.0 s) and single vendor scoring call (≈ 1.8 s) remain **TARGET-OPEN** — the floor is pure-Python BM25 scoring.
- Service mode is optional and off by default; once enabled, the archive cron path requires the service to be running. Inproc deployments should run `python -m adapter.archiver` directly for archiving.
- `obs_daily.long_query_low_cov` is a legacy column with v2.3 semantics (eligible rows, multi-line included); reports no longer read it. The 30-day R3 rate is counted on raw detail, and rolled days whose raw rows have expired are disclosed as `rolled_days_no_raw` rather than counted as clean.
- Rules v2.3 details, invariants and historical decisions live in [NOTES.md](./NOTES.md).

## Lineage & attribution

See [`NOTICE`](./NOTICE): `vendor/brain4agent/` is a byte-identical Apache-2.0 third-party copy; everything else is
original to this project. The lifecycle rules (supersede redirect, graveyard/restore, guarded decay, bitemporal
windows) are an independent re-implementation of Brain4Agent's documented behaviour; no other Brain4Agent file is
copied. Repository layout, topics and the two-file README convention (`README.md` English, `README.zh-CN.md` Chinese)
follow the same house style as [FlashFetcher](https://github.com/zyplanet/FlashFetcher-MCP).
