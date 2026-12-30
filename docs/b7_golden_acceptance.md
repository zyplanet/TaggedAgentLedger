# batch7 金标准与独立验收探针（issue #4 + issue #3）— T7-GOLD

@verifier 2026-12-30，分支 `test/b7-golden`（基于 `dev@5dfa01e`）。

## 0. 结论（本轮口径）

- 本轮交付的是**测试与独立探针资产**，不改产品实现代码。
- **Python 基线（本分支 HEAD）**：`tests/golden` 24 passed，`test_b7_cross_impl.py` 4 RED（缺 `core/_backend.py` 与 Rust 制品，按设计显式失败、不 skip）；全量 `pytest tests` = **588 passed / 4 failed**（4 条全是本分支的跨实现 RED，既有用例零回归）。`tests/acceptance/b7_impl/run_all.py` 三个探针在基线上均为 1 条 RED（前置未交付），exit 0。
- **Preview（非验收）**：把本目录 `tests/golden/` 拷进 `feat/b7-rust-kernel@45eda56` 的工作树快照跑，**28/28 全绿**（双分支金标 + 七条语义 + tie 层 + 跨实现逐位一致 + store/tiered `impl=rust`）。探针在该 WIP 上：`p1` 21 PASS / **1 FAIL**（SCHEMA-4d）、`p2` 17 PASS / 2 INFO、`p3` 4 PASS / **1 FAIL**（5000 行建索引 520.8ms ≥ 100ms 门）。→ **T7-RUST 的 `<100ms` 验收标准未达，判 TARGET-OPEN**（dev 报告 §4 亦自认 ~140ms 未达）。

## 1. 交付物

| 路径 | 作用 |
|---|---|
| `tests/golden/corpus.py` | 自包含 fixture 语料（21 篇 + 20 个 query，无外部文件、无随机）：phrase / proximity（119 vs 120 阈值、near/far 布局）/ fuzzy（df 竞争 `gateway`(2) vs `gatewar`(1)、5 字母阈值、转置）/ tie（同文异 id，非字典序插入）/ CJK / 混合 / Latin 变音 / 空与标点 |
| `tests/golden/b7_support.py` | 建索引（`core.retrieval` 冻结参数，可关 phrase/proximity 证明路径真被走到）、`float.hex` 序列化、tie 边界先验、两层比较器 `compare_rankings`、env 固定 |
| `tests/golden/gen_golden.py` | 生成/校验 `golden_v1.json`（`--check` 供 CI） |
| `tests/golden/golden_v1.json` | 冻结金标：每 branch × query 的完整排名（id + `float.hex`）、边界信息与显式 tie 标注、路径标志、coverage 索引 |
| `tests/golden/test_b7_golden.py` | 金标对照（bigram + jieba）、`top_k` 截断=全序前缀、边界层自证（变异必 FAIL）、标注真伪检查 |
| `tests/golden/test_b7_semantics.py` | issue #4 七条语义细点逐条 UT（item 1..7） |
| `tests/golden/test_b7_cross_impl.py` | Python vs Rust 跨实现逐位一致 + store/tiered `impl=rust`（Rust 未交付时显式 RED） |
| `tests/acceptance/b7_impl/{common,p1_impl_schema,p2_fallback,p3_perf_gate,run_all}.py` | #3 独立验收探针（schema/migration、fallback+熔断、按 `impl` 切片性能门） |
| `tools/b7_golden_gate.py` | 发布/CI 挂载点：金标 `--check` + `pytest tests/golden` + `b7_impl/run_all.py` |

### 复跑命令

```bash
# 金标 + 语义 + 跨实现（pytest 解释器：系统 python3，带 jieba 0.42.1 / pytest）
python3 tests/golden/gen_golden.py --check
python3 -m pytest tests/golden -q
# 全量
python3 -m pytest tests -q
# #3 独立探针（可对其它 worktree 跑：B7_REPO_ROOT=<原生路径>）
python3 tests/acceptance/b7_impl/run_all.py
B7_REPO_ROOT=D:/hermes-workspace/wt-b7-rust python3 tests/acceptance/b7_impl/run_all.py
# 发布挂载点（一步串起以上）
python3 tools/b7_golden_gate.py
```

> jieba 分支：`test_b7_golden.py` / `test_b7_cross_impl.py` 在 jieba 不可 import 时**显式失败**而非静默走 bigram（避免假覆盖）；用 Hermes venv `python` 跑时这些用例会报缺 jieba，这是预期，全量 pytest 用 `python3`。

## 2. 金标准与 tie 边界（issue #4 主张一/三）

- **冻结件而非进程内自算**：期望值来自已提交的 `golden_v1.json`（`gen_golden.py --check` 防陈旧；`corpus.py` 改动未重生成会直接 FAIL），避免恒等式自证。
- **逐位口径**：id 顺序 + `float.hex()` 逐位相等；`top_k` 截断必须等于全序前缀。
- **两层断言（claim 3）**：`compare_rankings` 先对 live 与 frozen 各自做边界先验 `boundary_report`（cut 外是否存在与界内末位精确同分候选）：
  - 无 tie → `STRICT`：逐位比 id 与 float 位；
  - 有 tie 且 fixture 带显式标注 → `ANNOTATED-TIE`：标注必须点名 tied ids（不点名即 FAIL），tie 组本身跨 cut 不比（不新造「tie 群包含」口径），tie 组之上位置仍逐位比；
  - 有 tie 无标注 → `TieBoundaryViolation`（拒绝比较 = FAIL，静默降级不合法）。
- **注释真伪**：`golden_v1.json` 里 4+3 个带 tie 的 (branch, query) 标注由生成器按实际边界写入，并有严格（tie-free）边界用例同存（bigram: prox_exact 等；jieba: prox_five_control 等）。
- **比较器有牙**：`test_boundary_layer_has_teeth` / `test_boundary_tie_requires_explicit_annotation` / `test_annotated_tie_prefix_is_still_compared` 用 1 ULP、交换、截短、空集、缺标注、错标注、前缀篡改 7 类正反对照证明会 FAIL；空 expected 只对 fixture 标 `expect_empty` 的 query 接受（无空集 `all()`）。
- **语料覆盖由生成器强制**：`COVERAGE` 里 phrase / no_phrase_after_expand / proximity / fuzzy / tie / cjk / empty_result 每条在**两个分支**都至少命中一次，缺一项生成即报错（当前计数：4/2/8/6/4/6/8）。

## 3. 七条语义细点 UT（issue #4 主张二）

| # | 断言（`tests/golden/test_b7_semantics.py`） | 关键点 |
|---|---|---|
| 1 | `test_item1_tie_break_is_insertion_order_not_id`；`..._after_proximity_boost_keeps_insertion_order` | `(-score, 插入序)`：同文 3 篇 id `z,a,m` → 顺序 z,a,m；proximity 后 tie 仍插入序，且验证 boost 因子 = `base*(1+1.5*1.0)`（hex 相等） |
| 2 | `test_item2_phrasable_ascii_only`；`..._chinese_corpus_gets_no_phrase_or_proximity_bonus`；`..._english_pair_is_indexed_and_boosted` | `_phrasable` ASCII-only；中文 120-token 文档（过长度闸）phrase/prox 开=关，`_pair_postings` 为空；英文相邻对生效、逆序对不生效 |
| 3 | `test_item3_proximity_min_terms_gate_is_five`；`..._doc_length_floor_is_three_windows` | 4 词不触发、5 词触发、`proximity_min_terms` 旋钮即闸值；119/120 token 边界（floor=`window*3`，`>=`）；`proximity_min_doc_tokens` 覆盖闸 |
| 4 | `test_item4_expansion_happens_after_pair_extraction`；`..._after_proximity_distinct` | 错字 `gatewaz timeout` 得命中但 **phrase 开=关**（控制：`gateway timeout` 严格更高）；4 精确+1 错字 → prox 因子必须 = `4/5`（若 distinct 在 expand 后取会成 `5/6`，两值不同且断言 hex 相等） |
| 5 | `test_item5_touch_stats_refreshes_once_after_a_batch_of_writes` | 3 次 `add_document` 期间 0 次真实 refresh、`_stats_stale=True`、`_idf` 空、`_avgdl` 旧值；首查 1 次 refresh、`_avgdl` 与全量 fresh 构建 **hex 相等**、`_idf` 只含查询词；第二查不再 refresh；再写后 `_idf_of` 也触发刷新 |
| 6 | `test_item6_within_one_edit_table`；`_six_letter_floor`；`_df_max_wins_and_equal_df_tie_is_corpus_order` | 编辑距离表（替换/插入/删除/相邻转置 True，非相邻/双替换/长度差 2 False）；5 字母错字不扩展、6 字母扩展；df 大者胜（双向翻转）；同 df 取语料首次出现序（非字典序）；仅追加不替换、去重；非 ASCII 不扩展、`fuzzy=False` 恒等 |
| 7 | `test_item7_latin_fold_table_matches_unicodedata_recomputation`；`..._is_not_duplicated_in_another_implementation` | 用 `unicodedata` **独立重算**折叠表（497 项）与 `b4a_tok._LATIN_FOLD` 全等；`_fold/tokenize` 行为（含 `đ` U+0111 无 NFD 分解的已知边界）；结构性单源门：其它 `.py` 定义折叠表或 `.rs` 出现 fold 表/标记即 FAIL；若存在生成的 fold JSON 制品则必须与 Python 表全等 |

## 4. #3 独立验收探针（`tests/acceptance/b7_impl/`）

- **p1_impl_schema**（`SCHEMA-1..8`）：新库 `impl TEXT NOT NULL DEFAULT ''`；`outcome` CHECK 仍 `('ok','empty','error')` 且无 `template_shortcircuited`；`schema_version=1`；旧 sidecar（`DROP COLUMN impl` + 旧式 INSERT 行）重开自动补列、旧行 `''`、二次重开幂等；`build_event` 写路径值域（非法→`''`、超长截断、六值 round-trip）；`GROUP BY impl` 切片计数；`phase_json` 冻结键集未被 `impl` 污染（`phase_projection` 丢弃）；`ROW_COLUMNS/to_row/row_to_event` 一致；`TieredResult.impl/SearchResult.impl` 透传。
- **p2_fallback**（`FB-*`）：无制品 → `probe=False`、`reason=fallback-import`、Python 路径、命中与 vendor 参考**逐位一致**、**探测不每调用重试**（多次 build/search 只探 1 次）；ABI tag 错 → `fallback-abi`；单次 Rust 异常 → 同请求 Python 重算且 `impl=fallback-error`、命中逐位一致；连续 3 次 → 熔断（`reason=breaker`、一条 WARNING）、第 4 次 `impl=python`；**成功会清零连续计数**（2 错→1 成→2 错仍不熔断）。
- **p3_perf_gate**：确定性合成语料 5000 行 / 1.9M tokens / 10000 行 / 3.8M tokens（与 issue #3 基线 5001 行·1.92M tokens 同量级），ASCII 词表随行数增长（8 词/行，40k→80k）用于观测 O(vocab)；门只取 `impl='rust'` 样本：5000 行建索引 <100ms、120-term 长 query <5ms、`_expand` 1×/2× 不退化（<5ms 且比值 ≤2 或低于计时底噪）；`python`/`fallback-*` 样本单列报数不进达标判定；同时 INFO 报旧 vendor O(vocab) 扫描耗时作对照。

## 5. Preview 数据（`feat/b7-rust-kernel@45eda56`，非正式验收）

| 项 | 结果 |
|---|---|
| `pytest tests/golden -q` | **28 passed**（金标双分支 + 7 语义 + tie 层 + 跨实现逐位一致 + store/tiered `impl=rust`） |
| p1 | 21 PASS / **1 FAIL**：`SCHEMA-4d` 直接构造 `RecallEvent(impl='garbage')` + `insert_event` 会把越界值原样落库（值域校验只在 `build_event`，`to_row/insert_event` 接受任意 ≤18 字符串） |
| p2 | 17 PASS / 2 INFO：`FB-OBS-1` 探测失败时事件 `impl='python'`，`fallback-import/fallback-abi` 只出现在 `backend.reason` |
| p3 建索引 | **FAIL**：5000 行 rust 中位 **520.8 ms**（min 493）≥ 100 ms；Python 臂 1717 ms；10000 行 rust 857.9 ms |
| p3 长 query | PASS：120-term rust 中位 **1.84 ms**（<5 ms；Python 臂 9.1 ms） |
| p3 `_expand` | PASS：rust 0.003 ms；vendor 旧全表扫描同词表 5k **27.1 ms** → 10k **45.7 ms**（O(vocab) 证据） |
| 现网规模对照 | 我的合成语料 165k 词（125.7k CJK bigram + 40k ASCII），dev 报告语料 83k 词 → 两次都未达 <100ms（dev 自测 ~140 ms）；<100ms 门判 **TARGET-OPEN** |

## 6. 需 @designer / @dev 在合同补遗 pin 定的接口点

1. **验收测试钩子**：跨实现双跑需要同进程切换后端。现实现提供 `core._backend.artifact_candidates()` + `backend.probe()` + `reset_backend()`，本套测试按此调用（`test_b7_cross_impl.py`）；建议补遗把这三个名字写成冻结验收接口，或等价给 `force_impl` 参数。
2. **探测失败时的事件 `impl` 取值**：§7.3 值域含 `fallback-import`/`fallback-abi`，但现实现事件记 `python`、原因只在 `backend.reason`（事件层切不出 import vs abi，也看不出 fallback 触发率）。需裁定：事件应写 `fallback-import/abi`，或明确这两值只做进程内原因、事件恒 `python` 并在 health 输出 `reason`。
3. **值域执行边界**：`build_event` 已校验/截断，但 `RecallEvent` 直接构造 + `ObsStore.insert_event` 可落越界值（SCHEMA-4d）。建议 `to_row`/`insert_event` 同校验（或合同写明「写入侧由 build_event 保证」）。
4. **多未知词 `_expand` 的浮点末位**：vendor `_expand` 迭代 `set(terms)`（`PYTHONHASHSEED` 相关），dev 实现改为首次出现顺序（更确定但本就不等于 vendor 的 hash 序）；单 query 多未知词时追加顺序会改变求和顺序，可能差 1 ulp。本套语料每 query ≤1 个未知词，金标 bit-exact；建议合同写明多未知词只断言排序一致 + 分数容差（dev 报告 §5 已列同一发现）。
5. **Latin 折叠表单源结构性门**：本套按「tokenize 留 Python → Rust 侧不得出现 fold 表」实现（`.rs` 命中 fold 表即 FAIL；若给生成的 JSON 表则须与 Python 全等）。需确认此口径。
6. **`<100ms` 性能门**：45eda56 未达（自测 ~140ms；本探针合成语料 520.8ms），判 TARGET-OPEN。要么 dev 按报告 §4 两组优化续做，要么 designer 重新裁定门限与语料口径（需写明语料 token 数/词表规模，避免不同语料下数字不可比）。
