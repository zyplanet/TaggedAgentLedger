# GitHub Issue #8: prewarm worker 永不收敛——LRU 淘汰的 scope 残留在 warm_scope_keys，prepare 被迫反复重建刚淘汰的索引

URL: https://github.com/zyplanet/TaggedAgentLedger/issues/8
State: OPEN

---

> 版本：v1.1（2026-12-31 rebase；v1 基于 pre-batch7 main）。公司侧 hermes-memory 团队出。本单为可复刻级描述，不贴内网代码；根因代码形态引贵方 main 的文件与行为。**全部行号已对贵方 GitHub main 的 `core/store.py`（sha256 前缀 `a968d38d`，含 12-30 合入的 Rust 内核 batch）逐行核实，且 `difference_update` 在该版仍 0 命中、`tests/` 下无对应回归测试——上游合并 Rust 内核后本缺陷仍存在。**
> 本单与《召回性能与命中率优化 v1》的关系：优化单主张的是"等待预算结构"（次因），本单主张"等待根本等不到收敛"（主因）——两个独立缺陷，修本单后那 4 条空召与 prepare 尾部一起消失，7000/7000 同值降级为首建时的理论边界。

---

## 0. 现象（生产观测 + 隔离副本复现）

多会话宿主（多 profile、多 session 并发共享一库）下：

1. **cold 事件 prepare_ms 秒级**：2026-12-28~12-30 真实会话（`session_id` 以 `local-` 开头）共 246 事件，cold_start=1 占 45（18.3%），cold 的 `phase_json.prepare_ms` p50 275ms / max 7075ms。（p95 随统计窗口在 3894–5614ms 间浮动，不稳健，本单不引用。）
2. **真实会话存在"等满 entry 预算"的召回**：事件 id=166（真实会话 `local-b3656e72…`）`prepare_ms=6618.0`、`tiers_ms=0`、`build_ms=0`、`phase_json` 中 `sync:"clean"/dirty:"none"`（库是干净的、不是重建慢）、`warm_ready=0`、`deadline_hit=1`、`count=0`——等待吃满 entry 预算、搜索层一层未执行、结果为空。
   更有力的一例：id=133（真实会话 `local-3f8d291a…`）`prepare_ms=7075.1`（全库最大）、`warm_ready=0`、`deadline_hit=1`，但 `count=10` 召回成功——等满预算后结果照样返回，这 7 秒是纯等待成本（等完仍只剩 175ms 给各层，`tiers_ms=175.4`）。
   （`warm_ready`/`build_ms` 为 `recall_event` 顶层列，定义见 `core/obs/model.py` 字段定义与冻结列清单，`deadline_hit=0 ⇒ warm_ready=1` 不变量在写库路径强制。）
   勘误说明：本单 v1 曾引用 id 153/173/175 作为生产证据，经复核属于我们自建的探针 session（`jieba-verify`/`dev-probe`/`dev-probe2`），已剔除。
3. **隔离副本机制复现（一手证据）**：5k 行库、45 个不同 session scope、cap=16，修前 45 次 prepare 合计 **10079ms → 修后 635ms，最差单次 715ms → 16ms**；`_build_scope_index` 单次 prepare 的调用数从 1 涨到 9–27（cap 淘汰风暴的直接指纹）。

---

## 1. 根因链（贵方代码，行号对上游 main 核实）

### 第一层：LRU 淘汰只清缓存，不清请求集

`core/store.py` `_publish_scope_state`（L896 起）：

```python
while len(scopes) > self.MAX_SCOPE_CACHE:   # L907, MAX_SCOPE_CACHE=16 (L1358)
    oldest = order.pop(0)
    scopes.pop(oldest, None)                # L909 只删 scopes/order，key 仍留在 entry.warm_scope_keys
```

被淘汰的 key 仍留在 `entry.warm_scope_keys`（各次搜索累积的"请求过的 scope 集合"）。

### 第二层：收敛判据因此永不为空

`_prewarm_worker`（L2261 def，L2266 `range(8)` 重试循环）L2274：

```python
missing = [k for k in self._warm_scope_keys if k not in self._scope_cache]
if not missing:
    break
```

一旦不同 scope 数超过 cap，`warm_scope_keys`（只增不减）严格大于 `scope_cache`（cap=16）→ `missing` **恒非空** → worker 8 次重试永远在重建**刚被淘汰的 scope**。

### 第三层：每次 `_prewarm_once` 用全量请求集重规划

L2404：`self._plan_warm(entry, new_order, new_meta, tokens, entry.warm_scope_keys)`——每次重试用**全量** `warm_scope_keys` 重新 `_plan_warm`（该请求集只增不减，这是缺陷本身），重建规模随请求集累积。

### 第四层：请求线程在 prepare 里等一个永不收敛的 worker

`_prepare_wait`（L1540）的等待 deadline = `min(warm_wait_ms, entry_deadline)`，默认 `DEFAULT_WARM_WAIT_MS=7000`（L96）与 `ENTRY_BUDGET_MS=7000`（L121）同值——warm-wait 可吃满整个 entry 预算，只给各层留 `ENTRY_GLOBAL_RESERVE_MS=400`（L129）。**这是次因（等待能吃多少），第三层才是主因（等待等不到）**——但两者叠加时就是现象 2 的"6.6s 等满 + 0 层执行"。

---

## 2. 语义定义（实现后两边必须一致的句子）

> **scope 从 LRU 缓存淘汰时，同步从 `warm_scope_keys` 请求集移除**：淘汰 = "这个 scope 不再被需要"，请求集与缓存集恒保持 `warm_scope_keys ⊆ scope_cache ∪ 活跃请求`。收敛判据 `missing` 在请求集不再增长后必须能取到空集，worker 才能真正退出。

---

## 3. 修法（行为级，10 行）

`_publish_scope_state` 淘汰循环内补一行：

```python
while len(scopes) > self.MAX_SCOPE_CACHE:
    oldest = order.pop(0)
    scopes.pop(oldest, None)
    self._warm_scope_keys.discard(oldest)   # 或统一收集 evicted 后 difference_update(evicted)
```

**注意锁序**：`_publish_scope_state` 持 `entry.build_lock` 时写 `self._warm_scope_keys`。读方（`_prepare_wait` L1570 `self._warm_scope_keys.update(requested)` 与 worker L2274）均为非锁读、进程内集合操作。该安全性是**当前实现下成立，非语言级保证**：CPython 下 `evicted` 收集仅在淘汰循环内追加、`difference_update` 在锁内一次完成，读方经 `set.__iter__` + 成员判断观察不到中间态；但若 `warm_scope_keys` 的实现从 `set` 换成 list/其他结构，此论证即失效——届时需另行论证或改为锁内统一读取。若贵方实现另有锁约定，以贵方为准，语义不变。

### 回归测试（贵方无对应测试，建议随修法进 `tests/`）

1. **淘汰后请求集不超 cap**：构造 cap=2、注入 3+ 个不同 scope，断言一次 prepare 后 `len(warm_scope_keys) <= cap`；
2. **cap 后一次 prepare 至多建一个 scope**：cap 设小、注入远超 cap 的 scope 数，断言一次 prepare 的 `_build_scope_index` 调用数为 O(1) 而非 O(累积 scope 数)。

## 4. 验收口径

1. 修后隔离基准：45 scope / cap 16 下，45 次 prepare 合计 < 1s、最差单次 < 100ms；
2. `warm_scope_keys` 元素数恒 ≤ `MAX_SCOPE_CACHE`（淘汰即清）；
3. worker 重试循环在请求集稳定后能自然退出（`missing == []` 可达）。

---

## 5. 关联

- 《召回性能与命中率优化 v1》主张一（等待/搜索预算切分）：主修本单后该主张降级为首建边界，可仅用环境变量对照（`LEDGER_WARM_WAIT_MS` / `LEDGER_ENTRY_BUDGET_MS` 均已存在，L96/L121），不必改默认值。
- 我们生产侧观测数据**不构成本单证据**：按时间序切分的超/未超 cap 分组混杂了冷启动批次（cold 占比 20%→26% 不等，组间不可比），且 prepare_ms 与已见 session 数的相关系数仅 0.072（up=118 / down=125 对相邻事件，非单调）——**本单主张完全建立在机制论证 + 隔离副本一手复现上，生产数据只用于证明"这条路会被踩到"（34 个不同 session > cap 16）**。


---

## 评论

勘误：§5 末句"34 个不同 session > cap 16"口径有误。34 是全库 distinct non-empty session 数，其中包含我们自建的 15 个探针/合成 session id（`jieba-verify`、`dev-probe`、`smoke-test`、`s-orch` 等）。按本单其它数字所用的 222 事件快照口径，真实会话（`local-*`）为 **16 个，恰等于 cap 16**；按当前全库为 **19 个真实会话，> cap 16**。结论不变（真实会话数确实达到/越过 cap），但请以 16（快照）/ 19（全库）为准，勿引用 34。


---

勘误 2（正文已同步更新）：§0 引用的生产数据经全面复核后修正——
1. 原"id 153/166/173/175 四条空召"中，**153/173/175 为我们自建探针 session（`jieba-verify`/`dev-probe`/`dev-probe2`），已从证据中剔除**；保留的真实会话证据为 id=166（`prepare_ms=6618.0` / `tiers_ms=0` / `warm_ready=0` / `deadline_hit=1` / `count=0`）。
2. 新增一条更硬的证据：**id=133（真实会话）`prepare_ms=7075.1`（全库最大）、`deadline_hit=1`，但 `count=10` 召回成功**——等满 entry 预算后结果照样返回，等待是纯成本，且堵死"166 是空召所以特殊"的归因。
3. 原"56/222 (25%)、p50 297/p95 6620"统计含探针行且基于自造快照边界，已改为可复现口径：**2026-12-28~12-30 真实会话（`local-*`）246 事件，cold 45（18.3%），p50 275ms / max 7075ms**；p95 随窗口在 3894–5614ms 间浮动、不稳健，不再引用。
4. `warm_ready`/`build_ms` 为 `recall_event` 顶层列（非 `phase_json` 键），出处已在正文标注。

