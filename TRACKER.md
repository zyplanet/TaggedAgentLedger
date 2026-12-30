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
| B7-M0 | batch7 合同与基线 | @designer / @orchestrator | #1 剩余项（M1b 首查 ≤7.5s + jieba）书面合同落库；#3/#4 按冻结 §7 复核接口无歧义 | 🟨 | — |
| B7-M1 | #3 Rust 内核 + #4 bit-exact 金标准 | @dev（实现）/ @verifier（金标准与独立验收） | `_expand` 去 O(vocab) 且 2× 过门；crate `native/ledger-core-rs` + abi3 制品 `vendor/ledger_core_rs/`；装配/回退/熔断与 `impl` 列落地；#4 七条语义 UT + tie 边界层级 + CI 金标准全绿；5000 行建索引 <100ms、120+ terms <5ms（rust 样本） | ⬜ | — |
| B7-M2 | #1 主张二 jieba + M1b 首查 ≤7.5s | @dev（实现）/ @verifier（独立验收） | 满足 batch6 §6 必要条件（默认 bigram、显式 env 切换可中止可回滚、预算门、许可/校验和、双分支与 coverage 重钉）；M1b 多轮重启采样首查 <7500ms、`warm_ready=1`、`deadline_hit=0` | ⬜ | — |
| B7-M3 | 合并 dev→main、部署与关闭 #1/#3/#4 | @orchestrator / @verifier / 用户（重启门） | verifier verdict=pass；合 dev 再合 main 并 push；live 文件 sha256 对齐 + gateway 重启（用户执行命令）后证据齐；3 个 issue 评论并 close，`gh issue list --state open` 为空 | ⬜ | — |

## 2. 任务卡

| id | owner | reviewer | 依赖 | inScope | outOfScope | 交付物与 acceptance | verify | 状态 |
|---|---|---|---|---|---|---|---|---|
| T7-CONTRACT | @designer | @orchestrator | 无 | 写 batch7 合同（建议 `docs/batch7_issue1_contract.md` 或 `issues/batch7_issue1.md` 并 git 跟踪），把 batch6 §6 jieba 4 条必要条件与 M1b ticket 出口门落成可执行断言；核对 §7 Rust 接口（`build_index`/`search` 形状、`_expand` tie-break、impl 透传字段） | 不改产品代码；不推翻已冻结 §7 | 合同 commit + 逐条可断言 acceptance | 合同评审 | 🟨 已派 |
| T7-RUST | @dev | @verifier | 无（§7 已冻结；接口歧义由 designer 补遗） | worktree `D:/hermes-workspace/wt-b7-rust` 分支 `feat/b7-rust-kernel`：`native/ledger-core-rs/`、maturin `abi3-py311` 构建脚本 `tools/build_rust.py`、制品 `vendor/ledger_core_rs/`、`core/_backend.py` 装配/熔断、`impl` additive 列与透传、`SearchResult`/`TieredResult.impl`、health/report impl 分布、NOTICE 许可、消除 `_expand` O(vocab)（长度分桶/首字符索引等保序候选索引，tie-break 与 Python 完全一致） | 不改 `vendor/brain4agent/*`；不改 `phase_json` 冻结键集；不重启 gateway；不碰真实库 | commit + 改动清单 + 自测报告；pytest 全绿、release_gate 过、5000 行建索引 <100ms、120+ terms <5ms、`_expand` 2× 不退化 | `pytest tests -q`；`python tools/release_gate.py`；`python tools/build_rust.py`；性能探针 | 🟨 已派 |
| T7-GOLD | @verifier | @orchestrator | 无（先按 Python B4A 现状与 §7 写 RED/金标准；Rust 就绪后双跑） | worktree `D:/hermes-workspace/wt-b7-golden` 分支 `test/b7-golden`：#4 金标准 fixture（自包含 corpus，覆盖 bigram + jieba、phrase/proximity/fuzzy/tie；tie 排序确定）、七条语义细点逐条 UT、tie 边界两层断言（不满足先验必须显式标注，禁止静默降级）、#3 `impl` 列值域/回退/熔断独立验收探针 | 不改产品实现代码；不删既有失败断言 | commit + 探针/测试路径 + RED→绿复现记录 + 独立验收报告 | 独立探针脚本 + pytest 指定用例 | 🟨 已派 |

## 3. 阻塞与待用户确认项

- 当前无开工阻塞。最终生效需要一次 gateway 重启：到 B7-M3 时 @orchestrator 提供准确重启命令交**用户**执行（团队不自行重启），拿到重启后 pid/StartTime 与首查样本后再关闭 issue。
- `issues/` 下历史文件在本会话开始前即处于 untracked 状态（含 batch6 合同）；成员只 `git add` 自己本任务新建/修改的具体文件，禁止 `git add issues/` 一把梭夹带他人文件。batch6 §6/§7 原文已在 git 历史外落盘，T7-CONTRACT 引用时将相关裁定吸收进已跟踪的 batch7 合同。

## 4. 下一步

1. @designer：完成 T7-CONTRACT（commit hash + 路径）。
2. @dev：在 `wt-b7-rust` 开工 T7-RUST（先跑通 spike 对标与 `_expand` 索引化，再入仓装配与制品）；同轮交 commit + 报告。
3. @verifier：在 `wt-b7-golden` 先落 #4 金标准与 #3 独立验收探针（Rust 未就绪时 Python 自一致性/tie 先验部分先绿，跨实现用例先 RED 并记录）；T7-RUST 交付后独立复验。
4. T7-RUST 合入 dev 后，@dev 接 T7-ISSUE1（按 T7-CONTRACT 实现 jieba 显式切换 + M1b 修复），@verifier 并行更新对应验收脚本。

## 5. 已裁决事项

- #裁决-1（沿用 batch6 §6/§7）：#1 关闭必须同时满足主张二 jieba（按必要条件，默认 bigram 显式切换）与 M1b（首查 <7500ms、warm_ready=1、deadline_hit=0，多轮重启采样）；不再把 jieba “vendor 即自动切”作为实现方式。
- #裁决-2（沿用 batch6 §7）：#3/#4 合并交付；crate `native/ledger-core-rs`，制品 `vendor/ledger_core_rs/`（abi3-py311），分词留 Python，`impl` 走 `recall_event` additive 列（值域 `''|python|rust|fallback-import|fallback-abi|fallback-error`），不用 `phase_json`；fallback 连续 3 次异常熔断且不得改变结果。

## 6. 变更记录（append-only）

- 2026-12-30 @orchestrator：接手 TAL 清 issue 目标（open = #1/#3/#4；#2/#5 已在 `main@fa290c9` 关闭）。确认 main=origin/main=`fa290c9`、dev=origin/dev=`766b620`（main 仅多 merge commit）。建 TRACKER、原始 issue 快照与 worktree，派出 T7-CONTRACT / T7-RUST / T7-GOLD。
