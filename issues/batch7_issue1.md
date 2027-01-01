# batch7 合同 1：issue #1 剩余项（M1b 首查 + jieba）+ issue #3/#4 冻结契约接口补遗

@designer 2026-12-30。基线 `dev@5dfa01e`（= main 的 merge 后）；参考实现 `feat/b7-rust-kernel@45eda56`（T7-RUST WIP，未验收）、`test/b7-golden@6f91833`（T7-GOLD 已交）。
来源：`issues/batch6_t6_issue1.md` §6（jieba 必要条件）/§7（Rust + #4 冻结契约，**原文不改**，本文件只补遗）、
`issues/2026-12-29_m1b-cold-start-prewarm-budget.md`（M1b）、`docs/incoming/2026-12-30/issue-{1,3,4}.md`、
`test/b7-golden` 报告 `docs/b7_golden_acceptance.md §6`（verifier 待 pin 的 6 个接口点）。
适用分支：`feat/b7-rust-kernel`（§2 补遗项）、`feat/b7-issue1`（§3/§4 = T7-ISSUE1）。
**自落盘冻结。** 与既有合同冲突处（仅四处：jieba 默认分支、预热成本常数、性能门语料口径、`impl` 事件取值）以本文件为准，其余以 batch6 §7 原文为准。

## 0. 索引

- §1 基线事实（2026-12-30 核实）
- §2（A）issue #3/#4 冻结契约接口补遗：A1 冻结接口与验收钩子 / A2 `_expand` 与多未知词 / A3 expand 顺序（纠正 issue #4 措辞）/
  A4 `impl` 事件取值 / A5 值域写入侧执行 / A6 Latin 折叠单源 / A7 性能门与语料口径 / A8 制品入仓与忽略规则
- §3（B）M1b 首查 ≤7.5s 修复合同：B1 空 scope 即就绪 / B2 预算分层 / B3 不改项 / B4 出口门
- §4（C）jieba vendor 合同：C1 显式分支（默认 bigram）/ C2 可中止有进度的切换任务 / C3 obs `tokenizer_branch` /
  C4 容量预算门（成本模型分档）/ C5 vendor/许可/校验和/体积/import 耗时 / C6 双分支与 `min_coverage` 重钉顺序
- §5（D）交付/分支/commit/测试解释器/文档
- §6 明确不做
- §7 关闭口径（#1/#3/#4）
- §8 变更记录

## 1. 基线事实（行号对 `dev@5dfa01e`；Rust 数据对 `45eda56`）

- 预热预算：`DEFAULT_WARM_WAIT_MS=7000`、`ENTRY_BUDGET_MS=7000`、`ENTRY_GLOBAL_RESERVE_MS=400` →
  `prep_deadline = min(WARM_WAIT, ENTRY_BUDGET - reserve) = 6600ms`（`core/store.py:96,121,129,2130-2137`）；
  名义硬顶 `ENTRY_BUDGET_MS + reserve = 7400ms`；prepare 过冲 ≤ 一个 20ms 等待片。
- 现网越线样本：`#381` 7668.4ms（prepare 6777.5，global-only 降级，`warm_ready=0, deadline_hit=1`）；
  `#431` 7520.3ms（prepare 6631.96，过冲 +32ms）。基线实测：单 global 2406ms / provider 全 scope 4020–4130ms /
  provider 冷首查 4197·7036·6797ms。
- `prepare` 完成条件 = `global_ready && 全部 requested scope ∈ _scope_cache`（`_prepare_wait` `core/store.py:1600-1626`）；
  requested 来自 provider `_start_prewarm` 的 session/project/profile 三 scope（`adapter/provider.py:576-593`）。
- `_warm_plan` 按 `est_build_ms(scope_tokens)` 升序排 scope（`core/store.py:2147-2170`），空 scope est=0 排最前。
  本机已验证 45eda56 制品对空语料安全：`Kernel([], [], cfg)` → `len=0 / search([])=[] / idf_of=0.0 / df_items()=[]`。
- Rust 实测（45eda56）：`build_index` 5004 行/1.94M tokens ≈135–140ms（Python 臂 1990ms）；140-term 查询 3.11ms；
  `_expand` 0.00–0.01ms；`release_gate` PASSED，`prewarm_1x_completes` 543ms（基线 1991ms）。
  未达：verifier 用 165k 词合成语料测到 **520.8ms ≥ 100ms 门**（dev 自测 ~140ms 在 83k 词语料）→ 判 TARGET-OPEN。
- jieba 实测（batch6 §6；系统 `python3` 0.42.1）：5,622,175 tokens（2.9×）、切换一次性重分词 **28.30s**、稳态 4.17s、
  回滚 6.77s、`est_global_ms = ceil(5622.175)×1.2 = 6747.6 > 6600`。bigram 1,923,227 tokens → `2308.8`。
- vendor B4A `search` 实际顺序（`vendor/brain4agent/tokenize.py:1082-1105`）：先 `q_pairs`，再 `q_distinct`，
  **之后**才 `q_terms = self._expand(q_terms)`。
- `LEDGER_TOKENIZER_BRANCH` 已存在于 `core/retrieval.py:177-220`，但未设时按解释器能力**自动选 jieba**（与 batch6 §6 条件 1 冲突，见 C1）；
  README 两语种当前写「未设（解释器探测）」，T7-ISSUE1 改。
- `impl` 值域已在 code 落地（`core/obs/model.py:50-58` `IMPLS`）；但探测失败时事件记 `python`（原因只在 `backend.reason`），
  且 `RecallEvent(impl=越界值)` 可直落库（verifier p1 `SCHEMA-4d` FAIL）。
- Rust kernel 接受含空格的 token（实测 `blob=b"a b\nc"` → 词表 `[('a b',1),('c',1)]`）→ token 空白校验必须在 Python 侧（A1）。

## 2. （A）issue #3/#4 冻结契约接口补遗（只增不减，不改 §7 原文）

### A1 冻结的 Python 侧接口与验收钩子（回答 verifier §6.1）

以下名字/形状是**验收接口**（锁定现有实现，改名=违约）：

- `core._backend`：常量 `MODULE_NAME="ledger_core_rs"`、`ABI_TAG="ledger_core_rs/abi3-py311/1"`、`BREAKER_THRESHOLD=3`；
  函数 `artifact_candidates() -> list[Path]`（`vendor/ledger_core_rs/` 下 `ledger_core_rs*.pyd|.so`，排序）、
  `backend() -> Backend`、`reset_backend() -> Backend`；`Backend`：`.available: bool`、`.reason: str`
  （`'' | fallback-import | fallback-abi | breaker`）、`.consecutive_errors: int`、`.last_error: str`、`.probe() -> bool`。
  测试用 `monkeypatch.setattr(core._backend, "artifact_candidates", lambda: [])` + `reset_backend()` 模拟无制品；
  **不新增** `force_impl` 参数。
- `core.obs.model`：`IMPLS`、`IMPL_PYTHON/RUST/FALLBACK_IMPORT/FALLBACK_ABI/FALLBACK_ERROR`、`IMPL_MAX_CHARS=18`。
- `core.retrieval`：`build_index(items, *, force_branch=None)`、`search_traced(index, query, *, top_k=10) -> (hits, impl)`、
  `expanded_query_terms`、`coverage_fields`、`_LedgerBM25`、`RustIndex`、`tokenizers(force=None)`、`tokenizer_branch(force=None)`、
  `tokenizer_available()`。
- 索引对象（两后端都要）暴露 vendor 表面：`index_fn`、`query_fn`、`normalize`、`search`、`add_document`、`set_document`、
  `_expand`、`_idf_of`、`__len__`，以及表 `_ids/_order/_n/_lens/_avgdl/_df/_docs/_seqs/_postings/_pair_postings`
  （`RustIndex` 可惰性物化，首次访问值须与 Python 等价）。
- `core.models`：`SearchResult.impl: str = ""`、`TieredResult.impl: str = ""`。
- kernel 的 pyo3 面（冻结）：`module.abi_probe() -> str`、`module.Kernel(ids, blobs, config=None)`、
  `Kernel.from_snapshot(ids, lens, df_order, postings, pair_postings, seqs, seqs_ok, n, avgdl, config=None)`、
  `kernel.search(q_terms, top_k=10) -> list[(doc_id, float)]`、`expand_terms(terms) -> list[str]`、`idf_of(term) -> float`、
  `add_document(id, blob) -> bool`、`set_document(id, blob) -> bool`、`doc_ids()/lens_list()/total_len()/df_items()/doc_len()/doc_term_counts()`、`__len__`。
- token 传输 `"\n".join(tokens).encode("utf-8")`；**`_backend.token_blob` 必须校验 token 不含任何空白**（含 `\n`、空格、tab），
  命中即 `raise ValueError`（走 A4 的 build 失败 → `fallback-error`）。理由：kernel 把 `\n` 当分隔符、空格不是，含空白 token 会让两实现静默分叉。
- **该 `ValueError` 只在 `core/_backend.py` 边界内被 `build_kernel` 捕获**（2026-12-30 裁定）：`build_index`/`search_traced`/store **不得**把异常抛给调用方——
  表现为连续错误 +1、error latch、退回 Python 索引、事件 `impl='fallback-error'`（以 `p2 FB-BUILD-1/2` 为准）。
  对应测试拆两层（`tests/golden` 那条 `assert raised` 断言按此改）：① `_backend.token_blob(["a b"])` 直接单测抛 `ValueError`；
  ② `build_index([("bad", ["a b"])])` **不抛**、与纯 Python 参考逐位一致、后端 `consecutive_errors` +1 且 latch 置位、store 层事件记 `fallback-error`。
  `str` 入口语义见 A7（按 ASCII 空白全集切分，不存在"含空白 token"）。

### A2 `_expand` 语义、tie-break、多未知词（回答 verifier §6.4）

- 每个未知词**选中的词**必须与 vendor 完全一致：`len(term) >= 6`、`term.isascii() and term.isalpha()`、`term not in _df`；
  候选 `abs(len(cand)-len(term)) <= 1` 且 `_within_one_edit`；**df 严格最大者胜**（`df > best_df` 才替换，同 df 取先者）；
  候选遍历顺序 = `_df` 插入序（Python）/ 首现序（Rust）。加速只允许「候选集缩小」，不得改选择结果
  （dev `test_expand_selection_matches_vendored_scan` 保留为冻结）。
- **多未知词的访问顺序**：vendor 迭代 `set(terms)`（`PYTHONHASHSEED` 相关，本身不可复现）。裁定：**Python 与 Rust 统一为首现序**
  （`dict.fromkeys(terms)`）；这在「无未知词 / 单未知词」时与 vendor 逐位一致。
- 断言口径（冻结，采纳 verifier §6.4）：
  - 每 query 未知 ASCII 词 **≤1** → 与 vendor 及跨实现 **bit-exact**（金标准主集只允许此类 query；`golden_v1.json` 现已满足）；
  - 多未知词 query 单列用例：断言 (a) 每个未知词选中的扩展词相同、(b) 扩展词集合相同、(c) 结果 id 顺序相同、
    (d) 分数 `rtol ≤ 1e-12`（允许 1 ulp，**不得**写 bit-exact）。参考实现 = `core.retrieval._LedgerBM25._expand`（不是 vendor 的 `set` 序）。

### A3 fuzzy expand 的精确位置（**纠正 issue #4 措辞**）

- vendor 实测（`tokenize.py:1082-1105`）：`q_pairs` 与 `q_distinct` **都在 `_expand` 之前**由未扩展的 `q_terms` 得出；
  扩展词**只**追加进 `q_terms`，不进 pair、不进 proximity distinct。
- 裁定：**以 vendor 实际顺序为准**。issue #4 主张二.4 的措辞「pair 提取之后、proximity distinct 之前」按此修正解释：
  其可测后果 = 扩展词不进入 proximity 的 distinct 集合（verifier `4/5` prox 因子断言即该闸——「4 精确 + 1 错字」时 distinct 是 4 精确 + 错字本身）。
  spike `src/lib.rs` 把 pair 与 distinct 都放 expand 前**是正确顺序**；不要按 issue 字面「改正」成 expand 夹在中间。
  该纠正同时写进 NOTES，避免下一轮又按 issue 字面改回去。

### A4 `impl` 事件取值（回答 verifier §6.2）+ 单边界

裁定：**事件必须能切出 fallback 原因**，值域仍是 §7.3 六值：

| 值 | 何时 |
|---|---|
| `rust` | 本事件所有打分子层都走了 Rust |
| `fallback-error` | 本请求内有 Rust 调用异常并已同请求 Python 重算；或熔断已触发（连续 3 次异常后锁 Python，此后每个事件都记此值）；或由本进程内一次 Rust 异常（build/snapshot 失败）退回的 Python 索引打分 |
| `fallback-import` | 进程探测失败于加载制品（无制品 / import 失败），全程 Python |
| `fallback-abi` | 制品可加载但 ABI/自检失败（`abi_probe` tag 不符或探针 kernel 抛错），全程 Python |
| `python` | Python 打分且不处于任何 fallback 状态（例：测试自建 plain vendor BM25、实例级 `search` 覆盖钩子绕过后端的索引） |
| `''` | 没有打分发生（模板短路事件、旧行） |

- 判定集中在 `Backend`：`Backend.impl_value() -> str`；`Backend.search`/`build_kernel`/`_kernel_for` 在 fallback 时返回该值，**不再恒 `python`**。
- **探测成功后的任何 Rust 调用异常都归 `fallback-error` 并计入连续计数**：`build_kernel` 构造失败（现有实现只 log 不计数，改）、
  `from_snapshot` 失败、`search` 抛错；用一个 error latch（成功一次 Rust 打分才清）让「build 失败后退回的 Python 索引」后续事件也记
  `fallback-error`。探测本身（`abi_probe` + 探针 kernel 1-doc round-trip）失败才归 `fallback-abi`。
- 唯一边界 = `core/_backend.py`；`core` 其它模块不 catch Rust 异常。import/abi 失败进程内永久锁 `python` 不再探测；
  breaker 触发后永久锁；一次成功清零 `consecutive_errors`（现有 `test_success_resets_consecutive_errors` 保留）。
- 多层聚合 `merge_impls`（冻结）：全相同 → 该值；混合且含 `fallback-error` → `fallback-error`；否则 `python`；空 → `''`。
- 验收联动：verifier `p2 FB-OBS-1` 期望改为「无制品事件 `impl='fallback-import'`、ABI 错事件 `impl='fallback-abi'`、
  熔断后事件 `impl='fallback-error'`」；`health()["impl"]` 分布即可算 fallback 触发率
  = (fallback-import + fallback-abi + fallback-error) / 有 impl 的事件。

### A5 `impl` 值域的执行边界（回答 verifier §6.3）

- `core/obs/model.py` 增加唯一规范化函数：`normalize_impl(value, *, default="") -> str`
  （`str(value or "")[:IMPL_MAX_CHARS]`；不在 `IMPLS` 内 → `default`）与 `normalize_tokenizer_branch(value)`（C3 同款）。
- 三个写入点都过它：`build_event`、`RecallEvent.to_row`、`ObsStore.insert_event`（含 `record_recall`）。
  即 `RecallEvent(impl='garbage')` 直构 + `insert_event` → 落库 `''`（`p1 SCHEMA-4d` 改为断言此行为）。
- 不新增 DB CHECK（加 CHECK 要重建表，违背 additive 迁移纪律）；值域由写入侧规范化 + 读取侧 `_safe_get` 兜底。

### A6 Latin 折叠表单源（回答 verifier §6.5，冻结口径）

- 分词留 Python → 折叠表只存于 `vendor/brain4agent/tokenize.py`；`.rs` 出现 fold 表/生成数据 = FAIL
  （verifier 现有结构门采纳为冻结断言）。Rust 侧只需 `stem_term` 的纯 ASCII 后缀规则（已复刻，`docs/b7_rust_report.md §5.7`）。
  若未来 Rust 需要折叠，须先改 §7.2「分词留 Python」——不在本批。

### A7 性能门与语料口径（回答 verifier §6.6）——门保留，语料冻结

- **门不变**：5000 行 `retrieval.build_index` 中位 **<100ms**、≥120 terms 长查询中位 **<5ms**、`_expand` 1×/2× 不退化；
  只取 `impl='rust'` 样本；`python`/`fallback-*` 单列报数、不进判定。
- **语料冻结（唯一可比的 gate 语料）**：`tests/acceptance/b7_impl/perf_corpus.py`（提交进仓、固定常量、无随机、无外部文件）：
  `build_corpus(5000)` → 5000 行、bigram token 总数 **1.9M±2%**、distinct term 数 **110k±10%**
  （对齐现网只读副本 5011 行 / 1.923M tokens / ~112k 词）；`build_corpus(10000)` 为 2× 语料；生成器自带断言防语料漂移。
  **p3 改用该生成器**；verifier 现有 165k 词合成语料保留为 `STRESS-INFO` 行（只报数、不判门）——
  它是压力语料，不是 issue #3 的基线语料（issue 的 937ms 基线是在生产形状副本上量的）。
- 现状（2026-12-30 追认，`60ea9ce`）：dev 165k 词压力语料隔离进程 124ms（token_blob 44 + pyo3 14 + Rust 66）、现网 5003 行副本 127ms、
  压力语料同进程（先跑 python 臂后）253ms，**仍不满足 <100ms** → T7-RUST 的 `<100ms` 判 **TARGET-OPEN 保持**。
- **测量口径补遗（冻结，见下「A7-M」）**：`build_index` 门必须在**每臂独立的新进程**里量（同进程先跑 Python 臂会把 token_blob 44→90ms、
  Rust 各段放大 1.5–2×，那是堆/GC 污染，不是被量对象）；同进程数字只作 INFO。
- **续做项（冻结，两项都做）**：① **store/构建入口直传持久化 `tokens` 串**（`build_index` 的 items 允许 `(doc_id, tokens: str|Sequence[str])`，
  签名不变；传 `str` 时跳过 `join`，只 encode，语义 = `str.split()`（即 `memories.tokens` 原串），kernel 对 str 入口按 ASCII 空白切分；
  两个入口的等价性用测试钉死：list 入口（`\n` 分隔）与 str 入口（空格分隔）在双分支金标语料上建出的索引 df/docs/排名逐位一致；
  list 入口的 A1 空白 token 拒绝校验保留）——生产路径省 21–31ms；
  ② **词表合并并行化（哈希分区）**（Rust 66→~30ms）。两者合计目标：冻结语料隔离进程中位 **<100ms**。
- 若 ①② 做完仍 ≥100ms：@dev 把拆段实测交 @designer 裁定；**不得自行改门限/换语料**；任何改口径必须写进 #3 关闭评论的「实测 vs 承诺」行。
- 2× 同测：gate 语料 2× 报建索引中位；`_expand` 用 2× 比值断言（两者 <5ms 且比值 ≤2，或低于计时底噪）。

### A7-M 建索引门的测量协议（冻结，2026-12-30 补遗；@verifier p3 按此实现）

- 门只看 `impl='rust'` 臂，且必须**独立子进程**测：新解释器、只 import 本仓 `core` + 冻结语料生成器、语料在进程内现场生成；
  进程内 **1 次 warmup + ≥5 次计时** `build_index`，取中位数判门（与 issue #3「隔离副本微基准」同义：新进程冷状态，不是跑过 Python 臂后的堆）。
- python 臂在**另一个**独立子进程按同协议测，只报数。同进程/跨臂共享进程的数字（含全量 pytest、`release_gate` 里顺带量的）**只作 INFO，不判门**。
- `STRESS-INFO`（165k 词表压力语料）按同协议、只报数不判门；2× 语料建索引同样各起独立子进程、只报数。
- 长 query（≥120 terms）与 `_expand` 1×/2× 在 build 所在进程内测（不另起进程），口径沿用现有 p3。
- 判定阈值不变：rust 臂 × 冻结语料（5000 行 / 1.9M±2% tokens / distinct 110k±10%）`build_index` 中位 **<100ms**。

### A8 制品入仓、忽略规则与打包

- 制品**入仓**：`vendor/ledger_core_rs/ledger_core_rs.abi3.pyd`；**sha256 的唯一权威是同目录的 `SHA256SUMS`**
  （`<sha256>  ledger_core_rs.abi3.pyd`，由 `tools/build_rust.py` 每次构建写出）。合同**不 pin 摘要数值**（重编译即变）：
  本文件初版记录的 `a1dfcb9c…` 已因 A7 重构失效，现值为 `518144 bytes / b88ee597…`（`60ea9ce`），一律以 `SHA256SUMS` 为准；
  测试断言 文件 sha256 == `SHA256SUMS` 里的值（防二进制被手改），`SHA256SUMS` 自身随制品同 commit 更新。
- `.gitignore` 只忽略 `native/**/target/`、`*.whl`、`__pycache__/`、`*.pyc` 等；**不得**忽略 `vendor/**/*.pyd|*.so`
  （断言：`git check-ignore` 对制品路径退出非 0）。
- `plugin/install.py` 的 `COPY_DIRS` 含 `vendor` → 制品（及 C5 的 `vendor/jieba`）随包；
  `tests/test_plugin_loader.py` 增加断言 staged 目录含 `vendor/ledger_core_rs/ledger_core_rs.abi3.pyd`。
- 运行期零网络零 cargo 依赖：`import ledger_core_rs` 不触发 cargo；`core` 不 import hermes/网络（既有架构测试保留）；
  报告记录制品动态依赖（仅系统运行库）。`NOTICE` 的 crate 列表与 `Cargo.lock` 对齐，并写明「构建期依赖，不随包分发」。

## 3. （B）M1b 修复合同（#1 主张三/尾部；ticket `2026-12-29_m1b-cold-start-prewarm-budget.md`）

目标：**网关重启后的首条真实召回不越 7.5s、不降级**（出口门 B4）。实现放 `feat/b7-issue1`（T7-ISSUE1），在 T7-RUST 合并 `dev` 之后。

### B1 空 scope 即就绪（不计入首查预热等待）

- 规则：requested scope 在快照里成员数为 0 → **立即视为就绪**：不构造 0 行 index（不调 `build_index`）、不进 scope 构建循环；
  `PrepareOutcome.ready_scopes` 含该 key；`searched=0` 的 tier trace 与 `carry_over` 语义不变。
- 实现约束：判定只用内存快照（`_warm_plan` 算出的 `scope_tokens == 0` / `_meta_in_scope`），**`_prepare_wait` 等待循环仍不得跑 SQL**（batch2c 纪律）；
  就绪标记由 worker 在 global 发布后、非空 scope 构建前写入（`_warm_plan` 已按 est 升序，空 scope 自然最前）。
- 不变量：**scope 由空变非空不得被「永久判空」**——写入带该 scope tag 的行后，下一次 `prepare`/搜索正常构建并召回该行。
- 断言（`tests/test_b7_m1b.py`）：
  1. 库里只有全局可命中行（session/project/profile 三 requested scope 全空）：`prepare(warm_wait_ms=6600, scopes=3, detail=True)`
     → `global_ready=True, timed_out=False, ready_scopes == 3 个 key`，且 `prepare_ms` 与「不传 scopes」的同一 `prepare` 相差 ≤50ms；
  2. 同 payload `tiered_search`：session/project/profile `searched=0`、`warm_ready=1`、`deadline_hit=0`，global 层有证据；
  3. 之后写一行带 `project:` tag → 下一次搜索 project 层 `searched=1` 且召回该行；
  4. 两条（Rust / python 后端）都跑 1–3（空 index 构建不依赖后端分支）。

### B2 预算分层（常数与不变量冻结）

`core/store.py`（既有默认值不改，仅新增一个常数）：

- `DEFAULT_WARM_WAIT_MS=7000`、`ENTRY_BUDGET_MS=7000`、`ENTRY_GLOBAL_RESERVE_MS=400`（不变）；
- `PREPARE_WAIT_CEIL_MS = min(WARM_WAIT_MS, ENTRY_BUDGET_MS - ENTRY_GLOBAL_RESERVE_MS) = 6600`（注释为 `_warm_budget_ms()` 的同源式）；
- **新增** `SCOPE_WAIT_CAP_MS = 2500.0`（模块常数，非 env，测试可 monkeypatch）：global 就绪后给 scope 的**追加**等待上限，
  仍受 prepare 上限截断：`scope_deadline = min(global_ready_at + SCOPE_WAIT_CAP_MS, prep_deadline)`；
- 名义硬顶 `HARD_CEIL_MS = ENTRY_BUDGET_MS + ENTRY_GLOBAL_RESERVE_MS = 7400`；不变量冻结为断言：
  `HARD_CEIL_MS + 20 (等待片过冲) < 7500 (出口门红线) < 8000 (宿主 prefetch join)`；
  `PREPARE_WAIT_CEIL_MS == LedgerStore._warm_budget_ms() == 6600`（默认 env）。
- 语义：global 阶段仍可用满 6600（global 是「零证据降级」的唯一开关，不能压缩）；scope 阶段最多追加 2500ms，
  超时走既有部分就绪路径（`timed_out=True` → 已就绪层照常出证据、未就绪层零值 trace + `carry_over`、`deadline_hit=1, warm_ready=0`），
  不再把 prepare 拖到 6600 才降级。`SCOPE_WAIT_CAP_MS` 只影响「等 scope」，**不改 `warm_ready` 定义**（仍是 `global_ready && 全部 requested 就绪`）。
- 断言：
  1. 默认 env：`LedgerStore._warm_budget_ms() == 6600.0`、`SCOPE_WAIT_CAP_MS == 2500.0`、不变量行（7400+20 < 7500 < 8000）；
  2. monkeypatch `_build_scope_index` 让非空 scope 睡 5s、global 快（<200ms）→ `prepare(detail=True)` 耗时 ≈ 2700ms（∈[2500, 2900]），
     `global_ready=True, timed_out=True`，`ready_scopes` 是就绪子集；随后 `tiered_search` 总耗时 < 4000ms，返回全局证据，`deadline_hit=1, warm_ready=0`；
  3. global 自身慢：`tiered_search(..., warm_wait_ms=300, entry_budget_ms=700)` 总耗时 < `300+400+25`ms，零证据降级
     （`global_ready=False` 路径），`deadline_hit=1, warm_ready=0`；
  4. `tests/test_warm_budget.py`、`tests/test_warm_ready.py` 全绿（既有断言不改；B1 带来的 `ready_scopes` 语义补注释）。

### B3 归因与协同（不改语义）

- 成本主体是 scope 索引构建（现网全 scope 4.0–4.6s 对 6600 贴边）；T7-RUST 合并后建索引 ~2s→~0.14–0.5s，scope 同幅下降；
  B1 去掉空 session scope 的无谓等待，B2 给 scope 显式上限。
- **不允许**：改 tier 自有语料 idf（冻结语义）；调大 `ENTRY_BUDGET_MS` 或改 `WARM_WAIT_MS` 默认；改 `warm_ready`/`deadline_hit` 定义与降级路径；
  改 `phase_json` 冻结键集（不改名、不加键）；改降级观测标签。

### B4 出口门（verifier 执行，多轮重启采样）

- 前置：T7-RUST + M1b 合 `dev` 并部署 live；gateway 重启由**用户**执行（命令由 @orchestrator 给）。
- 样本定义：每轮重启后，`recall_event` 中**第一条非模板短路**（`matched_prefix=''`）的 live 事件；**≥3 轮独立重启**，
  （2026-12-31 补遗：若用户不愿多次重启，可用「1 次真实重启 live 样本 + 2 次生产同构冷进程样本」的等价口径——3 条都要过、live 样本不可省，见 `issues/batch8_issue6_7_8_contract.md` §9.2。）
  每轮样本必须同时满足：`duration_ms < 7500`、`warm_ready=1`、`deadline_hit=0`。
- 附加记录：`phase_json.prepare_ms`、`impl`（默认须 `rust`；`fallback-*` 单列报数）、`tokenizer_branch='bigram'`（默认分支）、
  样本 pid/StartTime、live 文件 sha256 对齐行；窗口内若出现 `cold_start=1 AND (warm_ready=0 OR deadline_hit=1)` 或 `duration_ms > 7500` 的非 sc 事件 → 该轮 FAIL 并列出事件 id。
- 判定：**3/3 通过**才可在 #1 评论写 M1b PASS 并关闭 #1；不看中位数（红线是上限不是分位）。

## 4. （C）jieba vendor 合同（#1 主张二；batch6 §6 四条必要条件的可断言版）

与 B 同分支（`feat/b7-issue1`）；**不得先调 `min_coverage`**（C6）。

### C1 显式分支选择（默认 bigram，禁止自动切）

- `LEDGER_TOKENIZER_BRANCH`（已存在，语义改）：未设/空 → **`bigram`**（解释器能 import jieba 也**不**切）；
  `bigram`/`jieba`（`strip().lower()`，大小写不敏感）→ 该分支（`jieba` 需可 import，否则回落 bigram + warning）；
  其它值 → `bigram` + warning。
- 纯函数 `retrieval.parse_tokenizer_branch(raw: str | None) -> (branch, warning|None)`（不读 env，与 `parse_zh_stopwords` 同款）：
  空/未设 → `("bigram", None)`；`bigram` → `("bigram", None)`；`jieba` → `("jieba", None)`；
  其它 → `("bigram", f"invalid {ENV} {raw!r}; using bigram")`。
- 可用性判定 `retrieval.resolve_tokenizer_branch(raw) -> (branch, warning|None)`：`jieba` 但 `load_jieba() is None`
  → `("bigram", "LEDGER_TOKENIZER_BRANCH=jieba requested but jieba is not importable; using bigram")`。
- **单一来源**：`tokenizers()`、`tokenizer_branch()`、`store._branch`、provider `_load_search_config` 全部走这两个函数，不得各自读 env 各自判断；
  provider warning 并入既有 `warnings` → `stats()["config_warning"]`（同 `LEDGER_ZH_STOPWORDS` 模式）。
- `force_branch=` / `tokenizers(force=)` 仍为测试钩子（不进 env 语义、不进事件）；无 jieba 时 `force_branch='jieba'` 会静默退化成 bigram（vendor 行为），
  所以**断 jieba 结果的测试必须先断言 `tokenizer_available()`，不可用就 FAIL 不 skip**（CI 解释器 = 系统 `python3`，带 jieba 0.42.1）。
- 断言（`tests/test_b7_tokenizer_branch.py`，系统 `python3`）：
  1. env 未设 + jieba 可 import → `resolve_tokenizer_branch("")==("bigram", None)`、`tokenizer_branch()=="bigram"`、
     `tokenizers()[0](text)` 逐 token 等于 `b4a_tok.tokenize(text)`（不是 `both_tokens`）、`store.branch=="bigram"`；
  2. env=`jieba` 且可 import → `tokenizer_branch()=="jieba"`、分词 == `b4a_tok.both_tokens`；
  3. env=`BIGRAM` / ` jieba `（大小写、空白）按上述规范化；
  4. env=`bogus` → bigram + 固定 warning；env=`jieba` 但屏蔽 jieba（`monkeypatch` 令 `load_jieba` 返回 None）→ bigram + 第二条固定 warning；
  5. provider `initialize` 后 `memory_stats()["config_warning"]` 含 `LEDGER_TOKENIZER_BRANCH`（两种 warning 各一例）；未设时 `config_warning is None`；
  6. 既有依赖「系统 python 自动 jieba」的测试改为显式 `force_branch="jieba"` 或设 env（清单写进 commit message 与 NOTES）；不得靠隐式探测。
- 文档：`README.md`/`README.zh-CN.md` 环境变量表改「默认 `bigram`；只有显式设 `jieba` 且可 import 才切；不再按解释器探测自动切」；NOTES 记原因（batch6 §6 表）。

### C2 切换/回滚 = 可中止、有进度的后台任务

- 新增 `RetokenizeJob`（`core/store.py`）+ `LedgerStore.retokenize_branch(target: str) -> RetokenizeJob`：
  - `target ∈ {"bigram","jieba"}`，非法 → `ValueError`；同 target 已在跑返回同一 job（幂等）；
  - 后台线程名 `ledger-retokenize`（daemon）；`RETOKENIZE_CHUNK = 200` 行/事务：每块一个 `tx()` 批量
    `UPDATE memories SET tokens=?, token_branch=? WHERE id=?`，块间 `_yield_gil()`；
  - 属性：`target`、`state ∈ {running, done, cancelled, failed}`、`done_count`、`total`（启动时一次 COUNT）、`started_at`/`finished_at`；
    方法 `cancel()`（置 Event）、`wait(timeout=None) -> bool`；
  - **可续做**：跳过 `token_branch == target` 的行；取消/失败后重跑只分词剩余行；**每行 tokens 与 token_branch 在同一块事务内同时写**（不存在「tokens 是 jieba、tag 还是 bigram」的行）；
  - 结束（done/cancelled/failed）后：标脏 store + 清 scope cache，使下一次 `prepare`/搜索按目标分支重建索引；
  - `store.retokenize_status() -> dict | None`（`{"target","state","done","total"}` 快照），`provider.stats()["retokenize"]` 透出（无 job → `None`）。
  - 分支切换入口：`_classify().branch_switch`（或 store 打开时 `rows.token_branch != self._branch`）触发的全量重分词**必须经同一 job 跑**
    （`_prewarm_once` 委托 `retokenize_branch(self._branch)`，不再内联 28s 不可中止循环）；`entry.cancel` 也使 job 在下一块边界停止；
    `prepare` 仍按既有预算等待并降级（切换轮 `warm_ready=0` 允许，NOTES 写明）。
- 断言：
  1. 300 行 bigram 库：`job = store.retokenize_branch("jieba")` → `state=="running"` 期间可读 `0 <= done_count <= total`；
     `job.wait(30)` 后 `state=="done"`、`done_count==total`、每行 `token_branch=="jieba"`、`tokens` 等于现算 `both_tokens` 串；随后搜索能命中；
  2. 取消/续做：`RETOKENIZE_CHUNK=20`、首块后 `cancel()` → `state=="cancelled"`、0 < 已迁移 < 300、未迁移行仍 `bigram`；
     再 `retokenize_branch("jieba")` → 完成且 `index_fn` 调用次数 == 剩余行数（spy）；
  3. 回滚：`retokenize_branch("bigram")` 对称；完成后标签回 `bigram`；
  4. 非法 target → `ValueError`；无 job 时 `retokenize_status() is None`；job 运行中 `stats()["retokenize"]` 含 done/total；
  5. 切换轮：99 行 bigram 库以 `force_branch="jieba"` 打开，`prepare(warm_wait_ms=200, detail=True)` ≤ 225ms（不阻塞 28s 级重分词），
     `stats()["retokenize"]["state"] in ("running","done")` 且 `total==99`；
  6. 报告记录：切换一次性耗时、稳态 prewarm、df worker 复用（tokens 已是当前分支 → spy `index_fn` 调用数 == 0）、回滚耗时（batch6 §6 表同四项）。

### C3 obs：`tokenizer_branch` additive 列

- `recall_event` 追加 additive 列 `tokenizer_branch TEXT NOT NULL DEFAULT ''`（追加在 `impl` 之后），值域冻结 **`'' | bigram | jieba`**（≤8 字符）。
  四处同步：DDL、`REQUIRED_COLUMNS`、`ADDITIVE_COLUMNS["recall_event"]`、`model.ROW_COLUMNS` 末尾 + `to_row`/`row_to_event`（`_safe_get`）；
  `schema_version` 保持 1；旧库惰性补列、旧行 `''`；**不进 `phase_json`**、不改 `outcome` CHECK。
- 取值：非短路事件 = 服务该次召回的 store 生效分支（`store.branch`；无 store 打开时 `''`）；模板短路事件 = `''`（没有分词发生，与 `impl=''` 同构）。
  写入侧过 `model.normalize_tokenizer_branch(value)`（A5 同款）。
- `build_event(..., tokenizer_branch: str = "")`；`_record_obs` 传 `getattr(self._store, "branch", "")`（短路分支强制 `''`）。
- `report`/`render_health`：`health()["tokenizer_branch"]` 分布（`unset/bigram/jieba`，raw 事件口径，与 `impl` 同款；rolled 窗注明部分样本）+ `render_health` 一行；
  `stats()["tokenizer_branch"]`。`obs_daily` **不加列**。
- 断言：新库列在且默认 `''`；旧 sidecar `DROP COLUMN tokenizer_branch` 重开 → `check()==""`、补列、旧行 `''`、二次幂等；
  `phase_json` 冻结键集未被污染；bigram store 事件记 `bigram`、`force_branch="jieba"` store 记 `jieba`、短路事件记 `''`、越界值落库 `''`；
  `GROUP BY tokenizer_branch` 可切；health 分布正确；既有 `tests/test_obs_*.py`、`test_t6_issue1.py` 全绿（若既有列清单断言写死，按合同更新并在 commit message 列出）。

### C4 容量预算门（成本模型按后端分档 + 2× 同测）

- 现状矛盾：`WARM_COST_MS_PER_1K_TOKENS=1.2` 是 Python 阻塞构建标定（实测 0.93–1.35ms/1k）；Rust 路径实测 ~0.07ms/1k
  （5004 行/1.94M tokens ≈140ms），同常数把 jieba 稳态误判超容量（6747.6 > 6600）。
- 裁定（成本模型按**实际打后端的 impl** 分档，仍是纯函数）：
  - `WARM_COST_MS_PER_1K_TOKENS = 1.2` 保留（python 路径，值不改）；
  - 新增 `WARM_COST_MS_PER_1K_TOKENS_RUST = 0.25`（≈3.5× 实测上界；标定依据入 NOTES：实测 ~0.072ms/1k × 3.5，与 python 侧 1.2≈1.3×实测同方向的保守量级）；
  - `est_build_ms(tokens, *, rust: bool = False)`：`ceil(tokens/1000) × (RUST if rust else PY)`；默认 `rust=False` 保持既有调用与既有测试值不变；
  - `_warm_plan`/`_record_warm_stats` 取 `rust = core._backend.backend().probe()`（进程一次、幂等），并把 `warm_cost_backend: "rust"|"python"` 写进 `stats()` warm 块。
- 门（`tests/test_b7_m1b.py` + 报告）：
  1. 数值精确断言：`est_build_ms(1_923_227)==2308.8`、`est_build_ms(5_622_175, rust=True)==1405.75`、
     `est_build_ms(11_244_350, rust=True)==2811.25`、`est_build_ms(3_846_454, rust=True)==961.75`、`est_build_ms(3_846_454)==4616.4`；
  2. 1× 与 2×、两分支、**rust 后端**：`est_global_ms ≤ 6600` 且 `warm_over_budget is False`
     （bigram 481.0 / 961.75、jieba 1405.75 / 2811.25）；
  3. 1× 与 2×、两分支、**python 后端**（`artifact_candidates→[]` + `reset_backend()`）：bigram 2308.8 / 4616.4 通过；
     jieba 1× `6747.6 > 6600` **over（预期，必须 surface）**：`warm_over_budget is True` + 一条 WARNING + 不静默；报告单列。
     **裁定**：jieba 仅在 `impl=rust` 的部署为在容量内配置；若运行期落 `fallback-*` 且分支是 jieba，`warm_over_budget=1` 即运维告警
     （NOTES/README 写：处理 = 修好制品或显式切回 bigram，**不自动回滚**）；
  4. 模型保守性（报告级，不写 flaky 单测）：gate 语料实测 `build_index` 中位 ≤ 模型估计；prewarm 实测 global ≤ `est_global_ms`；
  5. 不改 `_warm_budget_ms()`（6600）、`WARM_WAIT_MS` 默认、`LEDGER_WARM_WAIT_MS` 语义。

### C5 vendor / 许可 / 校验和 / 体积 / import 耗时

- `vendor/jieba/`：jieba **0.42.1** 源码原样（`__init__.py`、`_compat.py`、`dict.txt`、`finalseg/` 等随 0.42.1 的文件，算法不改；
  仅当 `import jieba` + 分词输出与 0.42.1 完全一致且 `dict.txt` 校验和不变时，才允许裁 `posseg/`/`analyse/`，并在 NOTES 写明裁了哪些）。
- `vendor/jieba/LICENSE`：上游 MIT 原文；`NOTICE` 增 jieba 0.42.1（MIT）条目。
- `NOTES.md` 记录：版本 0.42.1、`vendor/jieba/dict.txt` 的 **sha256**（与文件实际一致）、vendored jieba 目录大小（MB）、
  冷启动 `import jieba` 耗时（fresh 解释器 3 次中位 ms，含/不含首次 `lcut` 触发词典加载分别记）、`install.py` 后 staged 插件总大小与 `vendor/` 总大小（含 Rust 制品）、
  离线（无网）import 成功记录。
- 断言：
  1. `vendor/jieba/__init__.py` 存在；把 repo `vendor/` 置于 `sys.path[0]` 后 `import jieba` 的 `jieba.__file__` 在 `vendor/jieba/` 下（不是 site-packages）；
  2. `vendor/jieba/LICENSE` 存在且含 "MIT License"；`NOTICE` 含 `jieba` 与 `0.42.1`；
  3. `dict.txt` 的 sha256 == 测试内常量（NOTES 记同一值）；
  4. staged 插件（`install.py` 到隔离 home）含 `vendor/jieba/{__init__.py,dict.txt,LICENSE}`（`test_plugin_loader.py` 扩一条）；
  5. 体积与 import 耗时命令的**真实输出**落报告与 NOTES。

### C6 双分支 fixture 与 `min_coverage` 重钉顺序 + 验收清单

- 双分支双跑：jieba vendor 落地后 `tests/golden`（verifier）**必须仍 28/28 绿**；金标 jieba 分支验证 `both_tokens` 索引 + `query_tokens` 查询；
  若 vendor jieba 版本/裁剪改变分词输出，金标须重生成并在 commit 带 `gen_golden.py --check` 证据。
- 召回差异 fixture：既有 `tests/test_retrieval.py` 双分支用例保留，并补一条「jieba 分支中文 query 的 `corpus_missing` 不含跨词界 bigram 切片」（issue #1 验收 2）：
  固定短句 fixture，逐字面断言（不写泛化断言）。
- 顺序约束（冻结）：**`min_coverage` 本批不动**（`DEFAULT_MIN_COVERAGE=0.0`、`LEDGER_MIN_COVERAGE` 默认不变）；
  T7-ISSUE1 只重跑覆盖基线：固定 fixture 语料（`tests/golden` + 现网只读副本）上跑 bigram / jieba，记 coverage 分布（p50/p10/min、<0.15 占比）进报告；
  任何阈值调整另开单并引用该报告的 jieba 分支数字。断言：`git diff` 未改 `DEFAULT_MIN_COVERAGE`/`parse_min_coverage`；报告含两分支 coverage 表。
- 事件可答：每条事件 `tokenizer_branch ∈ {bigram, jieba}`（C3）；切换轮事件照记。
- T7-ISSUE1 验收清单（verifier 独立复核）：B1×4、B2×4、C1×6、C2×6、C3 断言组、C4×5、C5×5、C6 全绿；`pytest tests -q` 全绿；
  `tools/release_gate.py` PASS（1× 硬门 + 2× 不退化）；报告写清切换/稳态/回滚/df 复用耗时、两分支×两后端容量表、coverage 基线、插件体积与 import 耗时。

## 5. （D）交付、分支、commit、测试解释器

- **T7-RUST**（`feat/b7-rust-kernel`，当前 `45eda56`）：在同分支续 commit，补 A1（`token_blob` 空白校验）、A4（事件 `impl` 取值 + build/snapshot 异常计数）、
  A5（`normalize_impl` 写入侧）、A8（`SHA256SUMS` + 忽略断言）、A7（`build_index<100ms` 续优化，语料对齐由 verifier 改 p3）；随后交 @verifier 独立验收。
- **T7-ISSUE1**（新分支 `feat/b7-issue1`，从 Rust 合并后的 `dev` 切）：实现 B1/B2 + C1..C6，建议两个 commit：
  `batch7: issue#1 M1b 首查（空 scope 即就绪 + scope 等待上限 + 预算分层）`、
  `batch7: issue#1 主张二 jieba（显式分支 + 可中止切换 + tokenizer_branch + vendor + 成本模型分档）`；
  文档：`README.md`、`README.zh-CN.md`（`LEDGER_TOKENIZER_BRANCH` 语义 + fallback+jieba 告警）、
  `NOTES.md`（A3 纠正、默认分支、切换任务、`tokenizer_branch` 列、成本两档与标定、jieba 版本/sha256/体积/import 耗时、min_coverage 顺序、切换轮降级）、`NOTICE`。
- **A7-① 残余（2026-12-30 裁定：延后进 T7-ISSUE1，不阻断 #3 关闭）**：`store` 建索引调用点直传 `memories.tokens` 原串——Rust 侧 str 入口、ASCII 空白全集切分与双入口等价性已在 `4199124` 就绪，
  但 `state.tokens` 仍是 list、被 ~20 处当 list 消费（含 `tokens_map[i] != self._tokens.get(i)` 比较），改值类型不宜在验收冻结中的 `feat/b7-rust-kernel` 里做；
  T7-ISSUE1 本来就要改同一模块的 retokenize/prewarm，顺手落地：断言 `_prewarm_once`/`_full_rebuild`/`_build_scope_index` 对 `token_branch == self._branch` 的行把 DB 原串直接交 `build_index`（无 join/split 往返），
  list/str 混入均可用；报告记录 prewarm 建索引段前后实测数字。
- 测试解释器：全量 `pytest tests -q` 用系统 `python3`（3.14.9，带 pytest、jieba 0.42.1）；生产同构探针/基准用 Hermes 网关 venv python（无 pytest、无 jieba）。
  「默认分支 = bigram」的断言必须在两种解释器下都成立（系统 python 有 jieba 也不自动切）；jieba 分支断言只在系统 python3 跑且先断言 `tokenizer_available()`。
- 已知 flake：`tests/test_service_skeleton.py::test_auth_unknown_method_bad_request_and_body_limit` 在 Windows loopback 偶发 `WinError 10053`；
  按 batch6 先例：全量里出现即隔离复跑 3 次并记录，不夹带修测试（test-only 小单在 batch7 另列）。
- 原始日志落各自 scratch；报告放 git 跟踪路径（`docs/` 或 `reports/`）。

## 6. 明确不做

不推翻 batch6 §7 原文（只按 A1..A8 补遗）；不改 `vendor/brain4agent/*`（一字节不动）；不改 `vendor/jieba` 上游算法；不改 `phase_json` 冻结键集、
`outcome` CHECK、`schema_version`；不新增 DB CHECK；不新增 `impl`/`tokenizer_branch` 之外的 obs 列（`obs_daily` 不加列）；
不做「装了 jieba 自动切」；不做自动回滚分支；不改 tier 自有语料 idf 语义；不改 `warm_ready`/`deadline_hit` 定义与降级路径；
不改 `ENTRY_BUDGET_MS`/`WARM_WAIT_MS` 默认；不改 `min_coverage` 默认；不改 `WARM_COST_MS_PER_1K_TOKENS`（python 1.2 保留）；
不在 Rust 里做分词或 Latin 折叠表；不 `git add issues/` 一把梭；不自行重启 gateway、不碰真实库/profile（测试只用临时库/只读副本）。

## 7. 关闭口径（更新 batch6 §8 的 #1/#3/#4 三条）

- **#3**：`feat/b7-rust-kernel` 合 `dev`→`main` 并部署、live 文件 sha256 对齐（含 `vendor/ledger_core_rs/ledger_core_rs.abi3.pyd` 与 `SHA256SUMS`）、
  verifier 独立验收 verdict=pass（金标准 28/28、A4 的 `impl` 值域探针、A7 性能门通过）、重启后 obs 切片 `impl='rust'` 占比与 `fallback-*` 单列报数后 close；
  **A7 的 `build_index <100ms` 未达前不 close**（保持 TARGET-OPEN）。
- **#4**：金标准 CI 常驻（`tools/b7_golden_gate.py` 挂发布流程）+ tie 边界两层断言 + 七条语义 UT + A2/A3/A6 补遗落地后 close（与 #3 同批）。
- **#1**：主张一/三/四已落（batch6）；本批补 主张二 jieba（C 全过、默认 bigram、事件可答 `tokenizer_branch`）与 M1b（B 全过 + B4 ≥3 轮重启 3/3 通过）；
  合 `dev`→`main` 部署、live sha256 对齐、用户执行重启后证据齐 → 评论（含 jieba 容量表、coverage 基线、切换/稳态/回滚耗时、
  M1b 三轮样本 pid/StartTime + duration_ms/warm_ready/deadline_hit/impl/tokenizer_branch）后 close。任一条未达 → 保持 OPEN 并在评论写 TARGET-OPEN 指向本文件节号。

## 8. 变更记录

- 2026-12-30 @designer：落盘。关键裁定：A2 多未知词首现序 + 多未知词只断言排序/容差；A3 **纠正 issue #4 措辞**——以 vendor 实测顺序为准（pair 与 distinct 都在 expand 之前，扩展词不进两者）；
  A4 探测失败原因进事件 `impl`（`fallback-import`/`fallback-abi`），熔断后记 `fallback-error`，探测成功后任何 Rust 调用异常（build/snapshot/search）计连续计数；
  A5 值域在写入侧（`build_event`/`to_row`/`insert_event`）统一规范化；A7 门保留、语料冻结为 110k±10% 词现网形状生成器（165k 压力语料降为 INFO），`<100ms` 保持 TARGET-OPEN；
  B1 空 scope 即就绪；B2 `SCOPE_WAIT_CAP_MS=2500` 与 `7400+20 < 7500 < 8000` 不变量；B4 出口门 ≥3 轮重启 3/3；C1 默认 bigram；
  C2 `retokenize_branch` 可中止可续做有进度；C3 `tokenizer_branch` additive 列；C4 成本模型按后端分档 `WARM_COST_MS_PER_1K_TOKENS_RUST=0.25`
  （jieba 仅 rust 后端在容量内，fallback + jieba 记 over 告警不自动回滚）；C6 `min_coverage` 本批不动、只重跑基线。
- 2026-12-30 @designer 补遗（T7-RUST `60ea9ce` 复测后）：
  A7 **门保留 <100ms**，新增 **A7-M 测量协议**（每臂独立子进程，1 warmup + ≥5 次中位；同进程/跨臂数字只作 INFO）——
  这是去掉「同进程先跑 Python 臂导致 token_blob 44→90ms、Rust 段 1.5–2×」的测量污染，不是改门限；
  续做项冻结为两项都要做：① `build_index` items 允许 `(doc_id, tokens: str | Sequence[str])`，传 `str` 跳过 join（生产 store 直传持久化 `tokens` 串；
  A1 空白校验保留），② 词表合并哈希分区并行；两项后仍 ≥100ms 才回到 designer 裁定。
  A8 **sha256 唯一权威改为 `vendor/ledger_core_rs/SHA256SUMS`**（合同不再 pin 摘要数值；`a1dfcb9c…` 作废，现值 `518144 bytes / b88ee597…`）。
- 2026-12-30 @designer 裁定（T7-RUST `4199124` 收口时）：
  A1 与 A4 的表面冲突以 **A4 为准**——`token_blob` 的 `ValueError` 只在 `core/_backend.py` 边界内被 `build_kernel` 捕获（计连续错误 + latch + 退回 Python 索引 + 事件 `fallback-error`），
  `build_index` 不向调用方抛异常；`tests/golden` 的 `assert raised` 断言拆成两层（`token_blob` 单测抛错 + `build_index` 不抛且等价）。
  A7-① 残余（store 调用点直传 `memories.tokens` 原串）延后进 T7-ISSUE1，不阻断 #3 关闭（理由：`state.tokens` 值类型被 ~20 处消费）。
  T7-RUST 冻结语料 A7-M 判门通过：list 入口中位 **87.07ms < 100ms**（`4199124`，制品 541696 bytes / `5f433ee5…`，以 `SHA256SUMS` 为准）。
