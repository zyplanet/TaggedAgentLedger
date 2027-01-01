# batch8 独立验收探针（#6 service 可用性/路由 + #7 install 保留增补 + #8 prewarm 请求集收敛）— 预备稿

@verifier 2026-12-31，分支 `test/b8-issues`（基于 `dev@8825dd9`，仅新增 `tests/acceptance/b8_issues/` 与本文件）。合同：`issues/batch8_issue6_7_8_contract.md`（`dev@7ecc0d1`）。探针独立于 dev 的测试（不复用 `tests/test_service_skeleton.py` / `tests/test_install_preserve.py` / `tests/test_b8_prewarm_scopes.py`），用 `B8_REPO_ROOT` 指定被测仓库。

## 0. 基线（本分支 HEAD，`dev@8825dd9`，三 issue 均未修复）

`B8_REPO_ROOT=D:/hermes-workspace/wt-b8-tests python3 tests/acceptance/b8_issues/run_all.py`：

- **11 PASS / 25 FAIL / 5 RED / 1 INFO**（exit 1）
  - `p1_issue6`：8 PASS / 11 FAIL / 2 RED（`G6-0a` tool_schemas 缺、`G6-0b` config_status 缺；`G6-1a/1b/1c` 配置四态 + 不变量、`G6-2` 无网络、`G6-3c/3d` schema 空、`G6-4a/4b/4d` 宿主顺序被拒/0 路由、`G6-5` status 空 reason、`G6-6` 架构测试未提 tool_schemas）
  - `p2_issue7`：2 PASS / 8 FAIL / 3 RED / 1 INFO（无 manifest、增补全丢、`--allow-real` 也丢、old-manifest/fallback/corrupt 行为缺失；`G7-1-vendor-jieba`/`G7-7a/7b` RED = 等 T7-ISSUE1 合 `dev` 后 `vendor/jieba` + `tokenizer_branch` 列存在才可判；`G7-6b` symlink 分支在本机无权限 → INFO skipped）
  - `p3_issue8`：1 PASS / 6 FAIL（复现 #8 风暴：cap=2 顺序 3 scope → `len(_warm_scope_keys)=3` 且 `_build_scope_index` 11 次；一次请求 4 scope → 构建 **13058** 次；**5000 行/45 scope/cap16 基准：总 7381–7969ms（中位 7857ms）、最差 497–522ms（中位 505ms）、构建 1006–1041（中位 1022）次、29/45 次 prepare 后 `len(_warm_scope_keys)>16`**；`G8-4`（失效保留请求集）基线即 PASS）

## 1. 探针清单与合同条款映射

| 文件 | 合同条目 | 断言摘要 |
|---|---|---|
| `p1_issue6.py` | **§2.6 #6 验收 1–6** | **G6-1** 未 initialize 四态：有效 `service.json`（int port / str port / `" 18765 "`）→ `is_available() True` + `unavailable_reason()==""`；15 个非法样本（缺失 / 坏 JSON / `[]` / 无 port / `port∈{null,0,65536,-1,true,false,1.5,"abc","0","","65536"}`）逐项 False + 非空 reason 含冻结前缀与路径；**不变量** `reason=="" ⟺ is_available()`。**G6-2** 把 `http.client.HTTPConnection` 与 `ServiceClient.call` 换 raise 桩 → 有效配置仍 True、桩 0 次命中。**G6-3** `adapter/tool_schemas.py` 单源（8 工具）、`tool_schemas()` 深拷贝、`LedgerProvider()==ServiceLedgerProvider()==tool_schemas()`（initialize 前）；假 client 驱动合并规则：服务端空保留 8、非空覆盖、`_reinitialize` 空保留、`shutdown()` 保留且 `handle_tool_call` 返 `{"error": ... not initialized}`。**G6-4** 真实 loopback 服务 + 宿主顺序桩（`is_available → add_provider 快照路由 → initialize → handle_tool_call`）：路由 8/8、`memory_search` 经路由返回服务端 `{"count","build_ms",...}`、直连 `tool.call` 一致、pre-init/服务停掉后返 `{"error": ...}` 字符串不抛。**G6-5** 仅调 `is_available+unavailable_reason`（不 initialize）：有效 `(True,"")`、坏配置 `(False,非空)`。**G6-6** `service_provider.py` 无 core/vendor import、`tool_schemas.py` 仅 stdlib 且不含 core/vendor/agent/http/socket 导入、`tests/test_architecture.py` 提 tool_schemas |
| `p2_issue7.py` | **§3.6 #7 验收 1–7** | 模块级 `plugin/install.py`：**G7-1a** 干净首装 → manifest v1 files == 探针独立重算的 deploy 集（`plugin/ledger/**`+`COPY_DIRS`+`COPY_FILES`，排除 `__pycache__/*.pyc/*.pyo`）、staged 含 `vendor/jieba/{__init__,dict.txt,LICENSE}` 与 `vendor/ledger_core_rs/{pyd,SHA256SUMS}`（无 jieba 仓库时 RED）。**G7-1b** 放入 4 类本地增补（`start-tal.cmd`、`local_extra/notes.txt`、`local_extra/deep/x.bin`、空目录 `local_empty/`）+ `__pycache__/*.pyc` 干扰 → 重装后增补字节相等、空目录保留、pyc 不保留、stdout 恰 4 行 `preserve: <rel>` + `preserved 4 repo-external path(s) not shipped by this install`、manifest 仍 == deploy、无 `note:`。**G7-1c** 第三次安装幂等：增补仍在、preserve 行同、manifest 字节相等、无 note。**G7-2** real-shaped home（`.../profiles/dev` 隔离目录）：无 `--allow-real` → rc≠0 + `PermissionError: refusing to install into a real profile home` 且 target 快照不变；带 `--allow-real` → 成功 + `keepme.txt` 保留 + preserve 行 + `installed ledger provider ->`。**G7-3** 旧 manifest 含 `old_module.py`（当前 repo 不再 ship）→ 该文件被删且无 preserve 行，真增补 `mine.txt` 保留。**G7-4** 删 manifest → 保留 `legacy_file.py` + `note: no previous install manifest`；重写 manifest 后再装仍保留增补但无 note。**G7-5** 坏 manifest → 不中止 + `note: install manifest unreadable` + 保留 + 重写合法 manifest。**G7-6** 缺 home / target 是文件 → `NotADirectoryError` 且未改；target 含 symlink → `RuntimeError` 且未改（无权限平台 INFO skip）。**G7-7** 删 staged `vendor/jieba` 重装恢复；再删后经 staged 插件子进程召回，obs 行 `tokenizer_branch='bigram'`（无 jieba 列时报 RED 待 T7 合 dev） |
| `p3_issue8.py` | **§4.5 #8 功能断言 1–6 + 冻结基准** | **G8-1** cap=2 顺序 3 scope → `len(_warm_scope_keys)<=2`、淘汰 key `not in`（首轮 FAIL：3、`s0_evicted=False`、11 次构建）；**G8-2** 再请求淘汰 scope → 恰 +1 构建；**G8-3** cap=2 一次请求 4 scope → 构建恰 4 次、`len<=2`、`wait_warm` 真（首轮 13058 次）；**G8-4** `_clear_scopes()`/`_drop_scope()` 后请求集键仍在且重建（基线 PASS）；**G8-5** 1.2s 并发：一线程循环 prepare 新/旧 scope，一线程循环 `wait_warm(2.0)` → 无 `RuntimeError`、终态 `wait_warm(3.0)` 真、`len(keys)<=cap+1`（首轮 6 > 3）；**G8-6** B1 联动：cap=2 请求 3 个空 scope → `requested⊆ready`、零行 `_build_scope_index` 0 次、`len<=2`（首轮 ready 2/3、零行构建 8082）；**G8-BENCH** 冻结协议：5000 行 / 45 个 `session:s00..s44` 均匀 / cap=16 / 先 global 就绪 `wait_warm` / 仅 45 次 `prepare(warm_wait_ms=6600, scopes=[(["session:sNN"],None)], detail=True)` / 每轮 spy `_build_scope_index` 计数 / 3 次重复取中位 + 原始样本；gate：`impl=rust` 时 合计 <1000ms、最差 <100ms、构建 ≤46、每次 prepare 后 `len(_warm_scope_keys)<=16`、末次 `wait_warm(2.0)` 真且 `entry.warming` False；python 臂只报 INFO |

## 2. 复跑命令

```bash
cd D:/hermes-workspace/wt-b8-tests
B8_REPO_ROOT=<被测仓库路径> python3 tests/acceptance/b8_issues/run_all.py --json-dir <DIR>
B8_REPO_ROOT=<被测仓库路径> python3 tests/acceptance/b8_issues/p1_issue6.py
B8_REPO_ROOT=<被测仓库路径> python3 tests/acceptance/b8_issues/p2_issue7.py
B8_REPO_ROOT=<被测仓库路径> python3 tests/acceptance/b8_issues/p3_issue8.py
```
（系统 `python3` 3.14.9；#6 探针会 append `%LOCALAPPDATA%/hermes/hermes-agent` 到 sys.path 仅用于 `agent.memory_provider`，宿主路由用等价最小桩复刻 `MemoryManager.add_provider` 的快照顺序。）

## 3. 正式验收时的补充核对（探针之外）

- #6：独立 merge 后完整 `pytest tests -q`（含 dev 更新的 `tests/test_service_skeleton.py` 15+ 条）+ `tools/release_gate.py`/`b7_golden_gate.py` 不回退；核 4 类冻结 reason 文案字面与 `is_available()=True` 清 `_reason`；核 `ServiceLedgerProvider.__init__` 无 I/O（懒读）。
- #7：核 dev 新增 `tests/test_install_preserve.py`；核既有 `tests/test_plugin_loader.py`、`tests/test_cron_drill.py`、`tests/test_m4_host_chain.py` 全绿；核 README 双语/NOTES 写明 manifest 名、首装回退与清理方式；`G7-7` 依赖 T7-ISSUE1 合 `dev`（届时 GREEN）。
- #8：核 `tests/test_b8_prewarm_scopes.py` 与 `tests/test_entry_validation.py::test_scope_cache_lru_evicts_oldest` 扩断言；核 `Entry.warm_keys_lock` 为 leaf lock（无反向嵌套）、8 个读写点走 helper/快照、`_warm_scope_keys` 返回只读快照；修复后 `G8-BENCH` 3 次原始样本与 issue 复现值（45 次 10079ms / 最差 715ms / 1→9–27 次）对比写进验收报告；B1/C2 兼容断言绿。
- 三个 issue 的关闭都需部署 + 一次 gateway 重启（用户执行），`test/b8-issues` 不含在线部署验证。

---

## 4. 正式独立验收结论（2026-12-31，按 #裁决-8 分支分验）

三条分支各自在独立 detach 验收 worktree 验收（`detach <交付sha>`，均为 `origin/test/b8-issues@ad2720e` 的后代，`git diff origin/test/b8-issues HEAD -- tests/acceptance/b8_issues docs/b8_acceptance.md` 为空；`git diff <base> HEAD -- TRACKER.md` 为空）。

### 4.1 #6 — `feat/issue6-service@42cf38e`：**verdict = PASS**
- 验收树 `D:\hermes-workspace\wt-verify-i6`（HEAD `42cf38e`）；改动面仅 `adapter/tool_schemas.py`(新)、`adapter/provider.py`、`adapter/service_client.py`、`adapter/service_provider.py`、`tests/test_service_skeleton.py`、`tests/test_architecture.py`（`git diff origin/dev HEAD -- tests/acceptance/b7_impl tests/golden tools/*` 为空）。
- `p1_issue6.py`：**23 PASS / 0 FAIL / 0 RED**（配置四态 3 valid + 15 invalid 全过、`reason==""⟺is_available` 不变量、无网络桩 0 命中、`TOOL_SCHEMAS` 8 工具单源 + 深拷贝 + `LedgerProvider()==ServiceLedgerProvider()==tool_schemas()`、initialize 空保留/非空覆盖、`_reinitialize` 保留、服务停用后 `_schemas` 保留 + `not initialized` error 串、**真实 loopback 宿主顺序 `is_available→add_provider 8/8 路由→initialize→handle_tool_call` 返回服务端 `{count,build_ms,...}`**、停服/未 init 降级 error 串不抛、status 路径空 reason 不再出现、模块边界 + 架构测试）。
- `pytest tests/test_service_skeleton.py tests/test_architecture.py -q`：**21 passed**；全量 `pytest tests -q`：**633 passed**（0 failed；stub 服务 teardown 处有一条既有 `Exception occurred during processing of request` 日志，非失败；3 条 warning 为 vendored jieba 既有 SyntaxWarning）。`adapter/provider.py` 相对 `origin/dev` 仅新增 `tool_schemas` import 与 `get_tool_schemas()` 改返单源，T7-ISSUE1 的 inproc 逻辑零丢失。

### 4.2 #7 — `feat/issue7-install@ef10de7`：**verdict = PASS**
- 验收树 `D:\hermes-workspace\wt-verify-i7`（HEAD `ef10de7`）；改动面仅 `plugin/install.py`、`tests/test_install_preserve.py`(新)、`README.md`、`README.zh-CN.md`、`NOTES.md`。
- `p2_issue7.py`：**13 PASS / 0 FAIL / 0 RED / 1 INFO**（`G7-6b` 本机 Windows 无 symlink 创建权限 → 如实 INFO skip）。覆盖：干净首装 manifest v1 `files==deploy(50)` 排序且无 pycache 条目、staged 含 `vendor/jieba/{__init__,dict.txt,LICENSE}` 与 `vendor/ledger_core_rs/{pyd,SHA256SUMS}`；4 类本地增补（`start-tal.cmd`、`local_extra/notes.txt`、`local_extra/deep/x.bin`、空目录 `local_empty/`）字节相等保留、pycache 干扰不保留、stdout 4 行 `preserve:` + `preserved 4 repo-external path(s) not shipped by this install`、manifest 仍 == deploy；三次安装幂等（manifest 字节相等、无 note）；real-shaped home 无 `--allow-real` 拒装且快照不变、带 flag 装成且增补保留；旧 manifest 记录的旧 ship 文件被删且无 preserve 行、真增补保留；无 manifest 回退 `note: no previous install manifest...` 后重装不再 note；坏 manifest 不中止 + `note: install manifest unreadable...` + 重写合法 manifest；缺 home / target 是文件 `NotADirectoryError` 未改动；删 staged `vendor/jieba` 重装恢复；**删 `vendor/jieba` 后经 staged 插件召回 obs `tokenizer_branch='bigram'`（`impl='rust'`）**。
- `pytest tests/test_plugin_loader.py tests/test_install_preserve.py tests/test_cron_drill.py tests/test_m4_host_chain.py -q`：**15 passed**；全量 `pytest tests -q`：**637 passed**。
- **合同 §3.4 ⑤ 校验口径裁定**：合同原文为「校验每个 extra 文件存在且字节数一致（逐文件 `stat().st_size`，目录存在）」；实现即按 `dst.is_file() and dst.stat().st_size == src.stat().st_size` + 目录存在校验 → **符合合同文字，不构成缺陷**；sha256 内容级校验可作为后续可选加固（非本批要求，记 minor 建议）。`is_real_profile_home` 相对 `origin/dev` 零改动。

### 4.3 #8 — `feat/issue8-prewarm@23d6b4b`：**verdict = PASS**
- 验收树 `D:\hermes-workspace\wt-verify-i8`（HEAD `23d6b4b`）；改动面仅 `core/store.py`、`core/index_registry.py`、`tests/test_b8_prewarm_scopes.py`(新)、`tests/test_entry_validation.py`、`NOTES.md`。
- `p3_issue8.py`：**7 PASS / 0 FAIL**——`G8-1` cap=2 顺序 `len=2`、s0 淘汰移出、构建恰 3；`G8-2` 重请求 +1；`G8-3` 一次 4 scope 构建恰 4；`G8-4` 失效保留请求集并重建；`G8-5` 1.2s 并发无异常、终态 warm、`len<=cap+1`；`G8-6` B1 三空 scope `ready 3/3`、零行构建 0、`len<=2`；**`G8-BENCH` 冻结基准（5000 行/45 scope/cap16/仅 prepare×45，rust 臂）3 次原始样本：合计 437.85 / 478.56 / 490.62 ms（中位 478.6 < 1000；修前中位 7857ms）、最差 15.77 / 14.99 / 17.13 ms（中位 15.8 < 100；修前中位 505ms）、`_build_scope_index` 45 / 45 / 45 次（≤46；修前 1022）、每次后 `len(_warm_scope_keys)<=16`（0 违例）、末次 `wait_warm(2.0)` 真且 `warming=False`**。独立复现数字与 dev 自报同量级（423.7ms/15.8ms/45 次）。
- **跨批回归门（#裁决-8③）**：`B7_REPO_ROOT=D:\hermes-workspace\wt-verify-i8 python3 tests/acceptance/b7_issue1/run_all.py` → **87 PASS / 0 FAIL / 0 RED**（p1 17 含慢 scope 2500ms 降级；p2 15 含 C2 切换/取消；p3 11/p4 14/p5 8/p6 9/p7 4/p8 9），M1b/C2 未被「立即部分就绪返回」击穿。
- 全量 `pytest tests -q`：**637 passed**；`tools/b7_golden_gate.py`：**PASSED**（金标 31 + 探针 57；A7 冻结语料中位 **83.639ms**、120-term 长 query 中位 **1.102ms**）；`tools/release_gate.py`：**GATE PASSED**（`prewarm_1x 339.5ms`、`warm_8k p95 664.8ms`、`add max 103.1ms`、`heartbeat 35.9ms`、`lock_wait p95 7.45ms`、`prewarm_2x_global 984.7ms≤6600`、`PASS golden_gate(--skip-probes) rc=0`）。
- 代码复核：`Entry.warm_keys_lock` 为 leaf lock（只包 set 拷贝/合并/discard，锁序仅 `build_lock → warm_keys_lock`）；全部 `warm_scope_keys` 读写点改 helper/快照（`grep -rn warm_scope_keys core` 无裸 set 迭代）；淘汰 discard 在 `entry.current = IndexState(...)` 发布之后；`_drop_scope`/`_clear_scopes`/全量发布不清请求集；`empty_scope_ready` 随真实索引/失效清除；`_warm_scope_keys` 属性返 `frozenset` 快照；`_index_for` 零成员 scope 直接发 marker 不走 0 行 `build_index`。

### 4.4 汇总
| issue | commit | verdict | 验收探针 | 全量 pytest | 备注 |
|---|---|---|---|---|---|
| #6 | `42cf38e` | **PASS** | p1 23/23 | 633 passed | — |
| #7 | `ef10de7` | **PASS** | p2 13/0/0 + 1 INFO(symlink 权限) | 637 passed | 校验按合同为 size 级；sha256 加固仅建议 |
| #8 | `23d6b4b` | **PASS** | p3 7/7 + b7_issue1 87/0 | 637 passed | release_gate/golden_gate 全 PASS；bench 478.6ms/15.8ms/45 |
三条合入 `dev` 后由 @verifier 在集成树上总跑 `b8_issues/run_all.py`（目标 44 PASS / 0 FAIL / 0 RED，含 1 INFO symlink skip）+ `b7_issue1/run_all.py`（87 PASS）再合 `main`；部署与 gateway 重启统一一次，由用户执行。

---

## 5. 集成总验收（放行 `main` 前最后一道门）— **verdict = PASS**

验收树：`D:\hermes-workspace\wt-verify-integration`（detach **`feac8e5`** = `feac8e5edc78828a6812d910425267dde7b1cb0c`，`origin/dev` 合并 `feat/issue6-service@42cf38e` → `feat/issue7-install@ef10de7` → `feat/issue8-prewarm@23d6b4b` → `test/b8-issues@cf04d24` 后的合并提交 `122ab59` + TRACKER 记录）。

### 5.1 并集与归属独立核对
- `git diff feac8e5 origin/dev`（验收时 `origin/dev`=`9303a78` docs-only 补遗）**仅 2 个文档文件**：`issues/batch7_issue1.md`(+1) + `issues/batch8_issue6_7_8_contract.md`(+44/-7)，产品与测试零改动 → 不影响本 verdict。
- 三条分支并集一致性（空 diff 即无串改）：`git diff HEAD origin/feat/issue6-service -- adapter/ tests/test_service_skeleton.py tests/test_architecture.py` 空；`git diff HEAD origin/feat/issue7-install -- plugin/install.py tests/test_install_preserve.py` 空；`git diff HEAD origin/feat/issue8-prewarm -- core/store.py core/index_registry.py tests/test_b8_prewarm_scopes.py tests/test_entry_validation.py` 空。
- 探针与门脚本未被产品改动：`git diff HEAD origin/test/b8-issues -- tests/acceptance/b8_issues docs/b8_acceptance.md tests/acceptance/b7_impl tests/acceptance/b7_issue1 tools/b7_golden_gate.py tools/release_gate.py` 空。
- `NOTES.md` 两节并存且无冲突标记：`### 7.3 ...`(422) → `### 7.4 ...`(433) → `## 8. 归属`(446)；`git grep "<<<<<<<\|>>>>>>>"` 对 `NOTES.md/README*.md/TRACKER.md` 无命中；`plugin/install.py::deploy_files()` 计数 **51**。

### 5.2 集成树总跑结果
| 门 | 命令 | 结果 |
|---|---|---|
| batch8 全套探针 | `B8_REPO_ROOT=wt-verify-integration python3 tests/acceptance/b8_issues/run_all.py` | **rc=0：43 PASS / 0 FAIL / 0 RED / 1 INFO**（p1_issue6 23/23；p2_issue7 13/0/1 INFO symlink 权限 skip；p3_issue8 7/7 —— 共 44 行，与预期「44 行全部非 FAIL」一致；行数说明：预期 44 指总行数，PASS 43 + INFO 1） |
| batch7 跨批回归 | `B7_REPO_ROOT=wt-verify-integration python3 tests/acceptance/b7_issue1/run_all.py` | **rc=0：87 PASS / 0 FAIL / 0 RED**（p1 17、p2 15+2 INFO、p3 11、p4 14、p5 8、p6 9+3 INFO、p7 4、p8 9+2 INFO） |
| 全量单测 | `python3 -m pytest tests -q` | **646 passed / 1 failed** —— 唯一失败项为已知 Windows loopback 既有 flake `test_service_skeleton.py::test_auth_unknown_method_bad_request_and_body_limit`（`ConnectionAbortedError [WinError 10053]`：客户端发 4MB+1 时服务端 413 后先关连接）；**隔离复跑 3/3 passed**（`b8_integration/flake_rerun_{1,2,3}.log`）；失败堆栈位于测试自身 client 代码，该测试函数相对 `89a0d23` **零改动**，且 T7-ISSUE1 验收（#6 尚未落地）已出现过同一失败 → 既有 flake，非 #6 新增资源释放问题 |
| Rust/金标门 | `python3 tools/b7_golden_gate.py` | **PASSED**（金标 31 + 探针 57：p1 22+1 INFO、p2 27、p3 8+9 INFO；A7 冻结语料中位 **83.554ms**、120-term 长 query 中位 **1.109ms**） |
| 发布门 | `python3 tools/release_gate.py` | **GATE PASSED**（prewarm_1x 343.7ms、22 inputs clean、warm_8k p95 701.7ms、add max 188.46ms、heartbeat 38.9ms、lock_wait p95 6.94ms、prewarm_2x_global 1011.2ms≤6600、`PASS golden_gate(--skip-probes) rc=0`） |

### 5.3 结论
`origin/dev@feac8e5`（及 docs-only `9303a78`）**集成验收 PASS**，可合入 `main` 并进入统一部署：对两个 home（默认 `C:\Users\diphda\AppData\Local\hermes` 与 `...\hermes\profiles\orchestrator`）各跑一次 `plugin/install.py <home> --allow-real`，随后由用户执行一次 gateway 重启；B4 出口门（`p7_b4_post_restart_check.py` live 首样本 + 设计 §8.2 等价口径的冷进程样本）与 #6/#7 部署后 live 核对（两 home manifest 51 条且 == `deploy_files()`、逐文件 sha256 对齐、`.pyd` sha `5f433ee5…ddc949`、首装 `extras=0` 无 `preserve:`/`note:` 行）留部署阶段由 @verifier 执行。

---

## 6. 部署后 live 取证与 B4 出口门（2026-12-31 部署、2027-01-01 重启后）— **verdict = PASS（方案 A 等价口径 3/3）**

### 6.1 部署件独立核对（重启前，只读）
源：`main@ba9a582` 的 `deploy_files()` 51 个 git blob sha256；两个 home（默认 home 与 `profiles/orchestrator`）安装后：
- 两处 `.tal-install-manifest.json` 均 `version==1`、51 条、与 `deploy_files()` 集合及顺序全等、manifest 自身不在 `files` 中；
- 逐文件 sha256：49 个与 `main` blob 逐字节全等；另 2 个（`adapter/topics.py`、`core/obs/__init__.py`）因仓库工作区 `core.autocrlf=true` 以 CRLF 检出，live 字节 == 仓库工作区字节，LF 归一后与 `main` blob 相等 → 非内容偏差；
- 清单外残留 **0**（无 `__pycache__`/`*.pyc` 残留）；`.pyd` sha256 `5f433ee5…ddc949`（541,696 B）== `SHA256SUMS`（90 B、无 CR）；`vendor/jieba/dict.txt` sha256 `7197c321…e12a8`；
- 旧快照 35 文件：16 更新 + 16 新增 + 0 残留；备份 `backups/ledger-pre-batch78-20270101T065342Z/{default,orchestrator}/ledger` 存在；安装 stdout 两次各仅一行 `installed ledger provider -> ...`，无 `preserve:`/`note:` 行（extras=0）。
- 重启前运行中状态未变：旧 PID 35628 仍在跑旧代码；两个 DB 基文件 mtime 未动。

### 6.2 重启与进程
- 用户于本地 2027-01-01 15:52:55 重启 gateway；新进程 **PID 34796**，`Win32_Process.CreationDate = 2027-01-01 15:52:55`（本机 UTC+8）→ **`2027-01-01T07:52:55.464Z`**（`Get-Process.StartTime = 1798789975464 ms`），命令行 `python -m hermes_cli.main gateway run`；旧 PID 35628 已退出；`gateway-starts.log` 末条 epoch `1798789978.075` 对应本次启动。inproc 传输，无独立 service 进程。
- obs 迁移（重启后 gateway 首次打开 store 时幂等完成，未手改 live 库）：`ledger_obs.db` `recall_event` 已含 `tokenizer_branch`（无 NULL 行，旧行 `''`）；`impl/tokenizer_branch` 分布：`('', '') 484` 行（部署前旧数据）+ `('rust', 'bigram') 2` 行（重启后新写）。**`impl='rust'` 已在 live 生效**。

### 6.3 live 重启样本（方案 A 必选项）— round 1
- 方法：`sqlite3.Connection.backup` 以 `mode=ro` 将 live `ledger_obs.db` 快照到隔离 scratch，对快照运行 `tests/acceptance/b7_issue1/p7_b4_post_restart_check.py --restarts 2027-01-01T07:52:55.464Z --rounds-json ...`。
- 结果：`verdict=PENDING`（脚本判定需 ≥3 轮真实重启；按 §8.2 方案 A 只给 1 轮重启是预期，**未伪造重启时间**）；round 1 `ok=true`、`violations=[]`。
- 窗口内非短路 live 记录（`matched_prefix==''`）原始字段：
  | id | ts (UTC) | duration_ms | warm_ready | deadline_hit | cold_start | impl | tokenizer_branch | prepare_ms | tiers_ms | count |
  |---|---|---|---|---|---|---|---|---|---|---|
  | **485**（首条 = 重启后首个真实会话召回） | 2027-01-01T07:54:17.376Z | **2752.117** | **1** | **0** | 1 | rust | bigram | 1036.153 | 1614.695 | 7 |
  | 486 | 2027-01-01T07:55:12.929Z | 790.567 | 1 | 0 | 0 | rust | bigram | 0.113 | 743.207 | 4 |
- 判据：`2752.117 < 7500` ✓、`warm_ready=1` ✓、`deadline_hit=0` ✓、`impl='rust'` ✓、`tokenizer_branch='bigram'` ✓。

### 6.4 生产同构冷进程样本 ×2（§8.2 等价口径）
- 方法：每次独立新进程，用生产网关 venv python（同版本 3.14.9），从**已部署** `plugins/ledger` 经 `register(ctx)` 取 `LedgerProvider`；env 指定 DB/obs 指向 live DB 快照的**私有副本**（`b8_cold_run1` / `b8_cold_run2`，由 6.3 快照拷贝，live 库零写入）；`HERMES_HOME` 指向默认 home（只读 config），`LEDGER_TRANSPORT`/`LEDGER_TOKENIZER_BRANCH` 未设（默认 inproc/bigram）；`initialize(session_id, platform=web, ...)` 后立即首条真实 `prefetch()`（非模板短路查询，含 prewarm worker + obs df worker + 首次 tiered search）；从临时 obs 库读回事件。
  | 样本 | pid | 进程启动 (UTC) | init_ms | prefetch_ms | duration_ms | warm_ready | deadline_hit | cold_start | impl | tokenizer_branch | prepare_ms | tiers_ms | search_ms | count | outcome |
  |---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
  | cold-1 | 2952 | 2027-01-01T07:57:20.329714Z | 10.567 | 1007.814 | **996.945** | **1** | **0** | 1 | rust | bigram | 374.133 | 614.284 | 988.725 | 10 | ok |
  | cold-2 | 29656 | 2027-01-01T07:57:24.720484Z | 11.087 | 1007.976 | **997.805** | **1** | **0** | 1 | rust | bigram | 376.966 | 531.484 | 994.409 | 10 | ok |
- 判据：两条均 `duration_ms < 7500` ✓、`warm_ready=1` ✓、`deadline_hit=0` ✓、`impl='rust'` ✓、`tokenizer_branch='bigram'` ✓。

### 6.5 B4 出口门结论（§8.2 方案 A）
| 来源 | 样本 | duration_ms | warm_ready | deadline_hit | impl | tokenizer_branch | 判定 |
|---|---|---|---|---|---|---|---|
| live-restart | obs id 485（PID 34796） | 2752.117 | 1 | 0 | rust | bigram | PASS |
| cold-process | run1 pid 2952 | 996.945 | 1 | 0 | rust | bigram | PASS |
| cold-process | run2 pid 29656 | 997.805 | 1 | 0 | rust | bigram | PASS |
**3/3 通过**（不降门：仍逐条判 `duration_ms<7500 & warm_ready=1 & deadline_hit=0`，且 `impl='rust'`、`tokenizer_branch='bigram'`，无 `fallback-*`）；live 样本必选项已取得（id 485）。#1 满足关闭条件。

### 6.6 #6 / #3 部署后生效证据
- `hermes memory status`（以两个 home 的 `HERMES_HOME` 分别运行 CLI）：默认 home 与 `profiles/orchestrator` 均输出 `Provider: ledger`、`Plugin: installed ✓`、`Status: available ✓`、`ledger (no setup needed) ← active`，**无空 reason / unavailable 文案**。（注：本机默认 shell 的 `HERMES_HOME` 指向 `profiles/verifier`，该 profile 未配 ledger，单跑会显示 built-in，属预期，非缺陷。）
- gateway 日志自 PID 34796 启动（本地 15:52:55）以来：`gateway.log` 30 行无 ledger 报错；`errors.log` 仅 1 条 `No messaging platforms enabled`；`gateway-stdio.log` 仅既有 `dashboard-auth provider` 归属告警（各 profile 重复注册，与 ledger 无关）+ 2 条 `ledger.provider: memory_write mirror: sync_turn messages truncated`（正常镜像截断告警）；**无 provider unavailable / 空 reason / 加载异常**。
- Rust 内核 live 生效：见 6.2 `impl='rust'` 新行（id 485/486）；两个 home `Status: available ✓` 表明插件整体加载成功（含 `.pyd` attach）。

### 6.7 证据文件（隔离 scratch，不入库）
`b8_live_postinstall_check.{py,log}`、`b8_live/p7_live_round1.{json,log}`、`b8_live/rounds.json`、`b8_cold_first_recall.py`、`b8_cold_run{1,2}.out.json`、`b8_live/memory_status_{default,orch}.log`、`b8_live/ledger_obs_final.db`；`docs/b8_acceptance.md` §4/§5 为分支验收与集成验收报告，`docs/b7_issue1_verdict.md`、`docs/b7_rust_acceptance.md` 为前置验收报告。
