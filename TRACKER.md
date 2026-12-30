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
- 原始输入快照：`docs/incoming/2026-12-30/issue-{1,3,4}.md`。

## 1. 里程碑表

| # | 里程碑 | owner | 退出标准 | 状态 | commit + 证据 |
|---|---|---|---|---|---|
| B7-M0 | batch7 合同与基线 | @designer / @orchestrator | #1 剩余项（M1b 首查 ≤7.5s + jieba）书面合同落库；#3/#4 按冻结 §7 复核接口无歧义 | ✅ | `dev@334b5be` `issues/batch7_issue1.md`（含 A1–A8 补遗） |
| B7-M1 | #3 Rust 内核 + #4 bit-exact 金标准 | @dev（实现）/ @verifier（金标准与独立验收） | `_expand` 去 O(vocab) 且 2× 过门；crate `native/ledger-core-rs` + abi3 制品 `vendor/ledger_core_rs/`；装配/回退/熔断与 `impl` 列落地；#4 七条语义 UT + tie 边界层级 + CI 金标准全绿；5000 行建索引 <100ms（冻结 perf 语料）、120+ terms <5ms（rust 样本） | 🟨 | WIP `45eda56`（金标 preview 28/28 绿；perf 未达，见 §2） |
| B7-M2 | #1 主张二 jieba + M1b 首查 ≤7.5s | @dev（实现）/ @verifier（独立验收） | 满足合同 B1–B4/C1–C6（默认 bigram、显式 env 切换可中止可回滚、Rust/Python 分档预算门、许可/校验和、双分支 coverage 基线重跑且本批不动 `min_coverage`）；M1b ≥3 轮独立重启首条非短路召回 `duration_ms<7500`、`warm_ready=1`、`deadline_hit=0` 全过 | 🟨 探针就绪（`test/b7-issue1@cfefa0e`），待实现 | — |
| B7-M3 | 合并 dev→main、部署与关闭 #1/#3/#4 | @orchestrator / @verifier / 用户（重启门） | verifier verdict=pass；合 dev 再合 main 并 push；live 文件 sha256 对齐 + gateway 重启（用户执行命令）后证据齐；3 个 issue 评论并 close，`gh issue list --state open` 为空 | ⬜ | — |

## 2. 任务卡

| id | owner | reviewer | 依赖 | inScope | outOfScope | 交付物与 acceptance | verify | 状态 |
|---|---|---|---|---|---|---|---|---|
| T7-CONTRACT | @designer | @orchestrator | 无 | batch7 合同 `issues/batch7_issue1.md`（A1–A8 接口补遗、B1–B4 M1b、C1–C6 jieba） | — | `334b5be` 已核单文件 | 已落库 | ✅ |
| T7-RUST | @dev | @verifier | `test/b7-golden@c35990c`、合同 `dev`（含 A7-M 补遗） | worktree `wt-b7-rust`（`feat/b7-rust-kernel`）：merge `origin/dev` + `origin/test/b7-golden`（head `c35990c`）；落地 A7 续做① `build_index` 接受 `str` 原串（kernel 按 **ASCII 空白全集** space/`\t`/`\n`/`\r`/`\v`/`\f` 切分、与 `str.split()` 等价、Python 只 encode 不 join，list 入口仍拒空白 token）+ store 直传 `memories.tokens` 原串 + ②词表合并哈希分区并行；重编译后同 commit 更新制品 + `SHA256SUMS` | **不改** `tests/golden/`、`tests/acceptance/b7_impl/`、`TRACKER.md` | `60ea9ce`：p1 22P/0F、p2 27P/0F；缺口：str 入口及混用空白等价 RED + A7 冻结语料 list 入口隔离子进程中位 112.8–114.1ms（目标 <100ms） | **判门只认冻结语料 list 入口**（str 仅 INFO/等价性）；A7-M 1 warmup+5 计时中位；`b7_golden_gate.py`、`run_all.py`、`pytest tests -q`、`release_gate.py` | 🟨 待开工①② |
| T7-GOLD | @verifier | @orchestrator | — | `test/b7-golden@c35990c` 探针就绪；待 @dev 最终 sha 后在独立 detach worktree（合 `test/b7-golden` 最新 head）出正式 verdict（写明判门入口=list、str 仅 INFO）+ 报告 | 不改产品实现；不在 `wt-b7-rust` 内跑验收；不改 `TRACKER.md` | `c35990c` 已补混用 ASCII 空白等价断言与 list-only 判门说明 | 同左 | 🟨 待 dev 最终 sha |
| T7-ISSUE1-PREP | @verifier | @orchestrator | 合同 B1–B4/C1–C6 | worktree `wt-b7-golden-i1`（`test/b7-issue1`） | — | **`cfefa0e` 已交付并核范围**（10 文件均在 `tests/acceptance/b7_issue1/` + `docs/b7_issue1_acceptance.md`；B4 含离线只读 `p7_b4_post_restart_check.py`） | `python3 tests/acceptance/b7_issue1/run_all.py`（支持 `B7_REPO_ROOT`） | ✅ |

## 3. 阻塞与待用户确认项

- 当前无开工阻塞。最终生效需要一次 gateway 重启：到 B7-M3 时 @orchestrator 提供准确重启命令交**用户**执行（团队不自行重启），拿到重启后 pid/StartTime 与首查样本后再关闭 issue。
- `issues/` 下历史文件在本会话开始前即处于 untracked 状态（含 batch6 合同）；成员只 `git add` 自己本任务新建/修改的具体文件，禁止 `git add issues/` 一把梭夹带他人文件。batch6 §6/§7 原文已在 git 历史外落盘，T7-CONTRACT 引用时将相关裁定吸收进已跟踪的 batch7 合同。

## 4. 下一步

1. @dev：在 `wt-b7-rust` 干净边界执行 `git fetch origin && git merge origin/dev && git merge origin/test/b7-golden`（确保合入 head `c35990c` 而非旧 `7727b21`）；实现 A7 续做① str 入口（ASCII 空白全集）+ store str 路径 + ② 词表合并哈希分区并行，同 commit 更新制品与 `SHA256SUMS`；交付冻结语料 **list 入口** 5+1 原始样本并 @verifier 给最终 sha。
2. 验收方在收到 @dev 的 T7-RUST 最终 sha 后，优先在独立 worktree 对 T7-RUST 做正式验收（`test/b7-issue1` 探针已就绪于 `cfefa0e`，无需再重复预备）。
3. B7-M1 验收通过合入 `dev` 后，@dev 从最新 `dev` 切 `feat/b7-issue1`（worktree `wt-b7-issue1`）做 T7-ISSUE1（B 段 M1b 一个 commit + C 段 jieba 一个 commit），@verifier 用 `test/b7-issue1` 探针做独立验收。

## 5. 已裁决事项

- #裁决-1（沿用 batch6 §6）：#1 关闭必须同时满足主张二 jieba（按必要条件，默认 bigram 显式切换）与 M1b（合同 B4：≥3 轮独立重启、每轮首条非短路召回 `duration_ms<7500` 且 `warm_ready=1` 且 `deadline_hit=0`，3/3 全过）。
- #裁决-2（沿用 batch6 §7）：#3/#4 合并交付；crate `native/ledger-core-rs`，制品 `vendor/ledger_core_rs/`（abi3-py311），分词留 Python，`impl` 走 `recall_event` additive 列（值域 `''|python|rust|fallback-import|fallback-abi|fallback-error`），不用 `phase_json`；fallback 连续 3 次异常熔断且不得改变结果。
- #裁决-3（追认 designer `334b5be` A1–A8 裁定，与旧记录冲突处以合同 A 段为准）：① 探测失败原因写事件 `impl`（`fallback-import`/`fallback-abi`），熔断后事件记 `fallback-error`，`python` 仅留纯 Python 路径；② `normalize_impl` 在 `build_event`/`to_row`/`insert_event` 同校验，越界落 `''`（不加 DB CHECK）；③ 多未知词 `_expand` 两实现统一首现序，仅 ≤1 未知词保 bit-exact，多未知词断言每词选中词/扩展集/id 序相同 + `rtol≤1e-12`；④ vendor 顺序钉死为 `q_pairs` → `q_distinct` → `_expand`（`tokenize.py:1082-1105`，扩展词不进 pairs/distinct），纠正 issue 字面歧义；⑤ A7 `<100ms` 门限不降，语料冻结为 `perf_corpus.py`（5000 行 / 1.9M±2% tokens / distinct 110k±10%），165k 词表只作 `STRESS-INFO`；⑥ A8 制品入仓 + `SHA256SUMS` + `.gitignore` 不忽略 `vendor/**/*.pyd|*.so`。
- #裁决-4（TRACKER 单写者）：`TRACKER.md` 由 @orchestrator 独占维护；dev/verifier/designer 均不提交对 `TRACKER.md` 的修改，避免跨分支合并冲突。
- #裁决-5（追认 designer `d4def82`/`4fe11e1` A7-M/A7 续做/A8 补遗）：① A7 `<100ms` 门不变，采用 **A7-M 测量协议**——只看 `impl='rust'` 臂，每臂独立子进程、现场生成冻结语料、1 次 warmup + ≥5 次计时取中位（同进程先跑 python 臂造成的 253ms 属 heap/GC 污染只作 INFO）；② A7 续做两项都做：store 直传 `memories.tokens` 原串 + 词表合并哈希分区并行，做完仍 ≥100ms 才带拆段数回 designer 裁定，禁止自行改门限/语料；③ A8 sha256 唯一权威改为随制品同 commit 更新的 `vendor/ledger_core_rs/SHA256SUMS`（旧 pin 值作废）。（注：str 入口是否进判门由 #裁决-6 精确化。）
- #裁决-6（追认 designer A7 补充口径）：① A7 `<100ms` **判门入口固定为 list**（p3 现状 5+1 样本），str 入口是生产 store 优化、**不进判门**（只作 INFO 与等价性断言）；② kernel 对 str 入口按 **ASCII 空白全集**（空格/`\t`/`\n`/`\r`/`\v`/`\f`）切分，list 入口仍拒含空白 token；测试须含混用空白（`\t\n\r\v\f`）str 与 list 的 df+全 query 排名逐位等价断言（`test/b7-golden@c35990c` 已落）；③ p3 python 臂模拟无制品记 `fallback-import` 与 A4 一致，非缺陷。

## 6. 变更记录（append-only）

- 2026-12-30 @orchestrator：接手 TAL 清 issue 目标（open = #1/#3/#4；#2/#5 已在 `main@fa290c9` 关闭）。确认 main=origin/main=`fa290c9`、dev=origin/dev=`766b620`（main 仅多 merge commit）。建 TRACKER、原始 issue 快照与 worktree，派出 T7-CONTRACT / T7-RUST / T7-GOLD。
- 2026-12-30 @orchestrator：T7-CONTRACT 完成（`dev@334b5be`，核 `issues/batch7_issue1.md` 单文件）；T7-GOLD 首版交付（`test/b7-golden@6f91833`，14 文件仅测试/夹具/探针/报告），preview 在 dev WIP `45eda56` 上金标 28/28 绿，但 A7 `<100ms` 未达（自测 ~140ms / 165k 词表 520.8ms），B7-M1 保持 🟨；派出 T7-RUST 续做与 T7-GOLD 探针更新，新增 #裁决-3/#裁决-4。
- 2026-12-30 @orchestrator：核对 `dev@4fe11e1`（A7-M/A8 补遗仅合同文件）、`test/b7-golden@7727b21`（探针/冻结语料更新）、`feat/b7-rust-kernel@60ea9ce`；A7 隔离子进程中位实测 112.8–114.1ms 未达 `<100ms`，且 str 入口 2 条 RED。派 @dev 合测试后落地 A7 续做①②；派 @verifier 并行在 `test/b7-issue1`（worktree `wt-b7-golden-i1`）预备 #1 剩余项验收探针；新增 #裁决-5。
- 2026-12-30 @orchestrator：核 `test/b7-golden@c35990c`（混用空白等价 + list-only 判门，仅测试/报告）与 `test/b7-issue1@cfefa0e`（10 文件均在授权目录，B7-M2 探针就绪 ✅）。查 `wt-b7-rust` 仍在 `60ea9ce` 且无未提交改动，立即派 @dev 开工 A7 续做①②；新增 #裁决-6。
