# T7-ISSUE1 正式独立验收报告（issue #1：M1b 首查 + jieba + D 挂载）

**verdict：PASS（R1 复验后终判，2026-12-30）—— 首轮 FAIL 的 C2-7 已在 `516ac62` 修复并独立复验通过；全部条款（B1/B2、C1–C6、A7-①、M1、发布门、全量测试/门禁）PASS。**

> 首轮（`1fb01da`）verdict = FAIL：C2-7 `entry.cancel` 未让 job 在块边界停止；R1（`516ac62`）修复后复验见 §8。
> 结论：**T7-ISSUE1 可合并**（B4 的 ≥3 轮重启样本仍留部署阶段，用 `p7_b4_post_restart_check.py`）。

@verifier 2026-12-30。验收对象：`feat/b7-issue1` 交付 `1fb01da`（含 `86f2f11`）+ 探针 `test/b7-issue1@4f17c17`。合同：`issues/batch7_issue1.md` §3–§6 + `dev@29f7992`。

## 0. 验收基线与独立性

- 独立验收 worktree：`D:\hermes-workspace\wt-verify-issue1`（`git checkout --detach 1fb01da` → merge `origin/test/b7-issue1@4f17c17` → merge `origin/dev@0a4bbef`（仅 TRACKER）→ HEAD `e0efc03`）。
- 边界核对：`git diff origin/test/b7-issue1 HEAD -- tests/golden tests/acceptance tools/b7_golden_gate.py` **为空**；`git diff 2b2f8fd 1fb01da -- tests/golden tests/acceptance tools/b7_golden_gate.py TRACKER.md vendor/brain4agent` **为空**（dev 未改验收独占路径、未碰 TRACKER、`vendor/brain4agent` 零 diff）；`.pyd` sha256 == `5f433ee5e6c4b7b1d5353d297e10f8a4721ee604d983719a6b4fecfe88ddc949`（未重编）。
- 环境：Windows 11 / 系统 `python3` 3.14.9（pytest 9.0.2、jieba 0.42.1）+ Hermes 网关 venv python；未重启 gateway、未触碰真实库/真实 profile（临时库 + `release_gate` 自有副本）。
- 原始证据：`C:/Users/diphda/AppData/Local/hermes/profiles/verifier/cache/scratch/b7_i1_formal_probes/`（run_all JSON+log）、`b7_i1_formal_pytest.log`、`b7_i1_formal_golden_gate.log|.json`、`b7_i1_formal_release_gate.log|.json`。

## 1. 探针/门禁总览

| 项 | 结果 |
|---|---|
| `tests/acceptance/b7_issue1/run_all.py` | **86 PASS / 1 FAIL**（p1 17、p2 14P+1F、p3 11、p4 14、p5 8、p6 9、p7 自检 4、p8 9；INFO 7） |
| `python3 -m pytest tests -q` | **628 passed** in 123.00s（0 failed；已知 loopback flake 本轮未出现） |
| `python3 tools/b7_golden_gate.py` | **B7 GOLDEN GATE PASSED**（金标 31 + 探针 57/57；冻结语料 rust 建索引中位 **87.57 ms** 样本 `[86.052, 88.845, 99.837, 87.57, 83.766]`；120-term 长 query 中位 **1.087 ms**；`_expand` 0.0013/0.0016ms；2× 152.4ms、python 2011.9ms；impl 分布 `{rust:12, fallback-import:8}`） |
| `python3 tools/release_gate.py` | **GATE PASSED**，含内嵌硬门 `PASS golden_gate(--skip-probes) rc=0 B7 GOLDEN GATE PASSED`（prewarm_1x 324.7ms、warm p95 732.0ms、add max 147.9ms、heartbeat 33.8ms、lock_wait p95 8.38ms、prewarm_2x 943.6ms≤6600） |
| `cargo test --no-default-features --offline` | **11 passed**（内核未动） |

## 2. 逐条 verdict

| 条款 | 结果 | 证据摘要 |
|---|---|---|
| **B1×4 / B2×4** | PASS | p1 **17/17**：3 个空 scope prepare 立即返回、零行 `build_index` 调用 0、`wait_ms` 差 ≤50ms、tiered `searched=0/warm_ready=1/deadline_hit=0` 且 global 有证据、空→非空写行后召回；Rust/Python 两臂；慢 scope 在 2500ms 部分就绪降级（随后 tiered <4000ms 有 global 证据）、慢 global `300+400+20ms` 零证据降级；常数 `6600/2500/7400`、`7400+20<7500<8000`、默认 7000/7000/400 不变；`test_b7_m1b.py` 与既有 warm 测试子进程全绿 |
| **C1×6** | PASS | p3 **11/11**：parse/resolve 纯函数、未设 env 默认 `bigram`（即使 jieba 可 import）、`env=jieba`→`both_tokens`、非法/不可 import → bigram+固定 warning、provider `config_warning` 三例、`tests/test_b7_tokenizer_branch.py` 子进程绿。**双解释器独立核实**：系统 `python3` 与 Hermes 网关 venv 在未设 env 时 `tokenizer_branch()=='bigram'`、`store._branch=='bigram'`、默认分词==`b4a_tok.tokenize`；`load_jieba().__file__` 均在仓内 `vendor/jieba/__init__.py`；`force_branch='jieba'` 两侧正常；`_backend.probe()==True` |
| **C2×6** | **FAIL（1 项）** | p2 **14 PASS / 1 FAIL**。300 行切换 state/total/done 与逐行 `token_branch`+`tokens==both_tokens` ✓；取消/续做（chunk 20，`index_fn` 调用 278==剩余）✓；重复调用同 job ✓；回滚 <1ms ✓；非法 target/`status is None`/provider stats ✓；切换轮 `prepare(200ms)=200.3ms` ✓；df 复用 `index_fn` 0 ✓；**C2-7 FAIL：`entry.cancel` 未让 job 在下一块边界停止**（详见 §3） |
| **C3** | PASS | p4 **14/14**：新库列 `TEXT NOT NULL DEFAULT ''` 在 `impl` 后、outcome CHECK 不变、`schema_version=1`、`obs_daily` 无新列、旧库 DROP+旧行迁移幂等且旧行 `''`、值域写入侧（越界→`''`，≤8 字符）+ `GROUP BY` 切片、`phase_json` 不污染、provider 事件 bigram/jieba/短路 `''`、`health()['tokenizer_branch']` 分布 + render 行 |
| **C4×5** | PASS | p5 **8/8**：常数 1.2/0.25、5 个精确 `est_build_ms` 值、预算门算术（jieba python 6747.6>6600 over；rust 1×/2× 在预算；bigram 在预算）；**warm 统计块**（`core.index_registry.stats()` 条目，键 `warm_cost_backend`/`warm_est_global_ms`…）python 臂 `cost_backend='python', est=1.2`、rust 臂 `'rust', est=0.25`，等于 `est_build_ms(tokens, rust=<arm>)`；python 臂超预算 `over_budget=True` + 1 条 WARNING 且同负载 rust 臂 `False`；python+jieba（env=jieba）`over=True`、WARNING 原文含 `tokenizer_branch=jieba` 与 `no automatic rollback`、**分支保持 jieba 不回滚**、召回仍出证据 |
| **C5×5 + C6** | PASS | p6 **9/9**：`vendor/jieba/{__init__.py,__main__.py,_compat.py,dict.txt,finalseg/*,LICENSE}`、无 `posseg/analyse/lac_small`、无 `__pycache__` 入仓（工作树 pyc 未跟踪）；LICENSE 为 MIT 原文（`Copyright (c) 2013 Sun Junyi`）+ NOTICE 条目；`dict.txt` sha256 `7197c321…e12a8`（5,071,852 B）且 NOTES 记录同值；fresh 子进程 vendor-only import（`jieba.__file__` 在 `vendor/jieba/`）；staging 含 `vendor/jieba/{__init__,dict.txt,LICENSE}`；`DEFAULT_MIN_COVERAGE=0.0` 未动；fixture 双分支 coverage 与 dev 报告一致（bigram 0.270/0.097/0.25；jieba 0.296/0.129/0.25）；`tests/golden` 31 passed；`test_c6_jieba_corpus_missing_excludes_cross_boundary_bigram_slices` 断言存在。**独立等价性核对**：vendored jieba 与本机完整 0.42.1（site-packages）在 8 条中英混合句子上 `lcut` 与 `tokenize` **逐 token 完全一致**（84 tokens）；`__version__=='0.42.1'` |
| **D：A7-① 残余** | PASS | p8 **9/9**：spy 记录 `build_index(items)` 与索引 `add_document` 载荷类型**全为 `str`**（str 项 36 / list 0）、`state.tokens` 值类型仍 `list`、证据 `(memory_id, float.hex(score))` 与 list 路径对照逐位一致 |
| **D：M1 LF** | PASS | `SHA256SUMS` 90 B、无 `\r`、以 `\n` 结尾；值 == `.pyd` sha（`5f433ee5…`，INFO 确认 == `4199124` 已验制品）；`tools/build_rust.py` 改 `write_bytes` |
| **D：发布门挂载** | PASS | `release_gate.py` 实跑出现 `PASS golden_gate(--skip-probes) rc=0`；`b7_golden_gate.py` 不回调 `release_gate`（无递归）；`--skip-probes` 实现存在 |
| **B4** | 待部署阶段 | p7 离线核对脚本自检 4/4（3 好→PASS / 7600ms→FAIL / 2 轮→PENDING / 短路事件跳过）；≥3 轮真实 gateway 重启样本在部署后跑 |

## 3. FAIL 项（精确复现）

**C2-7 — `entry.cancel` 未让 `RetokenizeJob` 在下一块边界停止**

- 合同原文（`issues/batch7_issue1.md` §4 C2）：「分支切换入口…`_prewarm_once` 委托 `retokenize_branch(self._branch)`，不再内联 28s 不可中止循环；**`entry.cancel` 也使 job 在下一块边界停止**」。
- 复现：`B7_REPO_ROOT=D:/hermes-workspace/wt-b7-issue1 python3 tests/acceptance/b7_issue1/p2_retokenize.py` → `FAIL C2-7 entry.cancel stops the job at the next chunk boundary: done_at_cancel=10 state_after=done done_after=120/120 stopped=True`。
  探针步骤：120 行 bigram 库、`RETOKENIZE_CHUNK=10`、tokenizer 每行 2ms；`job=st.retokenize_branch("jieba")` → `done==10` 时置 `st._entry.cancel.set()` → 等 3s：**job 继续迁移到 120/120 并 `state='done'`**（期望：在下一块边界停止，`done < total`、`state='cancelled'`）。
- 根因：`core/store.py::LedgerStore._retokenize_run`（约 892–947 行）只检查 `job._cancel.is_set()`（循环顶、行内、块后），**未检查 `entry.cancel`**（`retokenize_branch`/`close()` 也未把 `entry.cancel` 接到 `job.cancel()`）。
- 建议修法：`_retokenize_run` 的三处（循环顶 / 行内 / 提交后）条件改为 `job._cancel.is_set() or entry.cancel.is_set()`，置 `state="cancelled"`；并在 `tests/test_b7_tokenizer_branch.py` 补一条对应断言（120 行、chunk 10、慢 tokenizer、`entry.cancel.set()` 后 `wait` 完成且 `done < total`、行保持整行一致）。
- 复验命令（修好后）：`python3 tests/acceptance/b7_issue1/p2_retokenize.py`（应 15/15 PASS）与全量 `run_all.py`（应 87 PASS / 0 FAIL）。

## 4. 非阻断发现（建议同批修）

- **D1（文档）README 双语的第二张环境变量表里还留着旧的 `LEDGER_TOKENIZER_BRANCH | unset (interpreter probe)` 行**（与第一张表的默认 `bigram`、不自动切矛盾）；README.md:312 / README.zh-CN.md:285。删掉或改为指向第一行。
- **O1（报告/NOTES 体积口径）**：报告 §3.5 的 `vendor/jieba 8.94 MB` / `vendor/ 9.60 MB` 把工作树里生成的 `__pycache__`（未入仓、`.gitignore` 忽略）算进去了；干净树实测 `vendor/jieba` **7,698,427 B（7.70 MB）**、`vendor/` **8,305,458 B（8.31 MB）**、staged 插件 9.1 MB（含 `.pyd`）——与报告自己后两项一致，建议统一为干净树口径。
- **O2（切换窗口的 `prepare` 语义）**：以 `LEDGER_TOKENIZER_BRANCH=jieba` 打开 bigram 行库（200 行），`prepare(warm_wait_ms=200, detail=True)` 可在 ~40ms 返回 `global_ready=True, timed_out=False`，而此刻 `retokenize_status={'state':'running','done':0,'total':200}`、`_tokens` 为空；紧随的 `tiered_search(warm_wait_ms=50)` 仍正确返回 `warm_ready=False, deadline_hit=True, ev=0`（召回面未被误判就绪），完成后 `warm_ready=True, ev=10`。即回召层面的「切换轮 `warm_ready=0` 允许」成立，但 `PrepareOutcome.global_ready=True` 在仍有 stale 行时偏乐观，建议 `global_ready` 只在无 stale 行时置真（或 NOTES 写明该窗口语义）。
- **O3（关闭中的 job）**：`LedgerStore.close()`（store.py:667）先关连接再 release entry，未先 `job.cancel()`；若在切换中关库，worker 下一块在已关闭连接上抛异常 → job `state='failed'`（异常被捕获、每块事务保证行一致、重开库后新 job 续做）。建议 `close()` 里先 `job.cancel(); job.wait(0.2)`，状态更干净。
- **余量（沿用 T7-RUST 观察）**：A7 gate 臂本次 5 样本中单次 **99.837ms**、中位 87.57ms；门按中位判未越线，余量 ~12%。

## 5. 开发方调整过的 3 处既有测试（独立复核）

- `tests/test_warm_budget.py`：`est_build_ms` 预期改为后端感知（`rust=LedgerStore._warm_cost_rust()`）——符合 C4；超容量用例预算 1ms→0.1ms：**独立算术核实**两档最小计价 `est_build_ms(1, rust=True)=0.25ms`、`est_build_ms(1, rust=False)=1.2ms`，均 `> 0.1ms`，任何非空语料在两后端都会触发 over-budget；用例其余断言（`wait_warm` 自愈、`entry.warm_over_budget is True`、WARNING 恰 1 条、`stats()['warm_over_budget']`、二次搜索 `deadline_hit False` 且有证据）原样保留，强度未降。
- `tests/test_entry_validation.py::test_tiered_scope_budget_exceeded_degrades_zero_traces`：改为先写 2 行 `profile:dev2`（非空但未预热）再触发作用域超时；B1 后空 scope 即就绪使旧用例前提失效，替换合理；断言（`deadline_hit True/warm_ready False`、session/global `searched>0`、global 证据保留、profile 零 trace、预算 carry_over `+3`、`corpus_missing`、`wait_warm`）全部保留。
- `tests/test_b7_rust.py`：`ROW_COLUMNS[-2:]==("impl","tokenizer_branch")` + `SHA256SUMS` 无 CR/单 LF 断言——与 C3/M1 一致（`test_impl_column_is_additive_with_frozen_domain` 其余值域断言保留）。

## 6. 开发报告数字抽查（与我的独立实测一致）

- 切换 300 行：报告 309–323ms / 我 321–322ms；稳态 prepare 8–33ms / 我 9–22ms；`df_reuse index_fn calls=0` / 一致；回滚 <1ms / 一致。
- coverage fixture：报告 0.270/0.097/0.25（bigram）、0.296/0.129/0.25（jieba）/ 我 p6 完全相同。
- 容量表公式复核：1,942,103→ceil×1.2=2331.6、×0.25=485.75；5,640,810→6769.2 / 1410.25，与报告一致。
- vendor `dict.txt` sha / LICENSE / NOTICE / staging 清单 / 冷 import 数量级一致（import jieba 26.5ms vs 报告 27.5ms；首 lcut 298.1ms vs 293.4ms）。

## 7. 原样复跑命令

```bash
cd D:/hermes-workspace/wt-verify-issue1
python3 tests/acceptance/b7_issue1/run_all.py          # 当前 86 PASS / 1 FAIL (C2-7)
python3 tests/acceptance/b7_issue1/p2_retokenize.py    # 单跑 C2（FAIL C2-7）
python3 -m pytest tests -q                             # 628 passed
python3 tools/b7_golden_gate.py                        # B7 GOLDEN GATE PASSED (31 + 57, A7 median 87.57ms)
python3 tools/release_gate.py                          # GATE PASSED（含 golden_gate --skip-probes 硬门）
cargo test --no-default-features --offline --manifest-path native/ledger-core-rs/Cargo.toml   # 11 passed
```

## 8. R1 复验（`feat/b7-issue1@516ac62`，2026-12-30）

独立验收树：`D:\hermes-workspace\wt-verify-issue1-r1`（detach `516ac62` → merge `test/b7-issue1@b416446` + merge `origin/dev@7ecc0d1` → HEAD `a3b9226`）；`git diff origin/test/b7-issue1 HEAD -- tests/golden tests/acceptance tools/b7_golden_gate.py` 为空；`.pyd` sha == `5f433ee5…`，`native/`、`vendor/ledger_core_rs/` 相对 `1fb01da` 零改动（内核未动，无需复跑 cargo）。

| 项 | 结果 |
|---|---|
| `run_all.py` | **87 PASS / 0 FAIL / 0 RED**（p1 17 / **p2 15** / p3 11 / p4 14 / p5 8 / p6 9 / p7 自检 4 / p8 9；INFO 7） |
| C2-7（首轮唯一 RED） | **PASS**：`done_at_cancel=10 state_after=cancelled done_after=12/120 stopped=True`（`core/store.py::_retokenize_run` 三处检查改 `job._cancel or entry.cancel`，命中置 `cancelled`）；新增单测 `tests/test_b7_tokenizer_branch.py::test_c2_entry_cancel_stops_job_at_next_chunk_boundary` / `::test_c2_close_cancels_running_job_and_store_resumes`（O3 close 先 `job.cancel()+wait(5)`）均绿 |
| `pytest tests -q` | **629 passed / 1 failed**：失败项为已知 Windows loopback flake `tests/test_service_skeleton.py::test_auth_unknown_method_bad_request_and_body_limit`，按先例隔离复跑 **3/3 passed**（`b7_i1_r1_flake_rerun3.log`），非回归 |
| `tools/b7_golden_gate.py` | **B7 GOLDEN GATE PASSED**（金标 31 + 探针 57；A7 冻结语料中位 **84.298ms** 样本 `[83.29, 85.516, 99.737, 82.817, 84.298]`；120-term 长 query 中位 **1.061ms**） |
| `tools/release_gate.py` | **GATE PASSED**（prewarm_1x 358.6ms、warm p95 680.9ms、add max 92.78ms、heartbeat 54.1ms、lock_wait p95 7.47ms、prewarm_2x 954.2ms≤6600；`PASS golden_gate(--skip-probes) rc=0`） |
| D1 / O1 / O2 文案 | README 双语第二张 env 表旧行改为默认 `bigram` 口径；NOTES §7.2 与报告体积改干净树口径（7.70MB / 8.31MB，注明 8.94/9.60 为含 `__pycache__` 的 du 读数）；NOTES 增 O2 说明（`PrepareOutcome.global_ready` 只断言 global 索引对象已发布，召回面以 `warm_ready`/`deadline_hit` 为准） |
| 测试日期窗口修复 | `tests/test_obs_v2.py`/`tests/test_obs_v3.py` 把硬编码 `"2026-01-01".."2026-12-31"` 改 `"2020-01-01"..今天(UTC)`（3 处，纯测试窗口；已核 diff 无其它断言变化，属既有计时炸弹修复） |
| 剩余观察（非阻断） | O2 未改 `PrepareOutcome.global_ready` 语义（已文档化）；A7 单样本本次 99.737ms、中位 84.298ms（门按中位，余量 ~16%） |

**R1 复验原样命令**

```bash
cd D:/hermes-workspace/wt-verify-issue1-r1
python3 tests/acceptance/b7_issue1/run_all.py          # 87 PASS / 0 FAIL
python3 -m pytest tests -q                             # 629 passed (+已知 loopback flake 隔离 3/3)
python3 tools/b7_golden_gate.py                        # PASSED（31 + 57；A7 中位 84.298ms）
python3 tools/release_gate.py                          # GATE PASSED（含 golden_gate --skip-probes）
```
