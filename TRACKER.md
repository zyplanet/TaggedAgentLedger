# TRACKER — TaggedAgentLedger (TAL)

> 本文件是项目**唯一实时进度源**（2026-12-30 由 @orchestrator 重建；历史里程碑见 `D:\hermes-workspace\tal-design\HANDOVER.md` 与 GitHub issue 评论，不双头维护）。

## 0. 硬约束、红线与背景手册

- 仓库：`D:\hermes-workspace\hermes-memory`，remote `git@github.com:zyplanet/TaggedAgentLedger.git`。
- 分支纪律：`feat/*` 从 `dev` 切 → 合 `dev` → 再合 `main` 并 push；`master` 是内部历史，**不动不推**；不强推、不删分支、不 rebase 共享分支；遇冲突交回 @dev。
- 背景手册：`D:\hermes-workspace\tal-design\HANDOVER.md`（旧 §0–§4 设计约束）、`NOTES.md`、`issues/batch6_t6_issue1.md`（§6 jieba 裁定、§7 Rust/#4 冻结契约）、`issues/2026-12-29_m1b-cold-start-prewarm-budget.md`（M1b 归因与出口门）。
- 技术红线：零 LLM、运行期零网络；vendored B4A（`vendor/brain4agent/*`）代码不改（SHA 与快照一致，B4A 许可 NOTICE 保留）；`core` 不 import hermes/网络。
- 数据与部署红线：测试只用临时目录或现网库**只读副本**，绝不改真实 `ledger.db`、真实 profile 配置/`state.db`；**gateway/宿主重启一律不自行执行（含变相重启）**，需要重启时把准确命令交给用户执行。
- 测试解释器：
  - 全量 pytest：`python3`（Python 3.14.9，带 pytest 9.0.2 与系统 jieba）——注意涉及 bigram 默认路径的测试/基准必须显式固定分支或核对环境，避免系统 jieba 污染。
  - 生产同构基准/探针：Hermes 网关 venv `C:/Users/diphda/AppData/Local/hermes/installs/c748b332f02f432e/environments/919bb8ca9951488ba6600f438ed55ffc/venv/Scripts/python.exe`（无 pytest、无 jieba、bigram，跑独立探针脚本）。
- 原始输入快照：`docs/incoming/2026-12-30/issue-{1,3,4}.md`、`docs/incoming/2026-12-31/issue-{6,7,8}.md`（含 #7/#8 勘误评论）。

## 1. 里程碑表

| # | 里程碑 | owner | 退出标准 | 状态 | commit + 证据 |
|---|---|---|---|---|---|
| B7-M0 | batch7 合同与基线 | @designer / @orchestrator | #1 剩余项（M1b 首查 ≤7.5s + jieba）书面合同落库；#3/#4 按冻结 §7 复核接口无歧义 | ✅ | `dev@334b5be` `issues/batch7_issue1.md`（含 A1–A8 补遗） |
| B7-M1 | #3 Rust 内核 + #4 bit-exact 金标准 | @dev（实现）/ @verifier（金标准与独立验收） | 全部达成：`_expand` O(1) 索引；crate + abi3 制品入 `SHA256SUMS`；A1–A8 全过；金标 31/31；A7-M 冻结语料 list 中位 86.246ms（<100）、长 query 1.134ms | ✅ | `dev@d0b7de3`、`main@041eeb6`；verdict=PASS 报告 `docs/b7_rust_acceptance.md`（`test/b7-golden@1db036d`） |
| B7-M2 | #1 主张二 jieba + M1b 首查 ≤7.5s | @dev（实现）/ @verifier（独立验收） | 满足合同 B1–B4/C1–C6/D 残余项（默认 bigram、显式切换可中止可回滚、Rust/Python 分档预算门、许可/校验和、coverage 基线重跑且不动 `min_coverage`）；M1b ≥3 轮重启 3/3 全过 | 🟨 代码已交（`86f2f11`/`1fb01da`），探针小修+正式验收中 | — |
| B7-M3 | 合并 dev→main、部署与关闭 #1/#3/#4 | @orchestrator / @verifier / 用户（重启门） | verifier verdict=pass；合 dev 再合 main 并 push；live 文件 sha256 对齐 + gateway 重启（用户执行命令）后证据齐；issue 评论并 close | 🟨 T7-ISSUE1 R1 修复中 | `dev@d0b7de3`/`main@041eeb6` 已含 #3/#4 |
| B8-M1 | #6 service transport 准入与工具路由修复 | @designer（合同）/ @dev（实现）/ @verifier（验收） | `is_available()` 未 initialize 时只查配置（service.json 可读且 port 有效）并给非空 reason；`get_tool_schemas()` 未 initialize 返回静态完整 schema 且宿主注册路由可命中；`initialize` 失败降级不抛；模拟宿主顺序（is_available→add_provider→initialize_for_agent）测试全绿 | 🟨 合同先行，可与 B7 复验并行开发 | 分支 `feat/issue6-service` / worktree `wt-b8-service` |
| B8-M2 | #7 install 保留 target 增补 + #8 prewarm LRU 收敛 | @designer（合同）/ @dev（实现）/ @verifier（验收） | install 对 target 多出 repo 清单的文件/目录（忽略 `__pycache__` 等缓存）保留并打印清单（或合同选定拒绝口径），`--allow-real` 同样生效、真实 home 未授权守卫不变；LRU 淘汰同步清 `warm_scope_keys`，cap 后 `len(warm_scope_keys)<=cap`、worker `missing` 可达空、45 scope/cap16 基准达标 | 🟨 合同与 RED 可先行；实现须等 B7 T7-ISSUE1 合入 `dev`（#8 改 `core/store.py`、#7 依赖 C1/C3） | worktree `wt-b8-tests` 分支 `test/b8-issues`（测试） |

## 2. 任务卡

| id | owner | reviewer | 依赖 | inScope | outOfScope | 交付物与 acceptance | verify | 状态 |
|---|---|---|---|---|---|---|---|---|
| T7-CONTRACT | @designer | @orchestrator | 无 | batch7 合同 `issues/batch7_issue1.md`（A1–A8 接口补遗、B1–B4 M1b、C1–C6 jieba） | — | `334b5be` 已核单文件 | 已落库 | ✅ |
| T7-RUST | @dev | @verifier | — | #3 Rust 内核 + A1–A8 | — | `4199124` 已合入 `dev`/`main`；verdict=PASS（含 M1 CRLF minor 与 A7-① store str 残余，均转 T7-ISSUE1） | `docs/b7_rust_acceptance.md` | ✅ |
| T7-GOLD | @verifier | @orchestrator | — | #4 金标/语义/tie/探针与正式验收 | — | `test/b7-golden@1db036d`（含验收报告与 `efc3997` 断言修正） | `docs/b7_rust_acceptance.md` | ✅ |
| T7-ISSUE1 | @dev | @verifier | R1 修复（本地已有未提交 store/README 改动与 merge `33258de`） | 完成并提交本地 C2-7/D1/O1/O3 改动，push 新 sha | — | 本地 `core/store.py`(+24/-?) 与 README 修改尚未提交 | `pytest tests/test_b7_tokenizer_branch.py`；merge `b416446` 后 `run_all.py` 87/0 | 🟨 催提交闭环 |
| T8-CONTRACT | @designer | @orchestrator | 无（只读核对 `origin/dev` 与 `feat/b7-issue1@1fb01da` 差异） | 新文件 `issues/batch8_issue6_7_8_contract.md`（git 跟踪）写 #6/#7/#8 可断言合同：#6 `is_available` 配置判据/`_reason` 取值（含 `unavailable_reason` 非空边界）/静态 `get_tool_schemas` 来源（复用 `adapter/provider.py` 静态定义避免两份漂移，或服务端 `tool_schemas` 校准）/`_load_info` 缓存与 `initialize` 降级；#7 差集范围（覆盖整个 target 目录与 `COPY_DIRS+COPY_FILES+plugin/ledger` 源清单，排除 `__pycache__`/`*.pyc`/`*.pyo` 与内部清单文件）、裁定「保留并打印清单」vs「拒绝」，旧 target 已删上游文件是否会被误保留问题（可用 `.tal-install-manifest.json` 记录上次已装清单区分真本地增补，首装无 manifest 的回退规则写死）；#8 核对 `self._warm_scope_keys`（L3944 property 别名）与 `entry.warm_scope_keys` 为同一集，`_publish_scope_state` 淘汰清集 + 检查 L2204/2218/2274/2342/2404/2442 全部 `warm_scope_keys` 读写点，锁序与 B1 空 scope/C2 job 协同 | 不改产品代码；不碰 `TRACKER.md` | 合同 commit hash + 路径（吸收 #7 评论勘误：非生产已删；#8 勘误：真实 session 快照 16/全库 19，非 34） | 合同评审 | 🟨 已派 |
| T8-GOLD | @verifier | @orchestrator | T8-CONTRACT 的 #6 部分（#7/#8 细节随合同落定补全） | 在 worktree `wt-b8-tests`（分支 `test/b8-issues`）写 RED 测试/探针，全部放新目录 `tests/acceptance/b8_issues/` + 报告 `docs/b8_acceptance.md`（不改产品代码、不改旧测试目录、`TRACKER.md`）：#6 模拟宿主顺序（未 initialize `is_available()==True`（service.json 正常时）→ `add_provider` 前 `get_tool_schemas()` 非空且工具名与初始化后一致 → 初始化后静态路由不变、调用降级不抛；缺 port/坏 json/无文件 → False 且 `unavailable_reason` 非空）；#7 隔离 home target 放本地增补（根下 `start-tal.cmd`、嵌套目录与文件）重装后仍在且清单打印（或按合同拒绝断言），缓存目录不计 extras，`--allow-real` 同保护，真实 home 未授权拒绝不变；#8 cap=2 注 3+ scope `len(warm_scope_keys)<=cap`、`_build_scope_index` 调用 O(1)、worker `missing` 可达空、45 scope/cap16 总 <1s/单次 <100ms | 只用隔离临时 home/DB 副本；绝不碰真实 profile/真实库/gateway | RED 探针 commit + 当前基线失败清单 | `python3 tests/acceptance/b8_issues/run_all.py`（支持 `B8_REPO_ROOT`） | 🟨 已派 |

## 3. 阻塞与待用户确认项

- 当前无开工阻塞。最终生效需要一次 gateway 重启：到 B7-M3 时 @orchestrator 提供准确重启命令交**用户**执行（团队不自行重启），拿到重启后 pid/StartTime 与首查样本后再关闭 issue。
- `issues/` 下历史文件在本会话开始前即处于 untracked 状态（含 batch6 合同）；成员只 `git add` 自己本任务新建/修改的具体文件，禁止 `git add issues/` 一把梭夹带他人文件。batch6 §6/§7 原文已在 git 历史外落盘，T7-CONTRACT 引用时将相关裁定吸收进已跟踪的 batch7 合同。

## 4. 下一步

1. **@dev 第一优先（收尾在途改动，勿丢未提交修改）**：在 `wt-b7-issue1` 核对当前未提交的 `core/store.py`（+24 行左右）与两个 README 改动是否完整（merge `33258de` 已做），在 `tests/test_b7_tokenizer_branch.py` 补上 `entry.cancel` 单测（注意提交前 `git status`/`git diff` 核查，不夹带其它文件），跑 C2-7 与 `run_all` 全绿后 commit + push 新 sha 并 `@verifier` 复验。
2. **@designer**：并行写 T8-CONTRACT（`issues/batch8_issue6_7_8_contract.md`），#6 部分优先成稿。
3. **@dev 第二优先（T7-ISSUE1 已 push 后、等复验期间做 #6）**：在 `D:\hermes-workspace\wt-b8-service`（分支 `feat/issue6-service`）按 T8-CONTRACT #6 实现（与 `feat/b7-issue1` 文件面零重叠：`adapter/service_provider.py` 等），merge `test/b8-issues` 探针自测后 push 交 verifier；随后再按顺序接 #7（待 T7-ISSUE1 合 dev 后切分支）与 #8（同样基于含 T7-ISSUE1 的最新 dev 切 `feat/issue8-lru`）。
4. **@verifier**：① 收到 R1 新 sha 后优先复验 T7-ISSUE1（C2-7 + run_all 87/0 + 关键回归）并更新 verdict 报告；② 间隙在 `wt-b8-tests`（`test/b8-issues`）完成 T8-GOLD RED 探针。
5. T7-ISSUE1 复验 PASS 后 @orchestrator 立即合 `feat/b7-issue1` + 最新 `test/b7-issue1` 进 `dev`→`main` 并推远端（#8 与 #7 实现分支据此切出），统一安排部署与重启门关闭全部已达标 issue；#6/#7/#8 过验后同样并入 main、同一次部署生效（避免多次重启 gateway）。

## 5. 已裁决事项

- #裁决-1（沿用 batch6 §6）：#1 关闭必须同时满足主张二 jieba（按必要条件，默认 bigram 显式切换）与 M1b（合同 B4：≥3 轮独立重启、每轮首条非短路召回 `duration_ms<7500` 且 `warm_ready=1` 且 `deadline_hit=0`，3/3 全过）。
- #裁决-2（沿用 batch6 §7）：#3/#4 合并交付；crate `native/ledger-core-rs`，制品 `vendor/ledger_core_rs/`（abi3-py311），分词留 Python，`impl` 走 `recall_event` additive 列（值域 `''|python|rust|fallback-import|fallback-abi|fallback-error`），不用 `phase_json`；fallback 连续 3 次异常熔断且不得改变结果。
- #裁决-3（追认 designer `334b5be` A1–A8 裁定，与旧记录冲突处以合同 A 段为准）：① 探测失败原因写事件 `impl`（`fallback-import`/`fallback-abi`），熔断后事件记 `fallback-error`，`python` 仅留纯 Python 路径；② `normalize_impl` 在 `build_event`/`to_row`/`insert_event` 同校验，越界落 `''`（不加 DB CHECK）；③ 多未知词 `_expand` 两实现统一首现序，仅 ≤1 未知词保 bit-exact，多未知词断言每词选中词/扩展集/id 序相同 + `rtol≤1e-12`；④ vendor 顺序钉死为 `q_pairs` → `q_distinct` → `_expand`（`tokenize.py:1082-1105`，扩展词不进 pairs/distinct），纠正 issue 字面歧义；⑤ A7 `<100ms` 门限不降，语料冻结为 `perf_corpus.py`（5000 行 / 1.9M±2% tokens / distinct 110k±10%），165k 词表只作 `STRESS-INFO`；⑥ A8 制品入仓 + `SHA256SUMS` + `.gitignore` 不忽略 `vendor/**/*.pyd|*.so`。
- #裁决-4（TRACKER 单写者）：`TRACKER.md` 由 @orchestrator 独占维护；dev/verifier/designer 均不提交对 `TRACKER.md` 的修改，避免跨分支合并冲突。
- #裁决-5（追认 designer `d4def82`/`4fe11e1` A7-M/A7 续做/A8 补遗）：① A7 `<100ms` 门不变，采用 **A7-M 测量协议**——只看 `impl='rust'` 臂，每臂独立子进程、现场生成冻结语料、1 次 warmup + ≥5 次计时取中位（同进程先跑 python 臂造成的 253ms 属 heap/GC 污染只作 INFO）；② A7 续做两项都做：store 直传 `memories.tokens` 原串 + 词表合并哈希分区并行，做完仍 ≥100ms 才带拆段数回 designer 裁定，禁止自行改门限/语料；③ A8 sha256 唯一权威改为随制品同 commit 更新的 `vendor/ledger_core_rs/SHA256SUMS`（旧 pin 值作废）。（注：str 入口是否进判门由 #裁决-6 精确化。）
- #裁决-6（追认 designer A7 补充口径）：① A7 `<100ms` **判门入口固定为 list**（p3 现状 5+1 样本），str 入口是生产 store 优化、**不进判门**（只作 INFO 与等价性断言）；② str 入口切分与 Python `str.split()` 语义一致（覆盖 ASCII 空白全集 space/`\t`/`\n`/`\r`/`\v`/`\f`，实现并通过 verifier 双入口逐位验证），list 入口仍拒含空白 token；测试含混用空白 str 与 list 的 df+全 query 排名逐位等价断言；③ p3 python 臂模拟无制品记 `fallback-import` 与 A4 一致，非缺陷。
- #裁决-7（2026-12-30 收口）：① 追认 designer `29f7992` A1/A4 裁定——`build_index` 不向调用方抛异常，`token_blob` 的 `ValueError` 在 `_backend` 边界内捕获并走 `fallback-error`；A7 门判 PASS（`4199124` list 中位 87.07ms，verifier 独立复测 86.246ms）。② A7-① store 原串直传、M1 `SHA256SUMS` 改 LF（`build_rust.py` 用 `write_bytes`/`newline="\n"`，不必重编译 pyd）并入 T7-ISSUE1。③ #4「发布流程常驻」落点定为 `tools/release_gate.py` 硬门调用 `[sys.executable, tools/b7_golden_gate.py, --skip-probes]`（已确认无递归；完整 `b7_golden_gate.py` 含性能探针作为发布前独立命令在文档并列说明），同时在 `README`/`NOTES` 写明发布须跑完整 `b7_golden_gate.py`。

## 6. 变更记录（append-only）

- 2026-12-30 @orchestrator：接手 TAL 清 issue 目标（open = #1/#3/#4；#2/#5 已在 `main@fa290c9` 关闭）。确认 main=origin/main=`fa290c9`、dev=origin/dev=`766b620`（main 仅多 merge commit）。建 TRACKER、原始 issue 快照与 worktree，派出 T7-CONTRACT / T7-RUST / T7-GOLD。
- 2026-12-30 @orchestrator：T7-CONTRACT 完成（`dev@334b5be`，核 `issues/batch7_issue1.md` 单文件）；T7-GOLD 首版交付（`test/b7-golden@6f91833`，14 文件仅测试/夹具/探针/报告），preview 在 dev WIP `45eda56` 上金标 28/28 绿，但 A7 `<100ms` 未达（自测 ~140ms / 165k 词表 520.8ms），B7-M1 保持 🟨；派出 T7-RUST 续做与 T7-GOLD 探针更新，新增 #裁决-3/#裁决-4。
- 2026-12-30 @orchestrator：核对 `dev@4fe11e1`（A7-M/A8 补遗仅合同文件）、`test/b7-golden@7727b21`（探针/冻结语料更新）、`feat/b7-rust-kernel@60ea9ce`；A7 隔离子进程中位实测 112.8–114.1ms 未达 `<100ms`，且 str 入口 2 条 RED。派 @dev 合测试后落地 A7 续做①②；派 @verifier 并行在 `test/b7-issue1`（worktree `wt-b7-golden-i1`）预备 #1 剩余项验收探针；新增 #裁决-5。
- 2026-12-30 @orchestrator：核 `test/b7-golden@c35990c`（混用空白等价 + list-only 判门，仅测试/报告）与 `test/b7-issue1@cfefa0e`（10 文件均在授权目录，B7-M2 探针就绪 ✅）。查 `wt-b7-rust` 仍在 `60ea9ce` 且无未提交改动，立即派 @dev 开工 A7 续做①②；新增 #裁决-6。
- 2026-12-30 @orchestrator：T7-RUST `4199124` + `test/b7-golden@1db036d` 正式验收 **PASS**（冻结语料 list 中位 86.246ms）。干净合并 `feat/b7-rust-kernel` 与 `test/b7-golden` 入 `dev`，合并树与 verifier 验收树 `f091074` **diff 为空**；推 `dev@d0b7de3`、`main@041eeb6`。建 `wt-b7-issue1`/`feat/b7-issue1` 并派 T7-ISSUE1，新增 #裁决-7。
- 2026-12-30 @orchestrator：T7-ISSUE1 交付 `86f2f11`/`1fb01da`（已合 `test/b7-issue1@2b2f8fd`，相对探针 commit 对独占测试目录零改动）。开发方自测 pytest 628 passed、两 gate PASS；p5（`_warm_arm` 少参）与 p6（staging 未 mkdir）为探针缺陷，转验收方修正并做独立正式验收。
- 2026-12-30 @orchestrator：T7-ISSUE1 首轮正式验收（`test/b7-issue1@b416446`）verdict=FAIL，唯一阻断 RED 为 **C2-7**（`entry.cancel` 未使 `RetokenizeJob` 在块边界停止，实测继续跑完 120/120 `state=done`）；其余 86 探针断言、628 pytest、两 gate 全 PASS。派开发方修复回路 R1（并处理 D1/O1/O3，O2 写文档）。
- 2026-12-31 @orchestrator：用户告知新增 issue。核实远端 open = **#1 #3 #4 #6 #7 #8**：新 #6（`LEDGER_TRANSPORT=service` 下 `is_available` 依赖 `initialize` + 注册时静态 schema 为空致路由缺失）、#7（`install.py` rmtree 无差别删 target 侧 repo 不 ship 增补；注意 T7-ISSUE1 已解决 jieba vendor 与 `tokenizer_branch` 列，剩余为集合保留/install 差集模型）、#8（LRU 淘汰不清 `warm_scope_keys` 致 prewarm 不收敛；`self._warm_scope_keys` L3944 为 `entry.warm_scope_keys` property 别名）。保存原文+勘误评论到 `docs/incoming/2026-12-31/`，建 `wt-b8-service`/`wt-b8-tests` worktree，排期：#6 可与 R1 复验并行，#7/#8 实现排在 T7-ISSUE1 合 dev 后。发现开发方 R1 本地有未提交改动，催闭环提交。
