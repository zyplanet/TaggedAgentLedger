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
| B7-M2 | #1 主张二 jieba + M1b 首查 ≤7.5s | @dev（实现）/ @verifier（独立验收） | B1–C6/D 代码 PASS；B4 按 §8.2 方案 A 3/3 达标（live 2752.117ms + cold 996.945/997.805ms） | ✅ | `main@ad112fc`；`docs/b8_acceptance.md` §6 |
| B7-M3 | 合并 dev→main、部署与关闭 #1/#3/#4（及 B8 合批） | @orchestrator / @dev / @verifier / 用户（重启门） | `dev`/`main` 合推；两 home 部署 sha 核对通过；用户重启 PID 34796 生效；B4/live 核对全过；#1/#3/#4/#6/#7/#8 全部评论关闭，`gh issue list --state open` = `[]` | ✅ | `main@ad112fc`（终态 TRACKER 随后同步）；2027-01-01T08:00Z 全闭 |
| B8-M1 | #6 service transport 准入与工具路由修复 | @designer（合同）/ @dev（实现）/ @verifier（验收） | 代码 PASS + 部署后 `hermes memory status` 两 home available 无空 reason、日志无异常；#6 CLOSED(COMPLETED) | ✅ | `main@ad112fc`；`docs/b8_acceptance.md` §4.1/§5/§6.6 |
| B8-M2 | #7 install 保留 target 增补 + #8 prewarm LRU 收敛 | @designer（合同）/ @dev（实现）/ @verifier（验收） | 代码与隔离探针 PASS，#7 本机 extras=0 已按 §8.3 口径如实写明；#7/#8 CLOSED(COMPLETED) | ✅ | `main@ad112fc`；`docs/b8_acceptance.md` §4.2/4.3/§5/§6 |
| OPS-SVC | 上线 TAL 服务化 + jieba（同时开启）并做**一组**前后指标对比 | @dev（部署/执行）/ @verifier（独立验收与复测）/ 用户（gateway 重启门） | ① 单组对比（当前 inproc+bigram vs 同时 service+jieba）同快照两臂跑完且证据可复现；② 生产独立 service 以 `LEDGER_TOKENIZER_BRANCH=jieba` 运行、启动持久化方案落地；③ 用户执行 gateway 重启后两 home `hermes memory status` available、健康端点与 obs 实测 `service` 生效且 `tokenizer_branch='jieba'`、`impl='rust'` 无 fallback、verifier verdict=PASS | 🟨 | 进行中 |

## 2. 任务卡

| id | owner | reviewer | 依赖 | inScope | outOfScope | 交付物与 acceptance | verify | 状态 |
|---|---|---|---|---|---|---|---|---|
| T7-CONTRACT | @designer | @orchestrator | 无 | batch7 合同 `issues/batch7_issue1.md`（A1–A8 接口补遗、B1–B4 M1b、C1–C6 jieba） | — | `334b5be` 已核单文件 | 已落库 | ✅ |
| T7-RUST | @dev | @verifier | — | #3 Rust 内核 + A1–A8 | — | `4199124` 已合入 `dev`/`main`；verdict=PASS（含 M1 CRLF minor 与 A7-① store str 残余，均转 T7-ISSUE1） | `docs/b7_rust_acceptance.md` | ✅ |
| T7-GOLD | @verifier | @orchestrator | — | #4 金标/语义/tie/探针与正式验收 | — | `test/b7-golden@1db036d`（含验收报告与 `efc3997` 断言修正） | `docs/b7_rust_acceptance.md` | ✅ |
| T7-ISSUE1 | @dev | @verifier | — | #1 M1b + jieba + C2-7 R1 | — | R1 `516ac62` verifier verdict=PASS（`test/b7-issue1@93c3156`，报告 `docs/b7_issue1_verdict.md` §8）；已合 `dev@64fc67b`/`main@46c9190`，合并树与验收树仅差报告 §8 | B4 留部署后 `p7_b4_post_restart_check.py` | ✅ 代码合并 |
| T8-CONTRACT | @designer | @orchestrator | — | `issues/batch8_issue6_7_8_contract.md` | — | `7ecc0d1` 已落 `dev`（含 #8 `warm_keys_lock` 额外隐患修复） | 已核单文件 | ✅ |
| T8-GOLD | @verifier | @orchestrator | — | `tests/acceptance/b8_issues/` + `docs/b8_acceptance.md` | — | `ad2720e` 已交，基线 11P/25F/5R/1I | `tests/acceptance/b8_issues/run_all.py` | ✅ RED 就绪 |
| T8-6 | @dev | @verifier | — | #6 交付与验收 | — | `42cf38e` verdict=PASS（p1 23/0/0，pytest 633P）；已合 `dev`（`f15049e`） | `docs/b8_acceptance.md` §4（`cf04d24`） | ✅ 已合 dev |
| T8-7 | @dev | @verifier | — | #7 交付与验收 | — | `ef10de7` verdict=PASS（p2 13P/0F/1I，pytest 637P，存在+size 校验判符合合同）；已合 `dev`（`f15049e`） | `docs/b8_acceptance.md` §4（`cf04d24`） | ✅ 已合 dev |
| T8-8 | @dev | @verifier | — | #8 交付与验收 | — | `23d6b4b` verdict=PASS（p3 7/7 中位 478.6ms/最差 15.8ms/构建 45，`b7_issue1` run_all 87/0，pytest 637P，两 gate PASS）；已合 `dev`（`f15049e`，`NOTES.md` §7.3/7.4 全保留） | `docs/b8_acceptance.md` §4（`cf04d24`） | ✅ 已合 dev |
| OPS-CMP | @dev | @verifier | — | 只做一组对比：Arm A 当前 `inproc+bigram` vs Arm B 同时 `service+jieba`。同一现网只读快照（SQLite backup API）的两个私有副本、生产网关解释器、已部署插件代码、同一组非短路真实 query（≥30 条，固定种子）；A 走 provider 直调，B 走 `ServiceLedgerProvider` loopback（独立 service 子进程、独立 `state-dir`/port/`HERMES_MEMORY_DB` 私有副本、服务进程显式 `LEDGER_TOKENIZER_BRANCH=jieba`）。测：首查/冷启动（init、prepare、首条非短路 duration_ms、迁移期 warm_ready/deadline_hit）、jieba 重分词迁移耗时、稳态（迁移完成且 warm_ready=1 后 5 轮×全 query 的 duration_ms p50/p95 中位与范围）、`tools.list` IPC p50/p95、`impl`/`fallback` 分布、`warm_over_budget`、obs `tokenizer_branch`、结果数与两臂 top-10 重合度（INFO 参考，不夸大为质量结论）。产出脚本+原样命令+raw JSON+汇总表到 `D:\hermes-workspace\tal-rollout\<run-id>\`（不可覆盖旧 run） | — | verifier 独立复核同脚本复跑/抽查原始 JSON，核对非恒真与两臂同 fixture | — | ⬜ 待派 |
| OPS-LIVE | @dev | @verifier | OPS-CMP 基线快照完成即可并行准备；重启门最后 | 生产切换准备与预检（团队绝不自行重启 gateway）：① 确认 Hermes 多 profile 复用进程下 profile `.env` 不进 `os.environ`、root `C:\Users\diphda\AppData\Local\hermes\.env` 才进进程 env，在 root `.env` 备份后写 `LEDGER_TRANSPORT=service`（默认 `LEDGER_SERVICE_JSON` 路径若两 home 一致则不另设）；② 落地独立 service 启动器（repo 外 `start-tal.cmd` 或等价，固定 cwd=已部署 `plugins/ledger`、显式 `LEDGER_TOKENIZER_BRANCH=jieba`、固定端口默认 18765、生产解释器）与开机/重登自启或重拉机制（若需管理员权限或系统计划任务受限如实报告，不静默留纯手动常驻）；③ 备份 `.env` 与现网 DB，启动正式 service 并验 `status` + `/v1/health` `tokenizer_branch='jieba'`（确认服务未收到 `instance.initialize` 前不会迁移/改写 live DB；若会，则留到重启门前最后一步并说明）；④ 给出用户外部执行的确切 gateway 重启命令（default multiplexer，勿用错 profile）与回滚步骤。冻结项：不改 `vendor/brain4agent`、不强推、不删分支、团队不重启 gateway | 改产品代码；自行跑 gateway 重启 | 备份路径、diff、service status/health 输出、启动器与自启证据、准确重启命令与回滚命令 | — | ⬜ 待派 |
| OPS-VER | @verifier | @orchestrator | OPS-CMP 与 OPS-LIVE 交付；live 终验另等用户重启完成 | 独立验收：① 核 OPS-CMP 两臂同快照 hash、同 query 集、同解释器、B 确为 service+jieba 且含 IPC、A 确为 inproc+bigram，复跑关键臂或全量一次，出 verdict=PASS/FAIL 与对比表（只报实测，给变化幅度%与中位/范围，区分迁移期冷样本与稳态）；② OPS-LIVE 预检 pass 后报「可交用户重启」；③ 用户重启后实测新 gateway pid/StartTime、两 home `hermes memory status` available 无空 reason、服务 `/v1/health` 与进程归属、live obs 新行（服务进程写入）`tokenizer_branch='jieba'` 且非短路 `impl='rust'`、无 `fallback-*`、日志无异常，并记录一条重启后 live 首查指标（单列不与私有副本稳态混算） | — | 报告落 `docs/svc_jieba_rollout_verdict.md`（先放 run 目录，验收后由 orchestrator 合入）+ raw JSON 路径 + verdict=PASS/FAIL | — | ⬜ 待派 |

## 3. 阻塞与待用户确认项

- 当前无开工阻塞。最终生效需要一次 gateway 重启：到 B7-M3 时 @orchestrator 提供准确重启命令交**用户**执行（团队不自行重启），拿到重启后 pid/StartTime 与首查样本后再关闭 issue。
- `issues/` 下历史文件在本会话开始前即处于 untracked 状态（含 batch6 合同）；成员只 `git add` 自己本任务新建/修改的具体文件，禁止 `git add issues/` 一把梭夹带他人文件。batch6 §6/§7 原文已在 git 历史外落盘，T7-CONTRACT 引用时将相关裁定吸收进已跟踪的 batch7 合同。

## 4. 下一步

当前主线 = **OPS-SVC（服务化 + jieba 同时上线 + 一组对比）**：@dev 执行 OPS-CMP 与 OPS-LIVE（先完成基线快照与对比，再做生产预切换与预检）→ @verifier 执行 OPS-VER（对比复核 + 预重启门检查）→ @orchestrator 把唯一准确 gateway 重启命令交用户执行 → 用户重启后 @verifier 做 live 终验并出 verdict。原「可选后续」保留为非本批范围。

全部目标已达成（#1–#8 除历史已闭外均 CLOSED / COMPLETED，`gh issue list --state open` 返回 `[]`），无待办开发项。

可选后续（非本批范围，需用户另行发起）：
1. #7 回灌 extras 校验升级为内容/sha256 级（当前按合同存在+`st_size` 已收口）；
2. 给 `adapter/topics.py`、`core/obs/__init__.py` 等补 `.gitattributes` 文本 LF 规范化，便于未来与 git blob 做逐字节 sha256 直比；
3. 未来如切 `LEDGER_TRANSPORT=service`，再按 §8.1 口径评估独立伴生 service 的进程生命周期管理；清理本地历史 worktree/分支（需用户同意再执行删分支）。

**证据索引**：验收报告 `docs/b8_acceptance.md`（含 §4 分支 PASS、§5 集成 PASS、§6 部署与 B4 方案 A 3/3 PASS）、`docs/b7_rust_acceptance.md`、`docs/b7_issue1_verdict.md`；原始观测与探针输出存于 verifier scratch（`scratch/b8_live/`、`scratch/b8_cold_run{1,2}.out.json`）；live 回滚备份在 `C:\Users\diphda\AppData\Local\hermes\backups\ledger-pre-batch78-20270101T065342Z\`。

## 5. 已裁决事项

- #裁决-1（沿用 batch6 §6）：#1 关闭必须同时满足主张二 jieba（按必要条件，默认 bigram 显式切换）与 M1b（合同 B4：≥3 轮独立重启、每轮首条非短路召回 `duration_ms<7500` 且 `warm_ready=1` 且 `deadline_hit=0`，3/3 全过）。
- #裁决-2（沿用 batch6 §7）：#3/#4 合并交付；crate `native/ledger-core-rs`，制品 `vendor/ledger_core_rs/`（abi3-py311），分词留 Python，`impl` 走 `recall_event` additive 列（值域 `''|python|rust|fallback-import|fallback-abi|fallback-error`），不用 `phase_json`；fallback 连续 3 次异常熔断且不得改变结果。
- #裁决-3（追认 designer `334b5be` A1–A8 裁定，与旧记录冲突处以合同 A 段为准）：① 探测失败原因写事件 `impl`（`fallback-import`/`fallback-abi`），熔断后事件记 `fallback-error`，`python` 仅留纯 Python 路径；② `normalize_impl` 在 `build_event`/`to_row`/`insert_event` 同校验，越界落 `''`（不加 DB CHECK）；③ 多未知词 `_expand` 两实现统一首现序，仅 ≤1 未知词保 bit-exact，多未知词断言每词选中词/扩展集/id 序相同 + `rtol≤1e-12`；④ vendor 顺序钉死为 `q_pairs` → `q_distinct` → `_expand`（`tokenize.py:1082-1105`，扩展词不进 pairs/distinct），纠正 issue 字面歧义；⑤ A7 `<100ms` 门限不降，语料冻结为 `perf_corpus.py`（5000 行 / 1.9M±2% tokens / distinct 110k±10%），165k 词表只作 `STRESS-INFO`；⑥ A8 制品入仓 + `SHA256SUMS` + `.gitignore` 不忽略 `vendor/**/*.pyd|*.so`。
- #裁决-4（TRACKER 单写者）：`TRACKER.md` 由 @orchestrator 独占维护；dev/verifier/designer 均不提交对 `TRACKER.md` 的修改，避免跨分支合并冲突。
- #裁决-5（追认 designer `d4def82`/`4fe11e1` A7-M/A7 续做/A8 补遗）：① A7 `<100ms` 门不变，采用 **A7-M 测量协议**——只看 `impl='rust'` 臂，每臂独立子进程、现场生成冻结语料、1 次 warmup + ≥5 次计时取中位（同进程先跑 python 臂造成的 253ms 属 heap/GC 污染只作 INFO）；② A7 续做两项都做：store 直传 `memories.tokens` 原串 + 词表合并哈希分区并行，做完仍 ≥100ms 才带拆段数回 designer 裁定，禁止自行改门限/语料；③ A8 sha256 唯一权威改为随制品同 commit 更新的 `vendor/ledger_core_rs/SHA256SUMS`（旧 pin 值作废）。（注：str 入口是否进判门由 #裁决-6 精确化。）
- #裁决-6（追认 designer A7 补充口径）：① A7 `<100ms` **判门入口固定为 list**（p3 现状 5+1 样本），str 入口是生产 store 优化、**不进判门**（只作 INFO 与等价性断言）；② str 入口切分与 Python `str.split()` 语义一致（覆盖 ASCII 空白全集 space/`\t`/`\n`/`\r`/`\v`/`\f`，实现并通过 verifier 双入口逐位验证），list 入口仍拒含空白 token；测试含混用空白 str 与 list 的 df+全 query 排名逐位等价断言；③ p3 python 臂模拟无制品记 `fallback-import` 与 A4 一致，非缺陷。
- #裁决-7（2026-12-30 收口）：① 追认 designer `29f7992` A1/A4 裁定——`build_index` 不向调用方抛异常，`token_blob` 的 `ValueError` 在 `_backend` 边界内捕获并走 `fallback-error`；A7 门判 PASS（`4199124` list 中位 87.07ms，verifier 独立复测 86.246ms）。② A7-① store 原串直传、M1 `SHA256SUMS` 改 LF（`build_rust.py` 用 `write_bytes`/`newline="\n"`，不必重编译 pyd）并入 T7-ISSUE1。③ #4「发布流程常驻」落点定为 `tools/release_gate.py` 硬门调用 `[sys.executable, tools/b7_golden_gate.py, --skip-probes]`（已确认无递归；完整 `b7_golden_gate.py` 含性能探针作为发布前独立命令在文档并列说明），同时在 `README`/`NOTES` 写明发布须跑完整 `b7_golden_gate.py`。
- #裁决-8（batch8 合同与分验规则）：① 追认 `7ecc0d1` 全部裁定（#6 四态 reason 文案与 `unavailable_reason()=="" ⟺ is_available()`、#7 manifest 区分旧 ship 删除与本地增补、#8 `warm_keys_lock` 解决并发 `Set changed size during iteration` 吞异常隐患且淘汰在 `entry.current` 发布后清请求集）。② **特性分支验收按对应探针单跑**：#6 分支跑 `p1_issue6.py`，#7 分支跑 `p2_issue7.py`（含已合 C5/C3 联动项），#8 分支跑 `p3_issue8.py`；完整 `tests/acceptance/b8_issues/run_all.py` 在三条全部合入 `dev` 后总跑判全绿（避免单分支因其它未实现 issue 的探针 RED 误判 FAIL）。③ **跨批回归门**：#8 改了 `_prepare_wait`/`_index_for`/`empty_scope_ready`，#8 分支正式验收与三条合并后的 `dev` 集成树**都必须重跑 `tests/acceptance/b7_issue1/run_all.py`（目标 87 PASS / 0 FAIL）**，确认 T7-ISSUE1 的 B1/M1b/C2 无回归后才可部署关单。
- #裁决-9（2027-01-01 用户口径）：① 本次只做**一组**对比——基线=当前版本（inproc+bigram），目标=**服务化与 jieba 同时开启**（service+jieba），不做单独 service 或单独 jieba 的消融组。② 对比在冻结现网快照的两个私有副本上跑，真实 `ledger.db` 只读（SQLite backup API 导出），基准探针绝不直连写 live DB；迁移期首查与稳态分开报告，主对比稳态须在 jieba 重分词完成、`warm_ready=1` 后测。③ 质量结论只认 @verifier 独立 verdict；gateway 重启严格由用户外部执行，团队不自行或变相重启。

## 6. 变更记录（append-only）

- 2026-12-30 @orchestrator：接手 TAL 清 issue 目标（open = #1/#3/#4；#2/#5 已在 `main@fa290c9` 关闭）。确认 main=origin/main=`fa290c9`、dev=origin/dev=`766b620`（main 仅多 merge commit）。建 TRACKER、原始 issue 快照与 worktree，派出 T7-CONTRACT / T7-RUST / T7-GOLD。
- 2026-12-30 @orchestrator：T7-CONTRACT 完成（`dev@334b5be`，核 `issues/batch7_issue1.md` 单文件）；T7-GOLD 首版交付（`test/b7-golden@6f91833`，14 文件仅测试/夹具/探针/报告），preview 在 dev WIP `45eda56` 上金标 28/28 绿，但 A7 `<100ms` 未达（自测 ~140ms / 165k 词表 520.8ms），B7-M1 保持 🟨；派出 T7-RUST 续做与 T7-GOLD 探针更新，新增 #裁决-3/#裁决-4。
- 2026-12-30 @orchestrator：核对 `dev@4fe11e1`（A7-M/A8 补遗仅合同文件）、`test/b7-golden@7727b21`（探针/冻结语料更新）、`feat/b7-rust-kernel@60ea9ce`；A7 隔离子进程中位实测 112.8–114.1ms 未达 `<100ms`，且 str 入口 2 条 RED。派 @dev 合测试后落地 A7 续做①②；派 @verifier 并行在 `test/b7-issue1`（worktree `wt-b7-golden-i1`）预备 #1 剩余项验收探针；新增 #裁决-5。
- 2026-12-30 @orchestrator：核 `test/b7-golden@c35990c`（混用空白等价 + list-only 判门，仅测试/报告）与 `test/b7-issue1@cfefa0e`（10 文件均在授权目录，B7-M2 探针就绪 ✅）。查 `wt-b7-rust` 仍在 `60ea9ce` 且无未提交改动，立即派 @dev 开工 A7 续做①②；新增 #裁决-6。
- 2026-12-30 @orchestrator：T7-RUST `4199124` + `test/b7-golden@1db036d` 正式验收 **PASS**（冻结语料 list 中位 86.246ms）。干净合并 `feat/b7-rust-kernel` 与 `test/b7-golden` 入 `dev`，合并树与 verifier 验收树 `f091074` **diff 为空**；推 `dev@d0b7de3`、`main@041eeb6`。建 `wt-b7-issue1`/`feat/b7-issue1` 并派 T7-ISSUE1，新增 #裁决-7。
- 2026-12-30 @orchestrator：T7-ISSUE1 交付 `86f2f11`/`1fb01da`（已合 `test/b7-issue1@2b2f8fd`，相对探针 commit 对独占测试目录零改动）。开发方自测 pytest 628 passed、两 gate PASS；p5（`_warm_arm` 少参）与 p6（staging 未 mkdir）为探针缺陷，转验收方修正并做独立正式验收。
- 2026-12-30 @orchestrator：T7-ISSUE1 首轮正式验收（`test/b7-issue1@b416446`）verdict=FAIL，唯一阻断 RED 为 **C2-7**（`entry.cancel` 未使 `RetokenizeJob` 在块边界停止，实测继续跑完 120/120 `state=done`）；其余 86 探针断言、628 pytest、两 gate 全 PASS。派开发方修复回路 R1（并处理 D1/O1/O3，O2 写文档）。
- 2026-12-31 @orchestrator：用户告知新增 issue。核实远端 open = **#1 #3 #4 #6 #7 #8**：新 #6（`LEDGER_TRANSPORT=service` 下 `is_available` 依赖 `initialize` + 注册时静态 schema 为空致路由缺失）、#7（`install.py` rmtree 无差别删 target 侧 repo 不 ship 增补；注意 T7-ISSUE1 已解决 jieba vendor 与 `tokenizer_branch` 列，剩余为集合保留/install 差集模型）、#8（LRU 淘汰不清 `warm_scope_keys` 致 prewarm 不收敛；`self._warm_scope_keys` L3944 为 `entry.warm_scope_keys` property 别名）。保存原文+勘误评论到 `docs/incoming/2026-12-31/`，建 `wt-b8-service`/`wt-b8-tests` worktree，排期：#6 可与 R1 复验并行，#7/#8 实现排在 T7-ISSUE1 合 dev 后。发现开发方 R1 本地有未提交改动，催闭环提交。
- 2026-12-31 @orchestrator：T7-ISSUE1 R1 `516ac62` verifier 复验 PASS（`test/b7-issue1@93c3156`）。干净合入 `feat/b7-issue1` 与 `test/b7-issue1` 至 `dev@64fc67b`，合并树与验收树 `c56794e` 仅差 verdict 报告 §8；已合推 `main@46c9190`。核 T8-CONTRACT `7ecc0d1` 与 T8-GOLD `ad2720e`；建 `wt-b8-install`（`feat/issue7-install`）与 `wt-b8-prewarm`（`feat/issue8-prewarm`），新增 #裁决-8（分支单探针验收口径），三线并行开发。
- 2026-12-31 @orchestrator：开发方交三条实现 `#6@42cf38e`、`#7@ef10de7`、`#8@23d6b4b`；核对均含 T7-ISSUE1 `516ac62` 与 `test/b8-issues@ad2720e`、verifier 独占文件零改动。建 detach 验收 worktree `wt-verify-i6`/`wt-verify-i7`/`wt-verify-i8`，#裁决-8 补第③条跨批回归门（#8 与合并树须过 `b7_issue1` run_all 87/0），派 @verifier 独立验收。
- 2026-12-31 @orchestrator：三条分支独立验收全部 verdict=PASS（`test/b8-issues@cf04d24`，`docs/b8_acceptance.md` §4；#7 size 校验判符合合同文字，sha256 列可选加固）。按 #6→#7→#8 顺序合入 `dev`，仅 `NOTES.md` §7.3/§7.4 相邻插入冲突（两节全保留，7.3→7.4），其余无冲突，文件级 diff 与三分支并集一致；再合入 `test/b8-issues@cf04d24` 得合并 HEAD `f15049e`。暂不推 `main`，建 `wt-verify-integration` 交 @verifier 做集成总验收。
- 2026-12-31 @orchestrator：集成总验收 verdict=PASS（`test/b8-issues@1ed61a4` 报告 §5，`docs/b8_acceptance.md` 已并入 `dev`；43 PASS/1 INFO、b7_issue1 87/0、两 gate PASS，pytest 唯一失败判为既有 loopback flake 隔离 3/3 过）。追认 designer §8 补遗 `9303a78`（双 home 部署、先停后装后续前置、B4 §8.2 等价口径、§8.3 关闭证据分列——本机 live 勘察无 `start-tal.cmd`/`service.json`/repo 外增补，issue 中 live 增补描述属对方环境观测）。`origin/dev@db396fb`、`origin/main@ba9a582` 已合推；派 @dev 做双 home 备份安装，准备给用户交一次 gateway 重启命令。
- 2027-01-01 @orchestrator：@dev 完成双 home 备份（`...\hermes\backups\ledger-pre-batch78-20270101T065342Z\`）与 `--allow-real` 安装（均无 preserve/note）。orchestrator 独立只读复核：51 文件内容全部对齐 `main`（`adapter/topics.py`、`core/obs/__init__.py` 为工作区 CRLF 行尾，与仓内工作区逐字节一致、规范化后与 blob 相同）、`extras=0`、manifest v1 51 条、`.pyd` sha `5f433ee5…` 与 LF `SHA256SUMS` 正确。进入唯一确认门：交用户外部执行 gateway 重启命令。
- 2027-01-01 @orchestrator：**全部目标 issue 闭环完成**。用户重启 gateway（新 PID 34796，2027-01-01T07:52:55.464Z）；verifier 部署后独立取证 verdict=PASS（`test/b8-issues@14dc163`，`docs/b8_acceptance.md` §6）：B4 方案 A 3/3 达标（live id 485 2752.117ms + 冷进程 996.945/997.805ms，均 rust/bigram/warm_ready=1/deadline_hit=0），`hermes memory status` 两 home available、obs 补齐 `tokenizer_branch`、日志无异常。报告合入 `dev` 与 `main`（`origin/main@ad112fc`）。orchestrator 审核 6 份 §8.3 评论后用 `gh issue comment` + `gh issue close --reason completed` 关闭 #1、#3、#4、#6、#7、#8（时间 2027-01-01T07:59:59Z~08:00:22Z），`gh issue list --state open` 实测为 `[]`。
- 2027-01-01 @orchestrator：用户要求组织上线 TAL 服务化、开启 jieba 并对比前后指标，随后明确「jieba 和服务化同时开启，对比现在版本和同时开启的版本，只做一组对比」。核实两 home 已部署 `main@7ba07a4` 代码，运行态仍为 `inproc`+默认 `bigram`（gateway PID 34796，default-profile multiplexer），无独立 service/`service.json`。建 OPS-SVC 里程碑、OPS-CMP/OPS-LIVE/OPS-VER 任务卡与 #裁决-9。
