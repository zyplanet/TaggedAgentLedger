memory_add -> {"ok": true, "memory_id": "124561c9d4a840e7be5b22bae0f1bdab", "kind": "preference", "tags": ["project:demo", "profile:de
memory_add -> {"ok": true, "memory_id": "df4ecbbc522b4f62bc3bd03ed78f4f27", "kind": "fact", "tags": ["project:demo", "profile:default"
memory_add -> {"ok": true, "memory_id": "70fb50468758416fb195c6b315b3e408", "kind": "procedure", "tags": ["project:demo", "profile:def
== prefetch('我平时怎么跑训练的') ==
## ledger recall (session=demo-sess, count=3, ref=7751cf76)
Recalled memory — use only if relevant to the current turn.
- [project] (preference) [作者:dev] 训练偏好：用 WSL 跑训练，日志放 ~/train/logs
- [project] (procedure) [作者:dev] 起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0
- [project] (fact) 训练脚本入口：python train.py --config configs/tiny.yaml
corpus missing terms: 我平, 平时, 时怎, 怎么, 么跑, 练的

== memory_stats (excerpt) ==
{"by_kind": {"fact": 1, "preference": 1, "procedure": 1}, "graveyard": 0, "last_recall": {"session_id": "demo-sess", "query": "我平时怎么跑训练的", "count": 3, "injected_ids": ["124561c9d4a840e7be5b22bae0f1bdab", "70fb50468758416fb195c6b315b3e408", "df4ecbbc522b4f62bc3bd03ed78f4f27"], "items": [{"memory_id": "124561c9d4a840e7be5b22bae0f1bdab", "version": 1, "tier": "project", "score": 1.2010446721090449, "coverage": 0.1592094763807032, "missing_terms": ["我平", "平时", "时怎", "怎么", "么跑", "练的"]}, {"memory_id":

== obs cli health (clean demo db, 1 event) ==
== Q1 HEALTH window=24h (2026-12-26 → 2026-12-27, raw_days=1, rolled_days=0, origins=live) ==
events          : 1  (ok=1 empty=0 error=0)
hit_rate        : 1.00   zero_hit=0.00   dedup_empty=0.00 (0)   error_rate=0.00
latency_ms      : p50_est=-  p95_est=-  max=-  | search_ms p95_est=-
cold_start      : n=1  max=0.909  (excluded from latency hists / R7)
search_source   : cache=0 / search=1 (cache_share=0.00)
coverage        : p50_est=0.1  low(<0.4)=1.00
injected        : 3 rows / 1 events (avg 3.0)
drop_reason     : duplicate=6 low_coverage=0 budget=0 already_injected=0
tier_funnel     : session s/c/k 0/0/0 cut=0 | project s/c/k 3/3/3 cut=0 | profile s/c/k 3/3/0 cut=0 | global s/c/k 3/3/0 cut=0
top_missing     : 么跑×3 平时×3 怎么×3 我平×3 时怎×3 (n_terms=15, 模板疑似占比=0.0)
corpus_missing  : 么跑×1 平时×1 怎么×1 我平×1 时怎×1 (n_terms=6)
long_query_low_cov: 0 / 1 (0.00)
repeat_query    : 0 / 1 (0.00)  top: c81efc2e984ddf94×1
ref(proxy)      : lexical_reuse=0  searched_again=0  memories_touched=0  (proxy; O1 pending; R6/R9 off)
obs_health      : size=69632B  page=69632B  last_rollup_day=-  retention=ok
verdict         : insufficient_window (events=1 < 30)

exit 0
