# GitHub Issue #1: 贡献：召回性能与命中率优化单（观测数据驱动，六指标基线 + 四项改进主张）

URL: https://github.com/zyplanet/TaggedAgentLedger/issues/1
State: OPEN

---

# 给 TaggedAgentLedger 的贡献 issue：召回性能与命中率优化单（观测数据驱动，六指标基线 + 四项改进主张）

> 版本：v1（2026-12-29，公司侧 hermes-memory 团队出）。数据源：我方生产环境 `ledger_obs.db` 采样（98 条 live 召回事件，两代插件窗口），全部口径经三方独立复核钉死。**不含任何我们已实读确认贵方已实装的主张**；此前 issue（注入明细两列、中文停用词）中已主张或已实装的项不在本单范围。

---

## 0. 基线数字（我方生产观测，口径钉死）

| # | 指标 | 基线 | 口径 |
|---|---|---|---|
| M1a | 时延 p50（新代插件、warm） | 74.5ms | 线性插值（k=0.95·(n−1) 同式，q=0.5），n=18 |
| M1b | 时延 p95（全代际） | 1811ms | 线性插值，n=98；尾巴主因=外部写失效全量重建 |
| M2 | 空召率（outcome='empty'） | 9/98 = 9.2% | 分母=全事件 |
| M3 | 注入率（delivered 且真实注入） | 77/98 = 78.6% | 注入判定=injection_ledger `injected_at` 落在 `delivered_at`±120s 窗内命中 |
| M4 | 低相关注入占比（coverage<0.15） | 170/471 = 36.1% | 分母=items_json 全候选 |
| M5' | never-delivered 占比 | 21/98 = 21.4% | warm 搜索后宿主未取；浪费 duration_ms 合计 16.58s（ok 7.69 + empty 8.89） |

观测方法学教训（建议贵方 README §2.5 口径节参考）：**跨表 join 前必须先核两表时钟基准**——obs 的 `ts` 是搜索时刻，injection claim 写在投递时刻（实测偏差可达分钟级），拿 `ts` 对窗会把延迟投递的事件全部误判为零注入。分位口径必须钉算法（p50 与 p95 换不同分位法同样能"白降"）。**聊天通道对 prose 字面量有改写实证（头部标记被加前缀、`@url:` 被替换），字面量证据以磁盘文件字节 + hex + 纯数字探针为准。**

---

## 主张一：模板/通知类 query 头部形态短路（吃 M2 + M5' 主体）

### 根因

宿主注入的**结构化模板与机器通知**（会话开场白、delegation 回执、cron/后台进程通知、URL 贴单）会以完整原文进入 prefetch，每条都触发一次全四层 warm 搜索（我方实测单次 600ms+），而这类 query 的召回价值为零——我方 98 事件采样里，**9 条空召全部是模板类**（8 条会话开场模板 + 1 条 delegation 回执），M5' 的 21 条 never-delivered 里 14 条（9 empty + 5 ok 段模板/通知/URL）同根同源。**且新代插件仍出现 2 条模板空召——该问题在最新代码线上未解决。**

### 语义定义（实现后两边必须一致的句子）

> **头部形态命中已知模板/通知家族的 query，不进清理管道、不进搜索，直接返回空召回并计数**：短路判定在 `clean_prefetch_query` **之前**做头部前缀匹配；识别不出的 query 继续走完整搜索（兜底原则）；每类前缀的命中计数写入 obs（`matched_prefix` 列或独立计数表），供上线后 daily 对账验证白名单正确性。

### 修法（行为级）

1. 头部前缀白名单（我方实测枚举，字节长度防伪）：`[discussion:`（12 字节）/ `[internal notification`（22）/ `[important:`（11，需词边界复合判定——非所有该头开头都是机器通知，见验收 4）/ `[async delegation batch complete`（32）/ `@url:`（5）；
2. 白名单经环境变量可扩展（如 `LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES`），防宿主新增通知类型后白名单失效；
3. 短路事件在 obs 记 `outcome='template_shortcircuited'`（或等价标记）+ matched prefix 标识，不污染 `outcome='empty'` 统计；
4. **禁止泛化**为"任意 `[xxx:` 形态"——我方观测 evt38 头部为 `[global]`（真实用户粘贴的 pip 配置，正常投递），泛化匹配会误短路真实检索。

### 验收口径

1. 白名单五前缀命中的 query 零搜索耗时（obs duration_ms ≈ 0 或无 search_ms）；
2. 识别不出的模板变体（白名单外前缀）继续走搜索——不静默丢 query；
3. matched-prefix 计数在 daily 汇总可见，上线 24h 后对账各前缀命中分布；
4. `[important:` 头的真实用户消息（我方观测到该头 + 用户正文形态）不被误短路——词边界/复合判定生效；
5. 空召率 M2 基线 9.2% 中的模板段（8/9）归零，M5' empty 段（9/98）归零。

---

## 主张二：中文词级分词（jieba vendor 进插件，吃 M1a/M2/M3/M4）

### 根因

我方生产环境网关解释器无 jieba，中文走 bigram 兜底分支。bigram 对中文 query 产生大量噪声 token（我方 corpus-missing 词表 top 全是"显问/进建/地也"这类跨词界切片），直接拖累 BM25 打分与 coverage 判定质量；且 bigram token 数 ≈ 词级 2 倍，索引与打分开销同步放大。**贵方 README 已声明"jieba 可用时走词级分词"为设计意图，但 vendor 路径下无 jieba 时静默回退 bigram——我方生产实测 `tokenizer_available()=False`，设计意图与生产现实脱节。**

### 语义定义（实现后两边必须一致的句子）

> **jieba 以 vendor 形态随插件分发**（与 brain4agent 同法，`vendor/` 目录 + `_ROOT` 已在 sys.path），插件环境内 import jieba 恒可成功，中文恒走词级分词；分词器分支选择写进 obs 事件（`tokenizer_branch` 字段），分支与索引/查询两侧一致由测试守卫。

### 修法（行为级）

1. jieba（MIT，纯 Python）vendor 进 `plugins/ledger/vendor/`，与 brain4agent 同款 vendoring 惯例；
2. 分词器分支（jieba/bigram）写入每条 obs 事件——观测层面可回答"这条召回用的哪个分支"；
3. **顺序约束**：jieba 落地后 coverage 数字全体位移，任何 min_coverage 门槛调参必须在 jieba 落地并用 fixture 重跑基线**之后**，否则调在错误分词器上。

### 验收口径

1. 装有 vendored jieba 的环境下 `tokenizer_available()` 恒 True，obs 事件 `tokenizer_branch='jieba'`；
2. 中文 query 分词结果为词级（无跨词界 bigram 切片入 corpus_missing 词表）；
3. jieba 分支与 bigram 分支的召回结果差异由既有双跑测试守卫（贵方既有惯例）；
4. 网关无外部网络环境下 import jieba 成功（纯本地 vendored）。

---

## 主张三：会话建立时主动预热（吃 M1b 尾巴的冷启动段）

### 根因

我方 21 次冷启动事件拆解：2–3 次是**首搜等 prewarm**（含两个全窗最差值 3836/3525ms，prepare 阶段就占 2.2–2.6s）——provider 实例的首搜落在 prewarm 完成之前，用户可见时延直接吃掉整个索引构建。`start_prewarm`/`wait_warm` 两阶段机制已存在，但**触发时机在首次 prefetch 时才被动等待，不在会话建立时主动启动**。

### 语义定义（实现后两边必须一致的句子）

> **provider 初始化（会话建立）即启动 prewarm**，首次 prefetch 时索引已 warm 或接近 warm；`cold_start` 事件计数趋零（除真冷进程首事件）。

### 修法（行为级）

1. provider `initialize()`（或宿主等价生命周期钩子）即调 `start_prewarm`，不等待首次 prefetch；
2. prewarm 失败不阻断召回（现行为维持），仅 cold_start 计数暴露。

### 验收口径

1. 会话建立到首搜的窗口内 prewarm 已启动（obs 首事件 `warm_ready=1` 比例上升）；
2. 全窗 duration 最差值不再由"首搜等 prewarm"家族贡献（phase_json 的 prepare 段不再出现 2s+ 值）。

---

## 主张四：外部写失效的全量重建降级（吃 M1b 尾巴的主体）

### 根因

我方 16/21 次冷启动属 `sync=full dirty=external`：多进程共享库下（其他 bot 会话、归档 cron、分析脚本），任一进程提交即 data_version 变 → 本进程内联**全量重建索引**（实测 600–2000ms，新代 warm p95 835ms 的尾巴全部由此贡献）。这是多进程共享库的结构性问题，不是配置项能解决的。**贵方 `sync=full dirty=external` 的重建策略对"外部写高频 + 库规模增长"的生产形态是 O(全库) 每次。**

### 语义定义（实现后两边必须一致的句子）

> **外部写失效后优先增量同步**：data_version 变化时先尝试增量拉取变更行更新索引，仅当增量不可行（结构性 schema 变化等）才全量重建；全量重建仍发生时记录重建原因进 obs（phase_json 或独立字段）。

### 修法（行为级）

1. 外部写检测后先走增量同步路径（按 rowid/watermark 拉新行、按墓碑删行）；
2. 增量失败/不适用时降级全量重建，重建事件带原因标记（`rebuild_reason='external_full'` 等）；
3. 该路径与归档 cron 的提交模式兼容（cron 提交不触发各会话进程全量重建）。

### 验收口径

1. 外部写后下一事件的 phase_json 不再出现 sync=full（增量路径命中）；
2. 仍有全量重建时 rebuild_reason 字段可回答"为什么没走增量"；
3. 全窗 p95 尾部不再由 external-dirty 全量重建家族主导。

---

## 附：目标线（我方口径，供贵方评估参考）

M1a 74.5ms → ≤60ms；M1b 1811ms → ≤700ms（依赖主张三+四）；M2 9.2% → <2%；M3 78.6% 守门 ≥75%（防 M4 门槛误伤）；M4 36.1% → <10%（依赖主张二落地后重钉）；M5' 21.4% → empty 段归零 + ok 段模板/通知/URL 5 条归零、剩余 7 条普通短句待宿主侧归因（非插件层问题，不在本单主张范围）。

