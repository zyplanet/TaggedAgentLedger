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
