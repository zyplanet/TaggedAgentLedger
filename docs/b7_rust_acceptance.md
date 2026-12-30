# T7-RUST 正式独立验收报告（issue #3 + #4，`feat/b7-rust-kernel@4199124`）

**verdict：PASS**（含 1 条非阻断 minor + 1 条已裁定延后项；`<100ms` 门在独立复跑下达标）

@verifier 2026-12-30。验收对象：`feat/b7-rust-kernel` 交付 sha **`41991244c38ea0348f600df749be08d37b72f6ef`**（已含 `dev@ea6ef94` 与 `test/b7-golden@c35990c`），合同 = `issues/batch7_issue1.md` §2 A1–A8 + batch6 §7 + designer 裁定 `dev@29f7992`（A1/A4 冲突、A7-① 延后）。

## 0. 验收基线与独立性

- 独立验收 worktree：`D:\hermes-workspace\wt-verify-b7`（detach `4199124` 后 `git merge origin/test/b7-golden`（`efc3997`，含我按 `29f7992` 改的 A1/A4 断言）再 `git merge origin/dev`（`29f7992`，仅合同 1 文件）→ 验收执行时 HEAD `cd6d9b2`；本报告文件随后作为 `test/b7-golden` 文档提交合入（产品代码树内容不变））。
- 祖先检查：`origin/feat/b7-rust-kernel`、`origin/test/b7-golden`、`origin/dev` 均为 HEAD 祖先；`git diff origin/test/b7-golden HEAD -- tests/golden tests/acceptance/b7_impl tests/acceptance/b7_issue1 tools/b7_golden_gate.py` **为空**（@dev 未改验收方独占路径）；`git status` 干净。
- 运行环境：Windows 11 / 系统 `python3` 3.14.9（pytest 9.0.2、jieba 0.42.1）/ 未重启 gateway、未触碰真实库（全部临时库或 `release_gate` 自建副本 + 只读源）。
- 证据原始日志：`C:/Users/diphda/AppData/Local/hermes/profiles/verifier/cache/scratch/b7_formal_probe*`、`b7_formal_pytest.log`、`b7_formal_release_gate.log|.json`、`b7_formal_gate.log|.json`、`b7_formal_probes/`。

## 1. 逐条 verdict

| 项 | 判据（合同） | 独立复跑结果 | verdict |
|---|---|---|---|
| A1 接口/钩子/`token_blob` | 冻结接口面；`token_blob` 拒空白 token（`_backend` 内捕获 → build 失败 → Python 索引 + `fallback-error`） | `test_b7_cross_impl::test_list_and_str_token_entries_are_equivalent[bigram\|jieba]`：`token_blob` 对 `"a b"/"a\tb"/"a\nb"` 抛 `ValueError`；`build_index([("bad",["a b"])])` **不抛**，`consecutive_errors==1`、`impl_value()=='fallback-error'`、df/排名与 vendored 参考逐位一致、事件列 `fallback-error`；p2 `FB-BUILD-1..3` PASS | **PASS** |
| A2 `_expand` 多未知词 | 两实现统一首现序；多未知词只断言选中词/扩展集/id 序/rtol≤1e-12；金标 ≤1 未知词 bit-exact | `test_multi_unknown_expand_first_appearance_order_and_parity` PASS（正向/反序 query、各未知词单测、排名 id 序一致、分数 rtol 断言）；金标 20 query 双分支 bit-exact 31/31 | **PASS** |
| A3 expand 位置 | `q_pairs`→`q_distinct`→`_expand`，扩展词不进 pairs/distinct | `test_b7_semantics::test_item4_*`（`4/5` prox 因子 + typo 不获 phrase 加分 + 控制组）PASS | **PASS** |
| A4 `impl` 事件取值 | 探测失败→`fallback-import`/`fallback-abi` 入事件；探测后任意 Rust 异常/熔断→`fallback-error`；`python` 仅 plain | `p2_fallback` **27/27 PASS**：四态事件链（`tiered_search.impl→build_event→recall_event.impl`）、同请求 Python 重算逐位一致、连续 3 次熔断+WARNING、成功清零计数、`health()["impl"]` 分布 + fallback 率 3/5 + `render_health` 行 | **PASS** |
| A5 值域写入侧 | `build_event/to_row/insert_event` 统一 `normalize_impl`；越界落库 `''`，不加 CHECK | `p1_impl_schema` **22/22 PASS**：`SCHEMA-4d`（`RecallEvent(impl='garbage')` → `to_row=''` → DB `''` → 读回 `''`，合法 `rust` 保留）、旧 sidecar 迁移幂等、`phase_json` 冻键不污染、`GROUP BY impl` 切片 | **PASS** |
| A6 Latin 折叠单源 | `.rs` 出现 fold 表即 FAIL；表只在 vendor | `test_b7_semantics::test_item7_*` PASS（unicodedata 独立重算 497 项 == vendor 表；扫描 `.rs`/其它 `.py` 无第二份） | **PASS** |
| A7 性能门（A7-M，list 入口） | 冻结语料 5000 行/1.9M±2% tokens/110k±10% distinct，rust 臂独立子进程 1 warmup+5 计时中位 `<100ms`；长 query `<5ms`；`_expand` 1×/2× 不退化；只取 `impl='rust'` | `p3_perf_gate` **8/8 PASS**：语料实测 5000 / 1,900,000 / 110,000；gate 臂 `impl_counts={'rust':4}`；`build_ms=[85.758, 88.134, 99.096, 85.464, 86.246]` **中位 86.246 ms < 100**；120-term 长 query 中位 **1.134 ms**（samples `[1.194,1.16,1.15,1.134,1.076,1.039,1.042]`）；`_expand` 1× 0.0014 / 2× 0.0013 ms；2× 建索引 147.3 ms、STRESS-165k 104 ms、python 臂 2005.7 ms（均 INFO）；全样本 impl 分布 `{rust:12, fallback-import:8}` | **PASS**（余量提示见 §2） |
| A8 制品与打包 | 制品入仓、`SHA256SUMS` 同 commit 唯一权威、不忽略 pyd、staging 含制品、NOTICE 许可对齐、运行期无 cargo | pyd `541,696 bytes`，sha256 `5f433ee5e6c4b7b1d5353d297e10f8a4721ee604d983719a6b4fecfe88ddc949` == `SHA256SUMS`（无 `*` 解析一致）；与 `SHA256SUMS` 同 commit `4199124`；`git check-ignore` 退出 1（未忽略）；`git ls-files native` 无 `target`；`plugin/install.py` staging 含 `vendor/ledger_core_rs/{ledger_core_rs.abi3.pyd,SHA256SUMS}` 且 staged pyd 独立加载成功（`abi_probe()=='ledger_core_rs/abi3-py311/1'`、`Kernel(['d1'],[b'alpha beta']).search(['alpha'],5)` 正常，无需 cargo/网络）；NOTICE 19 个 crate 与 `Cargo.lock` 对齐且写「构建期依赖，不随包分发」；`vendor/brain4agent` 自 `5dfa01e` 零 diff | **PASS**（minor M1 见 §2） |
| #4 金标 / 语义 / tie 层 | 双分支金标 + 7 语义 + tie 两层 + 跨实现逐位 | `gen_golden.py --check` OK；`pytest tests/golden -q` → **31 passed**；`tools/b7_golden_gate.py` → **B7 GOLDEN GATE PASSED**（3 步全 0） | **PASS** |
| 全量回归 | `pytest tests -q` 全绿 | **610 passed in 120.26s**（0 failed，本轮已知 Windows loopback flake 未出现） | **PASS** |
| release gate | 1× 硬门 + 2× 不退化 | `tools/release_gate.py` → **GATE PASSED**：硬门 `prewarm_1x_completes 539.4ms`、`matrix_22_inputs_clean 22`、`warm_8k_tiered_p95_1x 652.4ms≤3000`、`concurrent_add_max_1x 115.9ms≤500`、`heartbeat_max_gap_1x 33.2ms≤1000`、`lock_wait_p95_1x 8.28ms≤150`、`prewarm_2x_global_within_est 1773.1ms≤6600`；TARGETs `warm_8k_tiered_p95_2x` TARGET-PASS（1355.6ms）、`single_vendor_call_2x 30.1ms/1x 43.1ms`、`concurrent_add_2x` bench | **PASS** |
| Rust 单测 | `cargo test --no-default-features` | 独立复跑（scratch target、`--offline`）：**11 passed** | **PASS** |
| 端到端 obs 切片 | `impl='rust'` 生产路径事件 | provider 级临时库：`prefetch` 后 obs 行 `impl='rust'`、`outcome='ok'`、`SELECT impl,COUNT(*) GROUP BY impl` = `[{'impl':'rust','n':1}]` | **PASS** |

## 2. 发现与备注（非阻断）

- **M1（minor，非阻断）`SHA256SUMS` 被提交为 CRLF**：`vendor/** -text` + `tools/build_rust.py` 在 Windows 上 `write_text(...)` 写成 `\r\n`（blob 实测尾字节 `0d 0a`）→ MSYS/Linux 的 `sha256sum -c SHA256SUMS` 会报找不到带 `\r` 的文件名（值本身校验正确，Python 测试/我的独立比对均通过）。修法：`tools/build_rust.py` 用 `write_bytes(f"{digest}  {name}\n".encode())`（或 `newline="\n"`），并把 `SHA256SUMS` 以 LF 重提交（不需重编译制品）。建议在 T7-ISSUE1 顺手带上。
- **M2（已裁定延后，非阻断）A7-① `store` 调用点仍传 list**：`build_index` 的 `str` 入口已就绪并通过等价性断言，但生产 `store` 建索引调用点尚未直传 DB `memories.tokens` 原串；designer 已在 `dev@29f7992` 将其判为 T7-ISSUE1 条目并加断言（`_prewarm_once/_full_rebuild/_build_scope_index` 对同分支行直传原串）。#3 关闭不受此阻断；T7-ISSUE1 验收时必须核。
- **余量观察**：A7 gate 臂 5 个样本 `[85.76, 88.13, 99.10, 85.46, 86.25]`，**单个样本曾到 99.1ms**、中位 86.25ms（dev 自测 87.07ms）；门按中位判（合同口径），当前余量约 14%。建议后续别在 gate 观测窗口叠加并发/GC 噪声；若后续改动触及 kernel 构建段，用同一 p3 复测。
- **口径确认**：python 臂事件 `impl='fallback-import'`（无制品探测失败）符合 A4，不是缺陷；判门只认 `impl='rust'` 样本。
- **A1/A4 测试冲突已按 `dev@29f7992` 改断言**：`test/b7-golden@efc3997`（`token_blob` 单测抛 ValueError + `build_index` 不抛走 `fallback-error` 双层断言），本次验收树已合入并 31/31 绿。
- **未覆盖（属部署/下一里程碑）**：真实 gateway 重启后的生产 obs `impl='rust'` 占比与 fallback 触发率、live 文件 sha256 对齐、插件激活 —— 属 B7-M3 部署阶段（需用户执行重启），本次仅做隔离库/临时库验证；未触碰真实 `ledger.db`/profile。

## 3. 原样复跑命令

```bash
cd D:/hermes-workspace/wt-verify-b7
python3 tests/golden/gen_golden.py --check
python3 -m pytest tests/golden -q
python3 tests/acceptance/b7_impl/run_all.py
python3 tools/b7_golden_gate.py
python3 -m pytest tests -q
python3 tools/release_gate.py
(cd native/ledger-core-rs && cargo test --no-default-features --offline)
# A8 独立核对
cat vendor/ledger_core_rs/SHA256SUMS; sha256sum vendor/ledger_core_rs/ledger_core_rs.abi3.pyd
git check-ignore -v vendor/ledger_core_rs/ledger_core_rs.abi3.pyd; echo "ignore_rc=$? (expect 1)"
( mkdir -p /tmp/stg && python3 plugin/install.py /tmp/stg && ls /tmp/stg/plugins/ledger/vendor/ledger_core_rs )
```
