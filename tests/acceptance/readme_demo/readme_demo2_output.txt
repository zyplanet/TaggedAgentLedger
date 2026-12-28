memory_add -> {"ok": true, "memory_id": "a7fe552b3c4e4faa9e648f02140e3917", "kind": "preference", "tags": ["project:demo", "profile:de
memory_add -> {"ok": true, "memory_id": "9ddd7cc7bd2a47bfad9ad5221bf8d4b8", "kind": "fact", "tags": ["project:demo", "profile:default"
memory_add -> {"ok": true, "memory_id": "cd0bb0779d9c459fb1bd0de90abcbc2f", "kind": "procedure", "tags": ["project:demo", "profile:def
== prefetch('我平时怎么跑训练的') ==
## ledger recall (session=demo-sess, count=3, ref=f27a02e7)
Recalled memory — use only if relevant to the current turn.
- [project] (preference) [作者:dev] 训练偏好：用 WSL 跑训练，日志放 ~/train/logs
- [project] (fact) 训练脚本入口：python train.py --config configs/tiny.yaml
- [project] (procedure) [作者:dev] 起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0
corpus missing terms: 我, 平时

== memory_stats (excerpt) ==
{"by_kind": {"fact": 1, "preference": 1, "procedure": 1}, "graveyard": 0, "last_recall": {"session_id": "demo-sess", "query": "我平时怎么跑训练的", "count": 3, "deadline_hit": false, "warm_ready": true, "injected_ids": ["a7fe552b3c4e4faa9e648f02140e3917", "9ddd7cc7bd2a47bfad9ad5221bf8d4b8", "cd0bb0779d9c459fb1bd0de90abcbc2f"], "items": [{"memory_id": "a7fe552b3c4e4faa9e648f02140e3917", "version": 1, "tier": "project", "score": 1.2711745459262038, "coverage": 0.362273637026929, "missing_terms": ["我", "平时"

== obs cli health (clean demo db, 1 event) ==
== Q1 HEALTH window=24h (2026-12-27 → 2026-12-28, raw_days=1, rolled_days=0, origins=live) ==
events          : 1  (ok=1 empty=0 error=0)
hit_rate        : 1.00   zero_hit=0.00   dedup_empty=0.00 (0)   error_rate=0.00
latency_ms      : p50_est=-  p95_est=-  max=-  | search_ms p95_est=-
cold_start      : n=1  max=1.139  (excluded from latency hists / R7)
search_source   : cache=0 / search=1 (cache_share=0.00)
coverage        : p50_est=0.1  low(<0.4)=1.00
injected        : 3 rows / 1 events (avg 3.0)
drop_reason     : duplicate=6 low_coverage=0 budget=0 already_injected=0
tier_funnel     : session s/c/k 0/0/0 cut=0 | project s/c/k 3/3/3 cut=0 | profile s/c/k 3/3/0 cut=0 | global s/c/k 3/3/0 cut=0
top_missing     : 平时×3 我×3 跑×2 (n_terms=8, 模板疑似占比=0.0)
corpus_missing  : 平时×1 我×1 (n_terms=2)
long_query_low_cov: 0 / 0 (0.00)  cleaned=0 legacy=0  basis=raw_detail
dead_memories   : non_raw_live=3 eligible=0 dead=0 ratio=0.00 (grace=3d, no flag (denominator < min))  raw_turn live=0 (not counted as dead; retention window)
repeat_query    : 0 / 1 (0.00)  top: c81efc2e984ddf94×1
ref(proxy)      : lexical_reuse=0  searched_again=0  memories_touched=0  (proxy; O1 pending; R6/R9 off)
obs_health      : size=69632B  page=69632B  last_rollup_day=-  retention=ok
verdict         : insufficient_window (events=1 < 30)

exit 0
