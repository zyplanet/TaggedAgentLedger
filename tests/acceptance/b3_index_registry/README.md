# batch3 `IndexRegistry` 验收门（verifier-owned）

设计要求：`docs/design` + @designer 契约（key `(realpath(db_path), branch)`、不可变 `IndexState`、
overlay 增量、单飞预热 `build_count==1`、refcount、打分不持 `_search_lock`、`phase_json` 键不变）。

## 验收输入（已就绪，dev 可从 `main@70613fe` 切分支开工）

- 数据集：**6976 行 as-of 快照**。live `ledger.db` 已被 raw_turn 保留 cron 裁到 ≤5000 行
  （`created_at <= 2026-12-27T05:37:40Z` 只剩 3180 行），基线不可再从 live 复现 → 固定为
  `D:/hermes-workspace/_references/asof-6976-ledger.db`（15:09 拷贝）；`common.source_db()` 取
  `B3_SOURCE_DB` → 冻结副本 → live+裁剪。
- 解释器：**网关 venv 的 `python`**（bigram 分支），所有 gate 在 fresh 子进程中跑。

## 六条门（@designer §8）

| 门 | 脚本 | 通过判据 |
|---|---|---|
| 1 4 实例并发冷起 | `g1_cold4.py <i>`（`run_all` 跑 3 轮） | 空召回 0、无 `duration_ms>7500`、全部 `<8000`；每样本输出 `warm_ready/deadline_hit/count/duration_ms` 四列原始值；`build_count==1` + `warm_workers_active<=1`（20ms 采样）+ 结束 active=0（`warm_workers_spawned` 仅诊断） |
| 2 降级路径残余 | `g2_degraded_residual.py` | GATE：A 同 key 占 `build_lock` + prepare 耗尽预算；B **同 key** 4 实例并发（3 个后台搜索 + 1 个降级测量）。各 2 样本 `duration_ms ≤ 7500`、`kept ≥ 1`、`deadline_hit=1`、`searched + deadline_cut == candidate_cap`（禁止改写查询串/术语子集）；报 `S = duration − prepare_ms`。INFO（不计门）：`X_cross_db_contention` 3 个不同 key 冷建抢 GIL，记录 TARGET-OPEN 数字 |
| 3 单飞 + refcount | `g3_refcount_single_flight.py` | 4 实例同 key `build_count == 1`、`warm_threads == 1`（单次构建场景）、`epoch ≥ 1` 单调；A close 后 B 可用且不重建；都 close 后 Entry 消失；warming 中 close 不发布、下次重新构建 `build_count==1/epoch==1` |
| 4 overlay 增量 + 无锁读 | `g4_overlay_incremental.py` | add 发布新 epoch、B 不重建即见新行；delete 后 B 不再返回；逐条 add/delete epoch 严格递增、state.epoch==registry.epoch；占 `build_lock` 时读者 p95<500ms；3 读者并发 `add max ≤ 500ms`；一次 tiered_search 内另一 store 发布不泄漏进四层；8 线程并发 vendor search 与串行逐位相等；取消 warming 不耗 epoch |
| 5 外部契约不变 | `g5_invariants.py` | `ROW_COLUMNS`/`ADDITIVE_COLUMNS`/`tiers_json` 投影无 `candidate_cap/deadline_cut`；`phase_json` 键集合恒定；live obs `schema_version=1`、列数 ≤36 |
| 6 既有门 | `run_all.py --pytest --gate` | `pytest tests -q`、`tools/release_gate.py` 原始日志落盘 exit 0 |

## 运行

```bash
export B3_ROOT=<batch3 checkout>          # 默认 D:/hermes-workspace/hermes-memory
cd tests/acceptance/b3_index_registry
python run_all.py --runs 3 --pytest --gate  # 判据：每个 gate exit 0 → ALL PASS
```

- 单条复跑：`python g1_cold4.py 1`、`python g2_degraded_residual.py` 等。
- 结果 JSON / 原始输出：`_reports/<gate>.json`（`summary.json` 为总表）。
- `41a07df`（batch3c，**验收通过**，报告 `reports/acceptance_batch3_41a07df.md`）：G1–G5 ALL PASS，pytest 445。
- `073d3cf`（batch3d，**验收通过，已随部署 #12 合入 main@cc946d1**）：G1 12/12（3473–5361ms、`peak_active=1`、`spawned=1`）、
  G2 A2 `lock_wait_ms=607.0`、G3–G5 ALL PASS、pytest 446。
- 对照记录（不合并）：`5d9f0bc` 首版 — G1 过但 G2 因 `DEGRADED_QUERY_TERMS=6`（searched=684/812）FAIL、
  G4 epoch 起步 402（mark_dirty 逐写 +1）；`dc2e7f1` batch3b — 冻结 state + overlay + publish-only epoch 通过，
  残留 per-store `_search_lock` 由 batch3c 移除。
- 历史数据口径：`warm_ready` 只看新进程 StartTime 之后写入的行，脚本不对全表做不变量断言。