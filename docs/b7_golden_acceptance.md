# batch7 金标准与独立验收探针（issue #4 + issue #3）— T7-GOLD

@verifier 2026-12-30，分支 `test/b7-golden`（已合入 `dev@4fe11e1`，含合同 `issues/batch7_issue1.md`）。

## 0. 结论（最新）

- **Python 基线（本分支 HEAD，无 Rust 后端）**：`tests/golden` **24 passed + 7 RED**（`test_b7_cross_impl.py` 的跨实现用例按设计显式失败：缺 `core/_backend.py`/制品，不 skip；多未知词 + str 入口等价性用例同样 RED）；全量 `pytest tests` = 588 passed / 7 failed（7 条全是本分支跨实现 RED，既有用例零回归）；`tests/acceptance/b7_impl/run_all.py` 三探针各 1 条 RED（前置未交付，exit 0）。
- **Preview（非验收；`feat/b7-rust-kernel@60ea9ce` 快照）**：`pytest tests/golden` = **29 passed + 2 RED**（双分支金标 + 七条语义 + tie 层 + 跨实现逐位一致 + store/tiered `impl=rust` + 多未知词首现序全绿；2 条 RED = 合同 A7 补遗的 `str` token 入口等价性，`60ea9ce` 尚未实现——`build_index` 把 `str` 按字符 `list()` 成单字符 token，df 实测 `{'e':18} != {'e':1}`）。探针：**p1 22 PASS / 0 FAIL**、**p2 27 PASS / 0 FAIL**（含 A4 事件 `impl` 取值链、A5 值域写入侧、A1 空白 token 拒绝）、**p3 7 PASS / 1 FAIL**。
- **唯一未达项 = A7 性能门**：冻结语料（5000 行 / 1.9M tokens / 110,000 distinct）rust 臂独立子进程中位 **112.8ms**（复跑 114.1ms；样本 `[113.1, 110.5, 122.0, 112.7, 112.8]`）**≥100ms 门 → T7-RUST 判 TARGET-OPEN**（dev 自报隔离进程 124–127ms，同向）。长 query 120 terms 中位 1.09ms PASS、`_expand` 0.001ms PASS（对比 vendor 旧全表扫描 27–46ms）。
- 合同 A2/A4/A5/A6/A7-M 的接口口径已按 `issues/batch7_issue1.md` 落地到本套测试/探针（§7 逐条对照）。

## 1. 交付物

| 路径 | 作用 |
|---|---|
| `tests/golden/corpus.py` | 自包含 fixture 语料（21 篇 + 20 query，无外部文件、无随机）：phrase / proximity（119 vs 120 阈值、near/far 布局）/ fuzzy（df 竞争 `gateway`(2) vs `gatewar`(1)、5 字母阈值、转置）/ tie（同文异 id，非字典序插入）/ CJK / 混合 / Latin 变音 / 空与标点 |
| `tests/golden/b7_support.py` | 建索引（`core.retrieval` 冻结参数，可关 phrase/proximity 证明路径真被走到）、`float.hex` 序列化、tie 边界先验、两层比较器 `compare_rankings`、env 固定 |
| `tests/golden/gen_golden.py` | 生成/校验 `golden_v1.json`（`--check` 供 CI） |
| `tests/golden/golden_v1.json` | 冻结金标：每 branch × query 的完整排名（id + `float.hex`）、边界信息与显式 tie 标注、路径标志、coverage 索引 |
| `tests/golden/test_b7_golden.py` | 金标对照（bigram + jieba）、`top_k` 截断=全序前缀、边界层自证（变异必 FAIL）、标注真伪检查 |
| `tests/golden/test_b7_semantics.py` | issue #4 七条语义细点逐条 UT（item 1..7） |
| `tests/golden/test_b7_cross_impl.py` | Python vs Rust 跨实现逐位一致 + store/tiered `impl=rust` + 多未知词首现序/容差（Rust 未交付时显式 RED） |
| `tests/acceptance/b7_impl/perf_corpus.py` | 冻结 gate 语料生成器（5000 行 / 1.9M tokens / 110k distinct，自带带宽断言；10000 行=2×；`build_stress_corpus` 165k 词表 STRESS-INFO） |
| `tests/acceptance/b7_impl/{common,p1_impl_schema,p2_fallback,p3_perf_gate,run_all}.py` | #3 独立验收探针（schema/migration/值域、fallback+熔断+事件 `impl`、A7-M 子进程分臂性能门） |
| `tools/b7_golden_gate.py` | 发布/CI 挂载点：金标 `--check` + `pytest tests/golden` + `b7_impl/run_all.py` |
| `docs/b7_golden_acceptance.md` | 本报告 |

### 复跑命令

```bash
# 金标 + 语义 + 跨实现（pytest 解释器：系统 python3，带 jieba 0.42.1 / pytest）
python3 tests/golden/gen_golden.py --check
python3 -m pytest tests/golden -q
python3 -m pytest tests -q
# #3 独立探针（对其它 worktree 跑用 B7_REPO_ROOT=<原生路径>）
python3 tests/acceptance/b7_impl/run_all.py
B7_REPO_ROOT=D:/hermes-workspace/wt-b7-rust python3 tests/acceptance/b7_impl/run_all.py
# 发布挂载点
python3 tools/b7_golden_gate.py
```

> jieba 分支：`test_b7_golden.py` / `test_b7_cross_impl.py` 在 jieba 不可 import 时**显式失败**而非静默走 bigram。

## 2. 金标准与 tie 边界（issue #4 主张一/三）

- **冻结件而非进程内自算**：期望值来自已提交的 `golden_v1.json`（`gen_golden.py --check` 防陈旧；`corpus.py` 改动未重生成直接 FAIL）。
- **逐位口径**：id 顺序 + `float.hex()` 逐位相等；`top_k` 截断必须等于全序前缀。
- **两层断言（claim 3）**：`compare_rankings` 先对 live 与 frozen 各自做边界先验 `boundary_report`：
  - 无 tie → `STRICT`：逐位比 id 与 float 位；
  - 有 tie 且 fixture 带显式标注 → `ANNOTATED-TIE`：标注必须点名 tied ids（不点名即 FAIL），tie 组本身跨 cut 不比，tie 组之上位置仍逐位比；
  - 有 tie 无标注 → `TieBoundaryViolation`（拒绝比较 = FAIL，静默降级不合法）。
- **注释真伪**：`golden_v1.json` 里 4(bigram)+3(jieba) 个带 tie 的 (branch, query) 标注由生成器按实际边界写入，并有严格（tie-free）边界用例同存。
- **比较器有牙**：`test_boundary_layer_has_teeth` / `test_boundary_tie_requires_explicit_annotation` / `test_annotated_tie_prefix_is_still_compared` 用 1 ULP、交换、截短、空集、缺标注、错标注、前缀篡改 7 类正反对照证明会 FAIL；空 expected 只对 fixture 标 `expect_empty` 的 query 接受（无空集 `all()`）。
- **语料覆盖由生成器强制**：`COVERAGE` 里 phrase / no_phrase_after_expand / proximity / fuzzy / tie / cjk / empty_result 每条在**两个分支**都至少命中一次（当前计数 4/2/8/6/4/6/8）。

## 3. 七条语义细点 UT（issue #4 主张二）

| # | 断言（`tests/golden/test_b7_semantics.py`） | 关键点 |
|---|---|---|
| 1 | `test_item1_tie_break_is_insertion_order_not_id`；`..._after_proximity_boost_keeps_insertion_order` | `(-score, 插入序)`：同文 3 篇 id `z,a,m` → 顺序 z,a,m；proximity 后 tie 仍插入序，boost 因子 = `base*(1+1.5*1.0)`（hex 相等） |
| 2 | `test_item2_phrasable_ascii_only`；`..._chinese_corpus_gets_no_phrase_or_proximity_bonus`；`..._english_pair_is_indexed_and_boosted` | `_phrasable` ASCII-only；中文 120-token 文档（过长度闸）phrase/prox 开=关，`_pair_postings` 为空；英文相邻对生效、逆序对不生效 |
| 3 | `test_item3_proximity_min_terms_gate_is_five`；`..._doc_length_floor_is_three_windows` | 4 词不触发、5 词触发、`proximity_min_terms` 旋钮即闸值；119/120 token 边界（floor=`window*3`，`>=`）；`proximity_min_doc_tokens` 覆盖闸 |
| 4 | `test_item4_expansion_happens_after_pair_extraction`；`..._after_proximity_distinct` | 错字 `gatewaz timeout` 得命中但 phrase 开=关（控制：`gateway timeout` 严格更高）；4 精确+1 错字 → prox 因子必须 = `4/5`（后取值会成 `5/6`，hex 不等）。**与合同 A3 一致**：pair 与 distinct 都在 expand 之前，扩展词不进两者 |
| 5 | `test_item5_touch_stats_refreshes_once_after_a_batch_of_writes` | 3 次 `add_document` 期间 0 次真实 refresh、`_stats_stale=True`、`_idf` 空、`_avgdl` 旧值；首查 1 次 refresh、`_avgdl` 与全量 fresh 构建 hex 相等、`_idf` 只含查询词；第二查不再 refresh；再写后 `_idf_of` 也触发刷新 |
| 6 | `test_item6_within_one_edit_table`；`_six_letter_floor`；`_df_max_wins_and_equal_df_tie_is_corpus_order` | 编辑距离表；5 字母错字不扩展、6 字母扩展；df 大者胜（双向翻转）；同 df 取语料首次出现序；仅追加不替换、去重；非 ASCII 不扩展、`fuzzy=False` 恒等 |
| 7 | `test_item7_latin_fold_table_matches_unicodedata_recomputation`；`..._is_not_duplicated_in_another_implementation` | unicodedata 独立重算 497 项表与 `b4a_tok._LATIN_FOLD` 全等；结构单源门：其它 `.py` 定义折叠表或 `.rs` 含 fold 表/标记即 FAIL；生成的 fold JSON 制品须与 Python 表全等。**与合同 A6 一致** |

多未知词（合同 A2，`test_b7_cross_impl.py::test_multi_unknown_expand_first_appearance_order_and_parity`）：语料里 2 个 6+ 字母未知词 `gatewaz→gateway`、`routex→router`（各在 1 编辑内且有更低 df 竞争词 `gatewar`/`routem`）；断言两实现 `_expand` 均为**首现序**（正向与反序 query 都断言）、每未知词选中词与单未知词展开一致、扩展集合相同、排名 id 顺序相同、分数 `rtol≤1e-12`（不写 bit-exact）。金标主集保持每 query ≤1 未知词。

## 4. #3 独立验收探针（`tests/acceptance/b7_impl/`）

- **p1_impl_schema**（`SCHEMA-1..8`）：新库 `impl TEXT NOT NULL DEFAULT ''`；`outcome` CHECK 仍 `('ok','empty','error')` 且无 `template_shortcircuited`；`schema_version=1`；旧 sidecar（`DROP COLUMN impl` + 旧式 INSERT 行）重开自动补列、旧行 `''`、二次重开幂等；`build_event` 写路径值域（非法→`''`、超长截断、六值 round-trip）；`GROUP BY impl` 切片计数；`phase_json` 冻结键集未被污染；`ROW_COLUMNS/to_row/row_to_event` 一致；`TieredResult.impl/SearchResult.impl` 透传；**A5**：`RecallEvent(impl='garbage')` 经 `to_row`/`insert_event` 落库读回 `''` 且合法 `'rust'` 保留（`SCHEMA-4d`）。
- **p2_fallback**（`FB-*`，27 项）：无制品 → `probe=False`、`reason=fallback-import`、traced impl 与**事件链**（`tiered_search.impl → build_event.impl → recall_event.impl`）均为 `fallback-import`；探测不每调用重试；ABI tag 错 → `fallback-abi`（同链）；**A4** 单次 Rust 异常 → 同请求 Python 重算且命中逐位一致、`impl=fallback-error`；连续 3 次熔断（WARNING）后每个事件 `fallback-error`；成功清零连续计数；**A1/A4** 含空白 token（space/tab/newline）被 `token_blob` 拒 `ValueError` → `build_kernel` 计一次连续错误、退回 Python 索引且事件 `fallback-error`、命中与参考逐位一致；`health()["impl"]` 分布与 fallback 触发率 `(import+abi+error)/有 impl 事件`（3/5=0.6）及 `render_health` 行。
- **p3_perf_gate**（**A7-M**）：每臂独立子进程（新解释器、只 import `core`+冻结语料生成器、语料进程内生成）；1 warmup + 5 次计时 `retrieval.build_index` 取中位判 `<100ms`；长 query（120 terms）与 `_expand` 在 build 进程内测；`python` 臂另起子进程同协议只报数；`STRESS-INFO`（165k 词表）与 2× 语料只报数；门只取 `impl='rust'` 样本（rust 臂 impl 分布非全 `rust` 直接 FAIL）。

## 5. Preview 数据（`feat/b7-rust-kernel@60ea9ce`，非正式验收）

| 项 | 结果 |
|---|---|
| `pytest tests/golden -q` | **29 passed + 2 RED**（str 入口等价性待 A7 续做 ①） |
| p1 | **22 PASS / 0 FAIL / 1 INFO**（`SCHEMA-4d` 已按 A5 改断言并绿；`normalize_impl` 存在） |
| p2 | **27 PASS / 0 FAIL**（`FB-OBS-1a..1d` 事件链四态全绿；`FB-BUILD-1..3` 绿；health 分布/触发率绿） |
| p3 冻结语料 5000 行 | **FAIL**：rust 独立子进程中位 **112.76 ms**（样本 `[113.07, 110.49, 121.95, 112.67, 112.76]`）；复跑 **114.07 ms**（`[111.29, 111.75, 128.49, 114.07, 114.60]`）。语料：5000 行 / 1,900,000 tokens / 110,000 distinct |
| p3 长 query | PASS：120 terms 中位 **1.09 ms**（复跑 1.14 ms）；python 臂 19.9 ms（INFO） |
| p3 `_expand` | PASS：1× 0.0014 ms / 2× 0.0013 ms（计时底噪下）；typo 展开 `['bababa']` |
| p3 2× / STRESS-INFO | 2× rust 建索引 195.0 ms；stress-rust 134.1 ms；stress-python 2089.6 ms；python 1× 2035.7 ms（均 INFO，impl 标签见日志 `{'rust': 12, 'fallback-import': 8}`） |

## 6. 合同接口点落位（原 §6 已全部被 `issues/batch7_issue1.md` 采纳）

| 原要点 | 合同条款 | 验收资产落位 |
|---|---|---|
| 测试钩子 `artifact_candidates/probe/reset_backend` | A1 | `test_b7_cross_impl.py`、`p2`、`p3` 子进程均用；不依赖 `force_impl` |
| 探测失败原因入事件 `impl` | A4 | `p2` `FB-OBS-1a/1b/1c/1d` + `FB-OBS-2` |
| 值域写入侧执行（`build_event/to_row/insert_event`） | A5 | `p1` `SCHEMA-4a..4d` |
| 多未知词首现序 + 容差断言 | A2 | `test_b7_cross_impl.py::test_multi_unknown_expand_first_appearance_order_and_parity` |
| Latin 折叠单源结构门 | A6 | `test_b7_semantics.py::test_item7_...is_not_duplicated...` |
| 性能门 `<100ms` + 冻结语料 + 独立子进程协议 | A7 / A7-M | `perf_corpus.py`（自带带宽断言）+ `p3` 子进程分臂 |

## 7. 当前遗留（待 @dev / @designer）

1. **A7 `<100ms` 未达（唯一性能 FAIL）**：冻结语料 rust 隔离进程中位 112.8–114.1 ms。合同 A7 续做两项（① `build_index` 接受 `str` token 串跳过 join；② 词表合并哈希分区并行）尚未在 `60ea9ce` 落地；`60ea9ce` 落在 110k 词冻结语料上比 dev 自测（165k 压力语料 124ms）快 10ms 左右，但距 100ms 仍差 ~13ms。
1b. **A7 补遗 `str` 入口等价性 RED（2 条）**：`test_b7_cross_impl.py::test_list_and_str_token_entries_are_equivalent[bigram|jieba]` 在 `60ea9ce` 上显式失败（`str` 被 `list()` 成单字符 token），待 ① 落地后转绿；测试同时断言 list 入口的空白 token 仍被 A1 拒绝，并按 designer 口径补「`	`/`
`/``/``/`` 混用分隔的 str 与 `str.split()` 结果等价」（两臂 df/排名逐位一致）。
1c. **判门入口固定为 list（designer 2026-12-30 口径）**：A7-M 的 `<100ms` 只认冻结语料** list 入口**（`p3` 现状，5+1 原始样本，gate 语料由 `perf_corpus.py` 进程内生成）；`str` 入口是生产 store 路径优化（省 join），**不进判门**，只在 `test_list_and_str_token_entries_are_equivalent` 里做等价性断言；p3 不报 str 入口数字（如需可在验收报告单列 INFO）。
2. **A7-M 测法注意**：我的 p3 每个子进程独立生成语料（~0.4s，不计时）+ 1 warmup + 5 计时，中位稳定（两次 112.8 / 114.1 ms，波动 ±1%）；正式验收将用 @dev 合入 `test/b7-golden` 后的最终 sha 重跑同一协议。
3. 正式验收流程：@dev 合入 `test/b7-golden` 后给最终 sha → 我在独立 worktree（detach 到该 sha + merge `test/b7-golden`）跑 `python3 -m pytest tests -q`、`python3 tools/b7_golden_gate.py`、`python3 tests/acceptance/b7_impl/run_all.py` 与 `tools/release_gate.py`，逐条 verdict。
