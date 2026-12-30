# T7-ISSUE1 独立验收探针（合同 §3 B 段 M1b + §4 C 段 jieba）— 预备稿

@verifier 2026-12-30，分支 `test/b7-issue1`（based on `dev@e73f4e7`，仅新增 `tests/acceptance/b7_issue1/` 与本文件）。

## 0. 定位与状态

- 本套是给 `feat/b7-issue1`（T7-ISSUE1，B=#1 M1b 首查、C=#1 主张二 jieba）**预先写好的独立验收探针**，不依赖 dev 的测试文件，也不改产品代码；与 `test/b7-golden`（`tests/golden/`、`tests/acceptance/b7_impl/`）互不重叠。
- **基线（`test/b7-issue1` 合入 `origin/dev@6ad3b48`（含 T7-RUST `d0b7de3` 与金标 31 条）后，B/C/D 均未交付）**：`run_all.py` 结果 = **13 PASS / 0 FAIL / 12 RED / 3 INFO**，exit 0（RED = 前置未交付，非失败）：p1 1 PASS（既有 `test_warm_budget.py`+`test_warm_ready.py` 22 passed）/ 3 RED；p2–p5 各 1 RED；p6 C5-0 RED + **C6-1a/C6-2a/C6-3 PASS**（`DEFAULT_MIN_COVERAGE=0.0`、双分支夹具 coverage 均有证据、`tests/golden` 在本树 31 passed）+ C6-2 INFO（bigram p50 0.270/p10 0.097/lt0.15 0.25；jieba p50 0.296/p10 0.129/lt0.15 0.25，`corpus_missing=[]`）；p7 自检 4 PASS；**p8 A7-1a/M1-1a/M1-1c/GATE-1a 4 RED**（A7-1b/list 保留、A7-1c 检索一致、M1-1b 制品 sha 值等式、GATE-1b/1c 5 PASS）。
- **探针口径已与 @orchestrator/@designer 对齐**：A7-① 探针 `p8` 用 spy 记录 **`build_index(items)` 与索引 `add_document` 收到的 token 载荷类型**（要求全为 `str`、`list` 混入时记 FAIL），并断言 **`state.tokens` 仍是 list**、检索结果与 list 路径对照库逐位一致；`release_gate.py` 挂载断言查 `b7_golden_gate.py --skip-probes` 引用、`--skip-probes` 实现存在、以及无回环调用。
- **B4 出口门**（≥3 轮真实 gateway 重启后首条非短路召回）无法离线完成：`p7` 是**只读核对脚本**（部署生效后由用户执行重启、再对 live obs 侧车跑），本轮自带合成样本自检（3 轮全过→PASS；某轮 7600ms→FAIL；仅 2 轮→PENDING；窗口内模板短路事件被跳过→PASS）。
- 正式验收时我会在独立 worktree（detach 到 `feat/b7-issue1` 最终 sha + merge `test/b7-golden` 与 `test/b7-issue1`）跑全量 `pytest tests -q`、`tools/release_gate.py`、本套 `run_all.py`，并对 B4 走「安装 → 交用户重启命令 → 读 obs」流程。

## 1. 探针清单与合同条目映射

| 文件 | 合同条目 | 断言摘要 |
|---|---|---|
| `p1_m1b.py` | **B1** 空 scope 即就绪；**B2** 预算分层 | 三个空 requested scope（库内只有 global 命中行）：`prepare(6600, 3 scopes, detail=True)` → `global_ready=True, timed_out=False, ready_scopes==3 keys`；**spy `retrieval.build_index` 零行调用数 == 0**（不构 0 行 index）；`wait_ms` 与不传 scopes 的 prepare 差 ≤50ms；同 payload `tiered_search` → session/project/profile `searched==0`、`warm_ready=1`、`deadline_hit=0`、global 层有证据；写一行 `project:` tag → 下一次 project 层 `searched≥1` 且召回该行（空→非空不卡死）；Rust/python 两后端各跑一遍。**B2**：`_warm_budget_ms()==PREPARE_WAIT_CEIL_MS==6600`、`SCOPE_WAIT_CAP_MS==2500`、`HARD_CEIL_MS==7400`、`7400+20<7500<8000`、默认 7000/7000/400 不变；慢 scope（5s）+ 快 global → `prepare` 耗时 ∈[2450,2950]ms 且 `global_ready=True, timed_out=True, ready_scopes` 为子集，随后 `tiered_search <4000ms`、有 global 证据、`deadline_hit=1, warm_ready=0`；慢 global → `tiered_search(warm_wait_ms=300, entry_budget_ms=700) < 725ms`、零证据、`deadline_hit=1, warm_ready=0`；既有 `test_warm_budget.py`/`test_warm_ready.py` 子进程 pytest 绿 |
| `p7_b4_post_restart_check.py` | **B4** 出口门（离线核对） | `--obs-db <ledger_obs.db> --restarts iso,iso,iso [--rounds-json]`：每轮取窗口内**第一条 live 非短路**事件（`matched_prefix==''`），要求 `duration_ms<7500 & warm_ready=1 & deadline_hit=0`；窗口内任一生效事件 `duration_ms>7500` 或 `cold_start=1 AND (warm_ready=0 OR deadline_hit=1)` → 该轮 FAIL；记录 `phase_json.prepare_ms`、`impl`、`tokenizer_branch`、`pid/StartTime`；**≥3 轮全过才 PASS**（不看中位数）；`--self-test` 4 条正反用例 |
| `p2_retokenize.py` | **C2** 切换/回滚任务（含 **C2-7** `entry.cancel` 块边界停止） | 300 行 bigram：`retokenize_branch("jieba")` 属性/`state→done`/`done_count==total==300`；每行 `token_branch=='jieba'` 且 `tokens == " ".join(both_tokens(text))`；切换后搜索命中；取消/续做：`RETOKENIZE_CHUNK=20` + 慢 tokenizer，首块后 `cancel()` → `state=='cancelled'`、`0<done<300`、已迁移行整行迁移，重跑完成且 `index_fn` 调用数 == 剩余行数；**C2-7**：120 行/chunk 10/慢 tokenizer，`done==10` 时置 `store._entry.cancel.set()` → 应在下一块边界停止（`state!='running'` 且 `done<total`）；运行中重复调用返回同一 job；回滚 `bigram` 对称；非法 target → `ValueError`；无 job `retokenize_status() is None`；运行中 `retokenize_status()` 含 `{target,state,done,total}`；provider `memory_stats` 有 `retokenize`；切换轮 99 行以 `force_branch='jieba'` 打开 `prepare(warm_wait_ms=200) ≤225ms` 且 job `total==99`；df 复用：切换完成后新 store 准备/建索引 **index_fn 调用数 == 0**；INFO 记录切换/稳态/回滚耗时 |
| `p3_tokenizer_branch.py` | **C1** 默认 bigram / 显式分支 | `parse_tokenizer_branch`：`None/""/bigram/jieba/BIGRAM/" jieba "` 规范值与 None warning，非法值 → `("bigram", warning 含 LEDGER_TOKENIZER_BRANCH + invalid)`；`resolve_tokenizer_branch`：jieba 可 import → `("jieba", None)`，不可 → `("bigram", warning 含 not importable)`；env 语义（系统 python3 **有 jieba** 时）：未设 → `tokenizer_branch()=="bigram"`、`tokenizers()[0](text)==tokenize(text)≠both_tokens`、`store.branch=="bigram"`、`stats()["tokenizer"]=="bigram"`；`env=jieba` → jieba/both_tokens；`env=bogus` → bigram；provider `memory_stats["config_warning"]`：未设 None、bogus 含 env 名、jieba+隐藏 jieba 含 env 名与 not importable；`tests/test_b7_tokenizer_branch.py` 子进程 pytest 绿 |
| `p4_obs_branch.py` | **C3** `tokenizer_branch` 列 | 新库列 `TEXT NOT NULL DEFAULT ''` 追加在 `impl` 之后（末尾）；outcome CHECK 不变；`schema_version==1`；`obs_daily` 无新列；旧 sidecar `DROP COLUMN tokenizer_branch` + 旧式行 → 惰性补列/旧行 `''`/二次幂等/行数保留；值域写入侧 `''|bigram|jieba`（garbage/超长→`''`，≤8 字符）+ `GROUP BY tokenizer_branch` 切片；`phase_json` 不被 `tokenizer_branch`/`impl` 污染；provider 事件：bigram store → `bigram`、`env=jieba` store → `jieba`、模板短路事件 → `''`（且 `matched_prefix='[discussion:'`）；`health()["tokenizer_branch"]` 分布（bigram/jieba/unset 计数）与 `render_health` 行 |
| `p5_cost_model.py` | **C4** 容量成本模型分档 | `WARM_COST_MS_PER_1K_TOKENS==1.2`、`WARM_COST_MS_PER_1K_TOKENS_RUST==0.25`；`est_build_ms` 精确值：`1_923_227→2308.8`、`5_622_175(rust)→1405.75`、`11_244_350(rust)→2811.25`、`3_846_454(rust)→961.75`、`3_846_454→4616.4`；预算门算术：jieba python 1× 6747.6 > 6600（over）、rust 1×/2× 在预算内、bigram 1×/2× 在预算内；warm stats 块 `warm_cost_backend` 在 rust 臂为 `rust`、python 臂为 `python`，且 `warm_est_global_ms == est_build_ms(tokens_global, rust=<arm>)`；超预算 surface：python+jieba 规模 → `warm_over_budget=True` + 一条 `over budget` WARNING + **分支保持 jieba（不自动回滚）**；同负载 rust 臂不超 |
| `p6_jieba_vendor.py` | **C5** vendor/许可/校验和/体积/耗时；**C6** `min_coverage` 不动 + 双分支 coverage 基线 | `vendor/jieba/__init__.py`；`LICENSE` 含 `MIT License`；`NOTICE` 含 jieba 0.42.1；`dict.txt` sha256 == 上游 0.42.1 校验和 **`7197c321…88e12a8`**（5,071,852 bytes，本机 site-packages 副本核对）且 NOTES 记录同值；fresh 子进程 `sys.path[0]=vendor/` 时 `jieba.__file__` 在 `vendor/jieba/` 且 `lcut` 可用，记录 import / 首次 lcut 耗时；`plugin/install.py` staging 含 `vendor/jieba/{__init__.py,dict.txt,LICENSE}`，记录 staged/vendor 体积；`DEFAULT_MIN_COVERAGE==0.0` 且 `parse_min_coverage(None)==(0.0,None)`；双分支 coverage 基线（固定 5 篇夹具语料，记录 p50/p10/min/<0.15 占比 + `corpus_missing`）；若 `tests/golden` 已合入则子进程复跑金标 |

| `p8_issue1_extras.py` | **§5/D A7-① 残余 + M1 LF + 发布门挂载** | A7-①：临时库 12 行 → `prepare`/`tiered_search` 时 spy `retrieval.build_index` 与返回索引的 `add_document`，断言载荷类型**全为 `str`**（DB `memories.tokens` 原串）、`list` 出现即 FAIL、未交付为 RED；`state.tokens` 值类型仍 `list`；检索证据 id+`float.hex(score)` 与不装 spy 的 list 路径对照库逐位一致。M1：`vendor/ledger_core_rs/SHA256SUMS` 无 `
` 且以 `
` 结尾、值 == pyd sha256、`tools/build_rust.py` 具有 LF 写入语义；INFO 记录 pyd sha 是否仍 == `4199124` 已验制品 `5f433ee5…`。GATE：`tools/release_gate.py` 含 `b7_golden_gate.py --skip-probes` 子进程挂载（未挂载 RED）、`--skip-probes` 实现存在、`b7_golden_gate.py` 不回调 `release_gate`（无递归） |

## 2. 复跑命令

```bash
python3 tests/acceptance/b7_issue1/run_all.py                 # 全部探针（--json-dir 落 JSON）
python3 tests/acceptance/b7_issue1/p1_m1b.py                  # B1/B2
python3 tests/acceptance/b7_issue1/p7_b4_post_restart_check.py --self-test
# 部署生效后（用户执行重启）再跑 B4 核对：
python3 tests/acceptance/b7_issue1/p7_b4_post_restart_check.py \
    --obs-db <ledger_obs.db> --restarts "<iso1>,<iso2>,<iso3>" [--rounds-json rounds.json]
```

对其它 worktree 跑：`B7_REPO_ROOT=D:/hermes-workspace/wt-b7-issue1 python3 tests/acceptance/b7_issue1/run_all.py`（系统 `python3`，带 jieba 0.42.1）。

## 3. 正式验收时的补充核对（探针之外由我手工/脚本确认）

- `pytest tests -q` 全量（含 dev 的 `tests/test_b7_m1b.py`、`tests/test_b7_tokenizer_branch.py` 等）与 `tools/release_gate.py` PASS（1× 硬门 + 2× 不退化）。
- 合并 `test/b7-golden` 后 `tests/golden` 双分支金标仍全绿（C6 的「jieba vendor 落地后金标须重生成并带 `gen_golden.py --check` 证据」）。
- `git diff 4fe11e1..<sha>` 核对未改 `DEFAULT_MIN_COVERAGE` / `parse_min_coverage` / `vendor/brain4agent/*` / `phase_json` 冻结键集 / `outcome` CHECK / `schema_version`；`obs_daily` 无新列。
- 文档：`README.md`/`README.zh-CN.md` 环境变量表（默认 bigram、显式切换、fallback+jieba 告警说明）、`NOTES.md`（A3 顺序纠正、默认分支、切换任务、`tokenizer_branch` 列、成本两档与标定、jieba 版本/sha256/体积/import 耗时、`min_coverage` 顺序、切换轮降级）、`NOTICE` 的 jieba 条目。
- 插件/staging：`plugin/install.py` 安装到隔离 home 后 `vendor/jieba/**` 在包内（随 `vendor/**` 复制）。
- B4：待部署后由用户执行重启（team 不自行重启），用 `p7` 取 ≥3 轮样本，3/3 通过才写 PASS。
- 发布门挂载：`tools/release_gate.py` 末尾硬门子进程跑 `tools/b7_golden_gate.py --skip-probes`，并在验收树实跑确认失败会传导为 gate FAIL（挂载后 release_gate 结果里应出现该硬门行）；完整 `python3 tools/b7_golden_gate.py`（含性能探针）由验收方独立整跑。
- Rust 制品：核 `.pyd` sha256 是否仍为 `4199124` 已验制品 `5f433ee5…`；若重编译则必须 `SHA256SUMS` 同步且 `p3` A7-M 复测 `<100ms` 通过。
- jieba vendor：`C5` 会实测 vendor-only fresh 子进程 import（`sys.path[0]=vendor/`，`jieba.__file__` 必须在 `vendor/jieba/`）、`dict.txt` sha256 == 上游 0.42.1、staging 体积、以及 Hermes 网关 venv（无 jieba）下默认 bigram 与 `force_branch='jieba'` 兼通。

## 4. 已知口径 / 备注

- C4 的「python 后端 jieba 超预算」数值来自合同精确值（`est_build_ms(5_622_175)==6747.6`）与 mock 超预算路径（`est_build_ms` 打桩到 6747.6）验证 `warm_over_budget`/WARNING/不回滚；不在探针里真造 5.6M token 的库（耗时与磁盘都无必要）。
- C4 的 `warm_cost_backend` 探针兼容 `stats()["warm"]` 嵌套块或扁平 `warm_*` 键两种落地形状（按后缀查字段）。
- p2 取消/续做用 `RETOKENIZE_CHUNK=20` + 0.004s/行 tokenizer 包装制造可取消窗口；`index_fn` 调用数 = 剩余行数（不含 query 侧）。
- p7 读取侧车用 `mode=ro`，列按 `PRAGMA table_info` 自适应（兼容旧 sidecar 无 `impl`/`tokenizer_branch`）。
