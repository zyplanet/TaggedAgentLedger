# batch7 issue #1 交付报告（T7-ISSUE1：M1b + jieba + D 挂载）

- 分支：`feat/b7-issue1`（worktree `D:\hermes-workspace\wt-b7-issue1`，基线 `dev@d0b7de3`/TRACKER `6ad3b48`，已合 `test/b7-issue1@2b2f8fd`）
- 合同：`issues/batch7_issue1.md` §3–§6（B1–B4、C1–C6、D）+ 补遗 `dev@29f7992`（A1/A4 裁定）+ `test/b7-issue1@2b2f8fd` 探针口径
- 合同条款 → 实现/测试映射见 `NOTES.md` §7.2；本报告只给数字、命令与清单。

## 1. commit 列表

| # | commit | 内容 |
|---|---|---|
| 1 | `86f2f11` | **B（M1b）**：B1 空 scope 即就绪 + B2 scope 等待上限/预算分层 + 常数不变量；A7-①/D store 建索引路径（`_prewarm_once`/`_full_rebuild`/`_full_state_from_db`/`_build_scope_index`/`_index_for` 传 DB 原串，去零行 seed）；C4 计价管道（`est_build_ms(..., rust=)`、`warm_cost_backend`）；`tests/test_b7_m1b.py` + `tests/test_warm_budget.py` 3 处后端感知预期 |
| 2 | 见交付消息 | **C（jieba）+ D 余项**：C1 分支单一来源（默认 bigram）、C2 `RetokenizeJob`/`retokenize_branch`（入口委托）、C3 obs `tokenizer_branch`、C4 jieba 超容量告警不自动回滚、C5 `vendor/jieba` + LICENSE + NOTICE + `test_plugin_loader` staged 断言、C6 固定短句断言；M1 `SHA256SUMS` LF（`build_rust.py` `write_bytes`，`.pyd` 未重编）；发布门挂 `b7_golden_gate.py --skip-probes`；`tests/test_b7_tokenizer_branch.py`、README 双语、NOTES §7.2 |

## 2. 合同条款自测（探针逐个）

`python3 tests/acceptance/b7_issue1/run_all.py`（`2b2f8fd` 基线：13 PASS / 0 FAIL / 12 RED / 3 INFO）

| 探针 | 覆盖 | 本次结果 |
|---|---|---|
| p1 `m1b` | B1×4 + B2×4 | **17 PASS / 0 FAIL**（在 `run_all` 下以子进程复跑 `test_b7_m1b.py` 7 条 + `test_warm_budget.py`/`test_warm_ready.py` 22 条） |
| p2 `retokenize` | C2×6 | **14 PASS / 0 FAIL** |
| p3 `tokenizer_branch` | C1×6 + `test_b7_tokenizer_branch.py` | **11 PASS / 0 FAIL** |
| p4 `obs_branch` | C3×6 | **14 PASS / 0 FAIL** |
| p5 `cost_model` | C4×5 | C4-1/2/3 PASS；**探针自身缺陷**：`main()` 调 `_warm_arm("python", tmp, rec)` 少传 `check_prefix`（`TypeError`），C4-4/5 未执行 → 已报 @verifier（未改探针） |
| p6 `jieba_vendor` | C5×5 + C6 | 7 PASS / 2 FAIL：**C5-2b** 待 NOTES 落地后转绿（本报告同 commit 的 NOTES 已写 dict sha）；**C5-4a 探针缺陷**：`staging` 目录未 `mkdir` 就调 `plugin/install.py`（install 既有契约拒绝不存在 home → `NotADirectoryError`），已报 @verifier |
| p7 `b4_restart` | B4 离线自检 | 4 PASS（真实 ≥3 轮重启留部署阶段） |
| p8 `issue1_extras` | A7-①/M1/发布门 | A7-1a/1b/1c PASS（build items 全 `str`，`state.tokens` 仍 `list`，搜索结果与 list 对照逐位一致）；M1/GATE 项在本 commit 转绿 |

**探针缺陷（需 @verifier 修 `test/b7-issue1`，非产品实现问题）**
1. `p5_cost_model.py`：`_warm_arm` 签名 4 参，`main` 两处调用只给 3 参（`TypeError: missing 1 required positional argument: 'check_prefix'`），C4-4/C4-5 无法执行。
2. `p6_jieba_vendor.py` C5-4：`staging = tmp / "staging_home"` 未 `mkdir` 直接 `subprocess install.py staging`；`plugin/install.py:63` 按既有契约拒绝不存在的 HERMES_HOME（既有测试 `tests/test_plugin_loader.py` 先 `home.mkdir(parents=True)`）。建议探针先 `staging.mkdir(parents=True, exist_ok=True)`。本地按修正后方式实测：rc=0，staged `vendor/jieba/{__init__.py,dict.txt,LICENSE}` 均在。

## 3. 关键数字

### 3.1 首查/预算（B1/B2）
- `SCOPE_WAIT_CAP_MS=2500.0`，`PREPARE_WAIT_CEIL_MS=6600.0`，`HARD_CEIL_MS=7400.0`；`7400+20 < 7500 < 8000`。
- 空 scope（3 个 requested 均 0 成员）：prepare 立即返回（`global_ready=True, timed_out=False, ready_scopes==requested`），与无 scope prepare 的 `wait_ms` 差 ≤50ms；零行 `build_index` 调用 0；tiered_search `searched=0` / `warm_ready=1` / `deadline_hit=0` / global 证据照常；写一条 `project:p1` 行后下一次搜索 `project.searched>=1` 且召回该行（Rust 与 Python 两臂）。
- 慢 scope（`_build_scope_index` sleep 5s，global 正常）：`prepare(warm_wait_ms=6600, scopes=3)` 在 **2.5s** 处部分就绪降级（B2-2 窗口 2450–2950ms 内）；随后 `tiered_search`（默认预算）总耗时 <4000ms、`deadline_hit=1`、global 证据仍在。
- 慢 global（2s build，`warm_wait_ms=300, entry_budget_ms=700`）：tiered_search 在 `300+400+20ms` 内返回零证据降级（`deadline_hit=1, warm_ready=0`）。

### 3.2 分支切换（C2，300 行短文 / 99 行切换 DB）
| 指标 | 值 |
|---|---|
| 一次切换 bigram→jieba（300 行，chunk 200） | **309–323 ms**（`job.wait` 到 done，tokens==`' '.join(both_tokens(text))` 全部 300 行） |
| 取消 + 续做（chunk 10/20） | cancel 后 `state=cancelled`、`done=migrated<300`、行整行一致（半迁移 0）；续做 `index_fn` 调用数 == remaining（C2-2d: 278/278） |
| 回滚 jieba→bigram（300 行） | <1 ms（探针打印 0ms；单块） |
| df 复用稳态（新 jieba store 打开 jieba tokens） | prepare **8–33 ms**，`index_fn` 调用 **0** |
| 切换轮 prepare（99 行，`warm_wait_ms=200`） | **200.3 ms** 返回（≤225），job `running/done`、`total=99` |

### 3.3 容量表（C4，现网只读副本 5002 行；`budget = 6600 ms`）
| 分支 | tokens | python 档 (×1.2/1k) | rust 档 (×0.25/1k) |
|---|---|---|---|
| bigram | 1,942,103 | 2331.6 ms | 485.8 ms |
| jieba | 5,640,810 | **6769.2 ms > 6600 → `warm_over_budget=True` + WARNING（不自动回滚）** | 1410.2 ms |

### 3.4 coverage 基线（C6，`DEFAULT_MIN_COVERAGE=0` 未动）
| 语料 | 分支 | p50 | p10 | min | <0.15 占比 | corpus_missing |
|---|---|---|---|---|---|---|
| fixture（4 query × evidence） | bigram | 0.270 | 0.097 | 0.097 | 0.25 | [] |
| fixture | jieba | 0.296 | 0.129 | 0.129 | 0.25 | [] |
| 现网只读副本（30 真实 query，300 evidence） | bigram | 0.540 | 0.263 | 0.174 | 0.00 | — |
| 现网只读副本 | jieba | 0.595 | 0.362 | 0.203 | 0.00 | — |

固定短句断言（`tests/test_b7_tokenizer_branch.py::test_c6_...`）：语料 "部署日志检索"，query "部署日志检索管道参数" → jieba 分支 `corpus_missing == ("管道", "参数")`，跨词界 bigram 切片 `索管`/`道参` 不出现。

### 3.5 体积 / import 耗时（C5）
| 项 | 值 |
|---|---|
| `vendor/jieba/` | **7.70 MB**（干净树／git tracked；`__init__.py`、`__main__.py`、`_compat.py`、`dict.txt`、`finalseg/*`、`LICENSE`；工作树含运行期 `__pycache__` 时 `du` 显示 8.94 MB） |
| `vendor/` 合计 | **8.31 MB**（干净树；含 `__pycache__` 时 9.60 MB） |
| staged 插件（`plugin/install.py` → 临时 home） | 9.13 MB（`vendor/` 8.31 MB，其中 `vendor/jieba` 7.70 MB；含 `.pyd`） |
| `dict.txt` | 5,071,852 B，sha256 `7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8`（上游 0.42.1 一致） |
| 冷 import `core.retrieval`（不含 jieba） | 27.5 ms |
| 冷 `load_jieba()`（模块 import，词典未加载） | 12.7 ms |
| 首次 `lcut`（首次加载词典） | 293.4 ms |

### 3.6 建索引输入 str vs list（D / A7-①）
- 600 行同进程 `build_index`：str 入口（DB `memories.tokens` 原串）中位 **13.2 ms** vs list 入口 **31.0 ms**（同进程对照，仅相对比较）。
- `state.tokens` 值类型仍 `list`；tiered_search 证据 `(memory_id, float.hex(score))` 与不装 spy 的 list 路径对照逐位一致（p8 A7-1c）。

### 3.7 M1 / 发布门
- `vendor/ledger_core_rs/SHA256SUMS` LF（91 B → 90 B，无 CR）；值 `5f433ee5e6c4b7b1d5353d297e10f8a4721ee604d983719a6b4fecfe88ddc949` == `.pyd`（541,696 B，未重编）。
- `tools/build_rust.py` 改 `write_bytes` + 无 CR 断言。
- `tools/release_gate.py` 附加硬门子进程 `[sys.executable, tools/b7_golden_gate.py, --skip-probes]`（`rc!=0` → `hard_fail += golden_gate`）；`b7_golden_gate.py` 不回调 `release_gate`（无递归）。

## 4. 自测命令（原样复跑）

```bash
cd D:/hermes-workspace/wt-b7-issue1
python3 -m pytest tests -q                        # 全量（本轮 628 passed / 0 failed，见 §5）
python3 tests/acceptance/b7_issue1/run_all.py     # 探针汇总（p5/p6 探针缺陷见 §2）
python3 tools/b7_golden_gate.py                   # 完整金标门（31/31 + 探针）
python3 tools/release_gate.py                     # 发布门（含内嵌 golden_gate --skip-probes 硬门）
cargo test --no-default-features --offline --manifest-path native/ledger-core-rs/Cargo.toml   # 11 passed（未改内核）
```

Hermes 网关 venv（无 pytest、无 site-packages jieba）：
```bash
"C:/Users/diphda/AppData/Local/hermes/installs/c748b332f02f432e/environments/919bb8ca9951488ba6600f438ed55ffc/venv/Scripts/python.exe" -c "import sys; sys.path.insert(0,'D:/hermes-workspace/wt-b7-issue1'); from core import retrieval, _backend; print(retrieval.tokenizer_branch()); print(retrieval.load_jieba()); print(retrieval.tokenizers('jieba')[0]('部署日志检索')); print(_backend.backend().probe())"
```

## 5. 全量测试与已知差异

- `pytest tests -q`：见交付消息中的最终数字。
- 默认分支改为 bigram 后按 C1.6 调整的既有断言（未删断言）：`tests/test_warm_budget.py`（3 处）、`tests/test_b7_rust.py`（`ROW_COLUMNS` 尾序 + M1 LF 断言）、`tests/test_entry_validation.py::test_tiered_scope_budget_exceeded_degrades_zero_traces`（空 scope 语义变化，改用非空未预热 scope）。
- 未做/未覆盖：B4 的 ≥3 轮真实 gateway 重启采样（部署阶段，@verifier `p7_b4_post_restart_check.py`）；`ops` 侧 `tokenizer_branch` 只在测试库验过，生产 obs 切片待部署后看；`.pyd` 未重编，首次真实 `LEDGER_TOKENIZER_BRANCH=jieba` 生产切换建议先在只读副本演练（本报告 §3.2/3.3 已给数字）。
