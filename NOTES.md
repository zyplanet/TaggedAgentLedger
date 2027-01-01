# NOTES — TaggedAgentLedger 规格与实现笔记

> 面向二次开发与排障的内部规格：核心概念、目录结构、工具契约、环境变量全表、观测字段口径、
> Q4 规则表、设计原则、以及实现层不变量与历史决策（旧版 README §2–§7）。
> 面向使用者的概览与快速开始见 [README](README.md)。

## 2. 核心概念

### 2.1 记忆与标签（Tagged）

每条记忆是一个带**种类 + 标签**的文本行：

- `kind`：白名单约束（`fact` / `preference` / `profile` / `project` / `raw_turn` / `decision` / `procedure` / `entity` 等，见 `core/taxonomy.py`）
- `tags`：至少一个，典型形如 `session:sess-xxx`、`project:proj`、`profile:dev`、`topic:tpot`
- **标签门控是强制的**：没有标签的写入会被拒绝；召回按作用域（session / project / profile / global）自动过滤，不会把别的项目/别的会话的记忆串进来。

### 2.2 四级分层召回（Tiered retrieval）

```
session → project → profile → global
```

- 每层是独立的查询与独立的 BM25 索引（各自 idf），**分数跨层不做归一化**，返回顺序即层级优先级。
- 每层有预算（默认 `(2, 3, 2, 3)`，最终最多 10 条）；某层没用完的预算默认**顺延**给下一层（`carry_over`）。
- 去重键 = 解析后的当前记忆 id（被 supersede 的旧行重定向到新 id 但保留命中分数）。
- 可选 `min_coverage` 准入门槛（默认 0 = 关），每层超预算后先按覆盖度淘汰再占预算。
- 召回工具：**jieba 可用时走词级分词，否则中文走 bigram 兜底**（同一份代码两条分支，测试双跑）。
- 英文 query 侧会滤掉闭类虚词（`LEDGER_EN_STOPWORDS`，默认开），保留工程实词（in/on/off/log/max 等）。
- 中文 query 侧同样滤掉闭类虚词（`LEDGER_ZH_STOPWORDS`，默认开；结构助词/语气词/连词/单字介连副），只动查询侧不动索引侧与 EN 表；工程实词（功能/特点/状态/记忆/删除/索引/预算等）永不入表；全滤时保留最长词（fallback），不发明 token。

### 2.3 生命周期（Ledger semantics）

- `supersede`：版本递增、旧 id 重定向到新 id（保留分数、可追溯）；`delete` 进墓地；`restore` 恢复。
- `decay` / `prune`：可选的衰减与清理（有保护阈值）。
- `duplicates`：基于 simhash + 内容哈希的重复候选报告。
- **注入账本（injection_ledger）**：记录某 session 已经注入过哪条记忆的哪个版本，防止同一会话反复注入同一条。
- **载体绑定（anchor）**：每批注入带一次性 `ref`；当宿主回传消息列表时，批次绑定到真正落库的那条消息（可观测 `anchor` 率）。

### 2.4 归档（Archiver）

Hermes 的 `state.db`（全部会话消息）→ 账本的确定性归档，无模型、无网络、可重复执行：

- **窗口模式**：rolling（默认 `[now-72h, now)`，覆盖“机器关了一晚”的补跑）或固定日 `--date YYYY-MM-DD`。
- **幂等**：按 `(profile, session_id)` 维护 `archive_watermark`（最高已处理消息 rowid），重跑不重复插入；已由实时写入覆盖的消息会被跳过并计数。
- **对账**：每个 session 满足 `candidates == inserted + skipped_*`，报告里逐条给出等式。
- **超长消息**：单条 `len(text) > MAX_CONTENT_CHARS`（100_000）的消息截断入库——保留前 99_936 字 + 固定标记 `
…[archiver truncated N chars]`，watermark 照常越过；该消息计入 `inserted`，截断次数另计辅助键 `truncated_oversize`（不进 `COUNT_KEYS` 求和，session/A01 错误 entry/profile/totals 与 markdown 的 `trunc` 列、Totals 行都带此键）。A02（`store.add` 真失败 → `skipped_error` + `blocked` + watermark 不越过）语义不变；`MAX_CONTENT_CHARS` 与 `store.add()` 的拒收不改。
- 自动按 `projects.db` / `project_folders` / cwd 规则推断 `project:` 标签，**live 写入与归档共用同一条命名规则**。

### 2.5 可观测（Observability sidecar）

独立文件 `ledger_obs.db`（与主库同目录，WAL），**四层**：

1. **事件层 `recall_event`**：每次 prefetch 一行——`query_hash/query_trim(≤200字)/query_len/query_lines`、`count/candidates/skipped_ledger`、`coverage_min/max`、`outcome(ok|empty|error)`、`duration_ms/search_ms/search_source(search|cache)`、`origin(live|replay|fixture)`、有界 JSON `tiers_json`（四层漏斗：`budget/effective_budget/carry_in/searched/candidates/kept/dropped_duplicate/dropped_low_coverage/budget_cut/duration_ms/matched_ids`）与 `items_json`（≤30 条：id/ver/tier/score/coverage/missing），外加 `corpus_missing_json`（全库 df=0 的 query 词）与 `missed_json`（未被注入候选的缺词）。增量列描述“实际送去检索的 query”与截止时间/索引构建：`query_used_trim/query_used_len/query_used_flags`（`last_user`/`code_block`/`truncated` 逗号串）、`deadline_hit(0|1)` 与 `build_ms`（本次召回内同步建/重建索引毫秒，含增量维护；预热线程耗时不算）；`query_*` 五列仍描述宿主传进来的**原始** query（`why-query` 回放与跨版本对比不断）。
2. **代理信号层 `observe_ref`**：`lexical_reuse`（下一轮文本命中上一次注入批 ≥2 个罕见词）与 `searched_again`（刚注入又去搜）。**仅作代理信号（`ref(proxy)`）**，只用于候选清单，**不自动删除/修改任何记忆**。
3. **派生汇总 `obs_daily` / `obs_memory_day`**（保留 180 天）：按天固定桶直方图（耗时分位 `*_est`、覆盖度、注入条数）、四层漏斗、丢弃原因、top 缺失词/query、模板 query 计数、代理信号计数、`rollup_seq` 幂等序号。
4. **热分析报告**：`core.obs.cli` 的 4 个问题模板 + 1 个运维子命令（见 §4）。

**生命周期与硬约束**：原始事件保留 **14 天**，sidecar 硬上限 **20MB**（超出时从最旧日整日删 raw，**今天永不删**；仍超则 VACUUM 并在 `obs_meta.cap_overflow` 标记）；`obs_daily`/`obs_memory_day` 保留 180 天；rollup 只收 `origin='live'`（回放数据永不固化进日汇总）；维护跑在现有 3 小时归档 cron 里，每天一个短事务。

### 2.6 tags：`role` 只属于 `raw_turn`

- `role`（`role:user` / `role:assistant`）的语义是「这句话是谁说的」，**只对 `kind='raw_turn'` 行有意义**；
  非对话行（`fact` / `preference` / `procedure` / `entity` / `decision` 等）不携带 `role:*` tag。
- 迁移教训：一次历史迁移把旧的 `role` 列搬进 tags 时沿用了列默认值 `user`，把「调用方没说」固化成了一次
  未声明。**迁移类改动必须按 `source` 推导语义，不得沿用列默认值**。
- 写入侧已正确：`on_memory_write`（add/replace，`source=memory_mirror`）与 `memory_add`（`source=tool`）不写
  `role:` tag。历史脏行用 `tools/clean_role_tags.py` 按语义谓词清洗
  （`kind != 'raw_turn' AND (' ' || tags || ' ') LIKE '% role:user %'`，不分存活/死行、不按 scope/source 过滤）；
  因为 `supersede` 把 tags 合并为并集（继承且不回填），残留的脏行会一代代续播，**清洗必须一次覆盖全部存活
  脏行**。脚本不碰 `graveyard`（已删除历史不参与继承与召回，保留策略 = 保留原样、不追溯清洗）。
- 清洗只改 `memories.tags`（移除精确等于 `role:user` 的 token、其余顺序不变），默认 dry-run、`--apply` 单事务、
  幂等可重跑；`role:user` 是唯一被清的历史语义值，不写 `role:agent`、不动 `raw_turn` 行。
- 只读验收口径：`--db` dry-run 用 `file:...?mode=ro` 打开；本机 WAL 库上 SQLite 会建立 0 字节 `-wal` 与 32KB `-shm`
  辅助文件，主库 sha/字节与全部行逐位不变——验收“只读”以**主库 sha256 + 行数据**为准，不看目录项/mtime。

### 2.7 obs 投递三态、时钟基准与分位式（issue #2）

**投递三态（`delivered_at` / `injected`，不加列、不回填，NULL 永不当 0）**：

| 状态 | 谓词 | 含义 |
|---|---|---|
| `undelivered` | `delivered_at IS NULL` | 事件未到投递段（`injected`/`injected_ids` 也 NULL） |
| `injected_missing` | `delivered_at IS NOT NULL AND injected IS NULL` | 加列前/旧调用投递的 legacy 行，**不可回填、不得当 0** |
| `recorded` | `injected IS NOT NULL` | 投递段已发生；`injected=0` 且 `injected_ids='[]'` = 投递但零注入 |

- `injected` / `injected_ids` **只由** `ObsStore.record_delivery` 一条 UPDATE 写（`AND delivered_at IS NULL` 幂等）；
  `RecallEvent.delivered_at` 是只读字段（不进 `ROW_COLUMNS`/`to_row`）；判定函数唯一：`core.obs.model.delivery_state()`。
- `obs_daily.delivery_json`（additive，schema_version 仍 1，旧行 `'{}'`）键冻结：
  `{"delivered","undelivered","recorded","missing","injected_sum","zero_n"}`，满足
  `recorded + missing == delivered`、`delivered + undelivered == events`；`injected_sum` 只累加 `recorded` 行，
  `zero_n` 数 `injected == 0` 的 `recorded` 行。
- `health["delivery"]`：`covered_events / delivered_n / undelivered_n / recorded_n / missing_n / injected_sum / zero_n /
  avg_per_recorded (= injected_sum / recorded_n，只对 recorded 行) / detail_coverage (= recorded_n / delivered_n) /
  uncovered_events`；旧 rolled 行（`delivery_json='{}'`）计入 `uncovered_events`（unknown），不进任何分母、不算 0。
- **`obs_daily.injected_n` / `obs_memory_day.injected_n` 是「检索侧注入条目数」（`sum(count)` / `items_json` 行数），
  与投递列 `recall_event.injected` 不是同一口径**；列名与数值冻结不变。

**时钟基准**：

| 字段 | 含义 | 格式 |
|---|---|---|
| `recall_event.ts` | 搜索时刻（prefetch 发起） | `%Y-%m-%dT%H:%M:%S.mmmZ` |
| `recall_event.delivered_at` | 投递时刻（宿主落库后 `record_delivery` 写） | 同上 |
| `injection_ledger.injected_at` | claim 时刻（`claim_injections` 写） | `%Y-%m-%dT%H:%M:%S+00:00` |

- `python -m core.obs.cli join-claims` 把窗口内事件的期望注入 id（`injected_ids`；legacy 行回退 `items_json`）与主库
  `injection_ledger` 按 `(session_id, memory_id)` + 时刻容差 join：**默认 `--align delivered_at`、`--tolerance-s 120`**
  （clamp `[0, 3600]`）；`--align ts` 是显式降级（stderr 打 `WARNING: --align ts uses search time...`，JSON
  `align_warning` 非空）。同一 join 不得拿 `ts` 当投递时刻，否则跨分钟投递会被误判成 `zero_claim`。
- 时间解析唯一入口 `core.obs.model.parse_utc_ts`（`...Z` / `+00:00` / 无时区按 UTC；失败返回 None 不抛）。

**分位式（冻结）**：

- 原始值分位唯一公式 `core.obs.model.linear_quantile(values, q)`：`k = q*(n-1)`，`f=floor(k)`，`c=min(f+1,n-1)`，
  `f==c` 取 `v[f]`，否则 `v[f]+(v[c]-v[f])*(k-f)`；返回未四舍五入 float，空 → None，`q∉[0,1]` → ValueError。
- `hist_percentile` 保留不动，但只是**桶估计**（`target=max(1, q*total)` 桶内线性；`HISTS['dur']` 17 桶
  `0-1,1-2,2-5,…,60000-120000,>120000ms`，末桶开区间取下沿），字段一律带 `_est`，**不得叫分位**。
- `health.quantile_method = "linear(k=q*(n-1))"`；`latency_ms` 增 `p50_exact/p95_exact/exact_n/exact_basis/exact_note`
  （`search_ms` 增 `p50_exact/p95_exact`）：精确总体 = 窗口内 origin 过滤后、`cold_start==0` **且
  `matched_prefix==''`**（排除模板短路，issue #1）的 raw 行；窗口含任何
  rolled 天时精确字段为 `None`、`exact_basis="none"`、`exact_note="rolled_days_in_window"`（不拿旧桶伪造精确值）。
  rollup 不算分位（只累加直方图）。`render_health` 末尾固定输出 `quantile_method` 脚注行。

### 2.8 obs 热 store 外部写检测（issue #1 主张四）

- **缺陷**：`_sync_index` 的 adopt 分支（`st.index is not None and not _store_dirty`）原来看不到 `dv != _dv_seen`，
  直接把本进程 `entry.current` 当新状态采纳并把 `_dv_seen = dv` 抹平 → 热 store 在跨进程写（cron archiver /
  service / 另一个 Hermes 进程）之后**永远看不到新行**，直到重启。修复：adopt 分支条件加 `and dv == self._dv_seen`；
  `dv` 变了就走既有 `_publish_from_meta(reason="external")` 路径（>128 行走 overlay、≤128 行 / branch_switch 走
  `_full_state_from_db`）。不引入 watermark/新表/新列，不改 `_classify`/overlay 机制/锁顺序。
- **无变化也是 clean**：`_classify` 无 added/removed/changed（只写 `injection_ledger`/watermark/`tokens` 等不改
  meta 快照的列）时 `_publish_from_meta` 不发布新 state，`_sync_index` 按 `entry.epoch` 未变标 `sync=clean dirty=none`
  （不产生新 overlay 层）。
- **标签语义（冻结）**：
  - `sync=full dirty=external build_ms≈0`（0.001–0.05ms）= adopt 了同进程另一 store 已发布的 state（不是重建）；
  - 外部行变化后的正路标签：>128 行 → `sync=incremental dirty=external build_ms>0`（overlay / 含删除走
    `removed_ids` shadow）；≤128 行或 branch_switch → `sync=full dirty=external`（`_full_state_from_db` 重建，
    kind 一律 `full`）；无 meta 变化 → `sync=clean dirty=none`。
  - 「为什么没走增量」看 `phase_json.sync/dirty` 与行数阈值（`SMALL_STATE_REBUILD_ROWS=128`），不新增
    `rebuild_reason` 字段/列。
- **已知可接受代价（不优化）**：外部进程写完、同进程 A 先同步发布新 state 后，同进程 B 的 `dv` 也已变化，
  B 会再从 meta 同步一次（与 A 的发布重叠但幂等，cost ≈ meta 扫描 + 少量 overlay 行，量级 ms，不是全量重建）。
- 验收只认探针：热 store 跨进程 add/update/delete → 新行可见且标签如上（现网 38 列窗口内无正样本，仅作无回归辅助行）。

**模板/通知类 query 头部短路（issue #1 主张一，2026-12-29）**：

- 白名单五族（字节级、只在 index 0 匹配，不 strip/casefold/正则、不泛化 `[xxx:`）：
  `[discussion:`、`[internal notification`、`[important:`（**复合**：其后可选一个空格再要求
  `background process ` 机器头，`[important: 用户正文]`/`[member-quoted important: …]` 不命中）、
  `[async delegation batch complete`、`@url:`；`[async delegation complete — deleg_…]` 不命中（不擅自加第六前缀）。
  运维扩展：`LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES`（`;`/换行分隔、4–64 字符、无控制字符、不得只含 `[`/空白、
  去重保留首个、≤16 条；非法条目跳过并写 `config_warning`，文案
  `invalid LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES entry {e!r}; ignored`）。实现：`core/query_clean.py`
  `match_template_prefix()` / `parse_template_prefixes()`（纯函数，不读 env）。
- 接线：`queue_prefetch` / `prefetch` 在 `clean_prefetch_query` **之前**判定；命中即不碰 store（不取/清 cache、
  不 claim、不触索引/预热），`prefetch` 写一条 recall_event（**不调 `skip_prefetch`**）后返回 `""`；`queue_prefetch`
  命中直接返回并清掉该 session 的缓存。命中计数由 obs 记录（`matched_prefix` + daily `shortcircuit_n`/`shortcircuit_prefix`）。
- 事件形态（`build_event(..., matched_prefix=...)` 冻结）：`outcome='empty'`（**不改 CHECK**，身份 = `matched_prefix != ''`，
  派生谓词 `effective_empty = outcome=='empty' AND matched_prefix==''`）、`count/candidates/skipped_ledger/query_terms=0`
  （跳过 `_query_terms`，不触分词器）、`warm_ready=1`、`deadline_hit=0`、`cold_start=0`、`build_ms=0`、`search_ms=0`、
  `search_source='search'`、`query_used_trim/len/flags=''/0/''`、`phase={}`、`tiers=[]`、`items=[]`、`coverage=None`、
  `duration_ms` = 实测耗时。新列 `recall_event.matched_prefix TEXT NOT NULL DEFAULT ''`（additive，schema_version 仍 1，
  旧行 `''`）。
- 统计口径：sc 进 `events`、字面 `ok_n/empty_n/error_n`、`delivery` 三态与 `shortcircuit_n/shortcircuit_prefix`
  （`obs_daily` additive 两列，旧行 0/`'{}'`），**不进** `zero_hit_n`、`dedup_empty_n`、count/coverage/dur/search_dur 直方图、
  `max_dur_ms`、`cold_n`、`search_n/cache_n`、`repeat_query_n`、`multiline_n/multiline_zero_hit_n`、
  `missing_terms/template_missing_n`、`top_queries`、`long_query_low_cov`，也不进 #2 的 `p50_exact/p95_exact/exact_n`
  与 `bad_queries`/`advice` 的 raw-detail 统计（R2/R3/R4 样本/R7/Q3 分桶）。`health` 输出
  `shortcircuit={"n","rate","prefixes"}` 与 `empty_n_effective = empty_n - shortcircuit_n`；`zero_hit_rate` 分母仍
  `events`（含 sc）、分子已排除 sc。`render_health` `events` 行显示 `effective_empty=`，并新增 `shortcircuit` 行。

---

## 3. 目录结构

```
core/                    # 纯库：无 Hermes 导入、无网络、无模型
  paths.py               # ledger.db / ledger_obs.db 路径解析
  taxonomy.py            # kind 白名单 + 标签门控 + content_hash
  store.py               # LedgerStore：SQLite WAL、BM25 检索、四级检索、注入账本、统计
  retrieval.py           # 分词选择（jieba / bigram）+ BM25 打分
  query_clean.py         # prefetch 入口 query 清洗（纯函数：取末轮 user / 去代码块 / ≤800 截断）
  lifecycle.py           # supersede / delete / restore / decay / prune / duplicates
  models.py              # Memory / Evidence / TierTrace / TieredResult
  _score_hygiene.py      # 可选 facade 卫生层（coverage boost，默认关）
  _backend.py            # 打分后端装配：Rust 内核探测/attach/熔断，失败回退 Python
  obs/                   # 可观测 sidecar（store/api/model/rollup/report/cli）
adapter/
  provider.py            # LedgerProvider(MemoryProvider)：prefetch/sync_turn/8 个工具
  archiver.py            # state.db → ledger 归档（幂等/窗口/对账报表）
  topics.py              # 确定性 topic 标签与 project 规则
plugin/
  install.py             # 安装到 HERMES_HOME/plugins/ledger
  ledger/__init__.py     # 加载入口 register(ctx) → register_memory_provider
  ledger/cron/ledger_archive.py  # 零模型 cron 任务体（归档 + obs 维护）
vendor/brain4agent/      # 逐字节保留的 B4A tokenize.py / simhash.py（Apache-2.0）
vendor/ledger_core_rs/   # 构建产物 ledger_core_rs.abi3.pyd/.so（tools/build_rust.py 生成，入仓）
native/ledger-core-rs/   # Rust 打分内核源码（Cargo.toml + src/ + 自包含基准；不进 plugin）
tools/build_rust.py      # maturin 构建脚本（abi3-py311，写 vendor/ledger_core_rs/）
tests/                   # pytest 单元测试 + venv_smoke + e2e 隔离脚本
NOTICE                   # 第三方归属
```

---

## 4. 使用指南

### 4.1 安装（作为 Hermes Agent 插件）

```bash
python plugin/install.py <HERMES_HOME> --allow-real
# 拷贝 __init__.py + plugin/ledger/ + core/ + adapter/ + vendor/ 到 <HERMES_HOME>/plugins/ledger/
```

在 `<HERMES_HOME>/config.yaml` 启用 provider 并重启 Hermes：

```yaml
memory:
  provider: ledger
  memory_enabled: true
```

> `install.py` 只装文件、不改配置；激活是单独一步。装完必须重启宿主进程，运行中的进程不会热加载插件代码。

路径解析（优先级从高到低）：显式参数 > `HERMES_MEMORY_DB`（文件全路径）> `HERMES_MEMORY_HOME`（目录）> 默认 `%LOCALAPPDATA%\hermes-memory\ledger.db`（POSIX：`~/.local/share/...`）。

### 4.2 环境变量（常用）

| 变量 | 默认 | 作用 |
|---|---|---|
| `LEDGER_TIER_BUDGETS` | `2,3,2,3` | 四层预算（session,project,profile,global） |
| `LEDGER_FINAL_LIMIT` | `10` | 单次召回最多注入条数 |
| `LEDGER_PER_TIER_LIMIT` | `8` | 每层候选上限 |
| `LEDGER_MIN_COVERAGE` | `0`（关） | 每层准入门槛（0~1）；非法值回退默认并写 `memory_stats.config_warning` |
| `LEDGER_SEARCH_DEADLINE_MS` | `4000` | `tiered_search` 内部截止时间（ms；`0` 关闭）；非法值回退默认并写 `memory_stats.config_warning` |
| `LEDGER_WARM_WAIT_MS` | `7000` | 首查等待后台预热/全量重建的**独立**预算（ms；`0` 无限等）；不计入 `deadline_ms`，非法值回退默认并写 `memory_stats.config_warning` |
| `LEDGER_MEMORY_SEARCH_DEADLINE_MS` | `2000` | `memory_search` 工具（`search()` 与 `tiers=true` 两条路径）的宽松截止时间（ms；`0` 关闭）；非法值回退默认并写 `memory_stats.config_warning` |
| `LEDGER_EN_STOPWORDS` | `1` | 英文 query 虚词过滤；`0` 关闭 |
| `LEDGER_ZH_STOPWORDS` | `1` | 中文 query 闭类虚词过滤；`0` 关闭；非法值回退默认并写 `config_warning`；与 `LEDGER_HYGIENE` 相互独立 |
| `LEDGER_TOKENIZER_BRANCH` | `bigram` | 分词分支：`bigram`（默认）或 `jieba`（显式开启，vendored 0.42.1）；非法值/jieba 不可 import 回退 `bigram` 并写 `config_warning`（见 §7.2） |
| `LEDGER_HYGIENE` | `1` | 卫生层总开关（`0` 关闭 coverage boost） |
| `HERMES_MEMORY_OBS` | `1` | 观测总开关；`0` 时不建库、不读配置外文件（no-op 壳） |
| `HERMES_MEMORY_OBS_DB` | 主库旁 `ledger_obs.db` | sidecar 路径 |
| `HERMES_MEMORY_OBS_R7_MS` | 未设 | R7 延迟规则改用绝对阈值（覆盖相对基线） |
| `LEDGER_ARCHIVE_ROOT` / `_LOOKBACK_HOURS` / `_DATE` / `_REPORT_DIR` / `_DRY_RUN` / `_PROFILES` | — | cron 任务体的归档参数 |

### 4.3 记忆工具（暴露给 Agent 的 8 个工具）

`memory_search`（单作用域检索）、`memory_add`、`memory_supersede`、`memory_delete`、`memory_restore`、`memory_duplicates`、`memory_decay`、`memory_stats`（含 `last_recall` 与 `obs` 窗口摘要）。

`memory_search` 输入契约（P1-1）：`query` 超过 `MAX_TOOL_QUERY_CHARS=2000` 时按确定性“头 1000 + `\n` + 尾 999 + 词边界回退”截断（只用截断，不套 prefetch 清洗的角色头/代码块规则——工具 query 是显式调用原文）；两条路径都使用 `_tool_deadline_ms`（默认 2000ms，`LEDGER_MEMORY_SEARCH_DEADLINE_MS` 可覆写），超时返回已收集的部分结果、不抛错。返回 JSON 在原有 `query/count/results(/tiers)` 之外增量给出 `query_used_len`、`query_truncated`、`deadline_hit`；工具不写 `recall_event`、不扩 `origin`（`outcome` 规则不变）；单 scope `search(deadline_ms=0)` 默认不设限，现有调用方逐位不变。

### 4.4 归档与定时任务

```bash
# 一次性回填（先大窗口，再注册 cron——watermark 只前进）
python -m adapter.archiver --hermes-root <HERMES_ROOT> --lookback-hours 168 --report report.md

# 日常（rolling 72h，幂等）
python -m adapter.archiver --hermes-root <HERMES_ROOT>
```

以 Hermes 零模型 cron 注册（`no_agent=True`，脚本 `plugin/ledger/cron/ledger_archive.py`，建议每 3 小时一次）：它先归档，再调用 `obs.maintenance()`（rollup + 保留/容量清理）；obs 失败不影响归档结果。

### 4.5 热分析 CLI（观测数据怎么用）

前提：真实数据累积出至少 30 条事件后判断类规则才会触发（否则输出 `insufficient_window`）。

```bash
# 环境：在插件目录（或把仓库根目录加入 sys.path）
cd <HERMES_HOME>/plugins/ledger      # 或在源码仓库根目录

python -m core.obs.cli health            # Q1：最近有没有问题（24h 默认，--window 7d|30d）
python -m core.obs.cli advice            # Q4：下一步改哪里（R1–R9，带实测值/旋钮/证据/复核命令）
python -m core.obs.cli bad-queries       # Q3：哪类查询效果差（len / multiline / repeat / tier 四维 + worst_cell）
python -m core.obs.cli why-memory <id>   # Q2：某条记忆为什么没进来/进来了（8 步漏斗：exists→tier→term→relevance→budget→claim→injected→ref）
python -m core.obs.cli why-query --query "..."   # Q2 另一视图（或 --hash <query_hash>）
python -m core.obs.cli maintenance       # 手动跑一次 rollup + 保留/容量清理
```

通用开关：`--json`（与文本同构，便于脚本断言）、`--include-origin replay,fixture`（默认只看 `live`）、`--obs-db`、`--main-db`、`--now <ISO>`（冻结时钟做回放演练）、`--session <sid>`。退出码：0 正常，1 错误/旧 schema，2 无观测数据。

`health` 典型输出（字段口径冻结）：

```
== Q1 HEALTH window=24h (...) ==
events          : 42  (ok=30 empty=10 error=2)
hit_rate        : 0.71   zero_hit=0.24   error_rate=0.05
latency_ms      : p50_est=11.2  p95_est=48.0  max=233.4 | search_ms p95_est=40.1
search_source   : cache=0 / search=42
coverage        : p50_est=0.58  low(<0.4)=0.31
injected        : 118 rows / 42 events (avg 2.8)
drop_reason     : already_injected=210  budget=37  low_coverage=19  duplicate=8
tier_funnel     : session 12/9/7 ... | profile 40/22/18 ...
top_missing     : 示例词A×9 示例词B×7 ...
corpus_missing  : ... (n_terms=180)
zero_hit / dedup_empty : ...
ref(proxy)      : lexical_reuse=4  searched_again=3  memories_touched=6
obs_health      : suppressed_writes=0  size=1.8MB  raw_days=14  retention=ok
verdict         : 2 items flagged -> see Q4
```

**Q4 的 9 条规则（v1 冻结，阈值集中在 `core/obs/model.py`）**

| 规则 | 触发现象 | 指向旋钮 |
|---|---|---|
| R1 | 某层 `budget_cut` 占比高 | 抬该层 budget / 调 `min_coverage` |
| R2 | `low_coverage` 丢弃多，或缺失词里高频模板词 / df=0 词占比高 | query 清洗 / 停用词表 / 词表补词 |
| R3 | 长/多行 query 中**未被语义清洗改写**的那些覆盖率低（率 = low/pool，只数 eligible），或多行模板 query 零命中 | prefetch query 截取/去模板（取末轮用户文本） |
| R4 | 同 session 重复 query 占比高 | 区分“召回问题（zero_hit 高）”与“注入不生效（hit 高、看 ref）” |
| R5 | 跨层 `duplicate` 占比高 | 去重提前到 merge 前 |
| R6 | 注入多但 `ref(proxy)` 极低，且 zero_hit 低 | 注入位置 / 条数上限 / 文案长度（`dedup_empty` 高时先查 anchor 与压缩重注入） |
| R7 | `p95_est` 远超相对基线（前 7 日中位 × 2，或 `HERMES_MEMORY_OBS_R7_MS`） | 最慢层占比最高的层 |
| R8 | 非 `raw_turn` 的 live 记忆里，创建于 ≥3 天前且长期未被匹配的条数/比例超阈值（分母 = 非 raw_turn live 行；分母 < `r8_dead_min` 只记 note 不 flag；`raw_turn` 只作 INFO 行） | 死记忆候选清单（仅候选，需人工确认） |
| R9 | 注入多次但从未被引用的记忆 | 降权/合并候选清单（仅候选，live 窗口才算） |

**Q4 规则 v2.3（2026-12-27；其余规则、阈值与 `obs_daily` schema 不变）**

- **R3 分桶**：分类集中在 `core/obs/model.py`（`used_flags` 是 `query_used_flags` 的唯一解析入口：CSV → frozenset，去空、忽略未知值；`USED_FLAG_ORDER` 与 `core.query_clean.QUERY_USED_FLAG_ORDER` 同序并有测试钉住）。长/多行 query（`query_len > long_query_chars` 或 `_is_multiline`/`is_template_shape`，判定照旧）分四类：`eligible`（没有任何语义 flag；**只做了空白整理、`used_len < query_len` 但无 flag 的行算 eligible，仍留在 R3 分母**）、`cleaned`（带 `last_user`/`code_block`/`truncated`/`raw_truncated` 任一 flag → 进 cleaned INFO 分组并附 flags 分布，不进 R3 率）、`legacy`（旧行：`query_len > 0 and query_used_len <= 0 and 无 flag`，显式 `query_len > 0`，空 query 不算 → 记 `legacy_events=N`，既不进 cleaned 也不进 R3 分母）、`other`（非长非多行，与 R3 无关）。`long_query_low_cov_rate = low / pool` 只数 eligible；阈值 `r3_long_query_low_cov=0.10`、`r3_multiline_zero_hit=0.40` 不变。
- **R3 基准是 raw 明细**（`long_query_basis=raw_detail`）：`obs_daily` 没有 `query_used_*` 列，cleaned/legacy 只能从 raw 事件判；30d 窗口里 raw 已过期的 rolled 天无法分类、**整体不进 R3**，由 `long_query_rolled_days_no_raw=N`（health 字段 + 渲染行 `rolled_no_raw=N` + advice note）披露，不静默混入分母。本轮不加 `obs_daily` 列/不改 schema；30d 窗口也要精确计数归观测 schema v2 设计项。新输出：`health` 的 `long_query_pool / long_query_cleaned / long_query_cleaned_flags / long_query_legacy / long_query_basis / long_query_rolled_days_no_raw`，`advice` 的结构化 `r3_split`（与 R3 `measured`、health 同数字）与 notes 的 `R3 cleaned INFO: …` / `legacy_events=N` 行。改完 R3 的有效信号 = “单一用户轮、未被清洗改写、长（600–800 字级）query 覆盖率低”。
- **R8 死记忆（v2.3）**：候选集 = live 行中 `kind != 'raw_turn'` 且 `created_at <= now − r8_grace_days(3)`（3 天宽限期）；分母 = 非 `raw_turn` 的 live 行数；分母 `< r8_dead_min(30)` 不出 flag 只进 notes（`R8 not flagged: live non-raw_turn=… < r8_dead_min=30`）；`raw_turn` 单独一行 INFO（`raw_turn live=N`，按保留窗口回收，不计入死记忆）；阈值 `r8_dead_min=30 / r8_dead_ratio=0.20` 不变。`MainReader.live_rows()` 未改，kind/created_at 由新增的 `live_rows_detailed()` 读取；`health` 新增 `dead_memories` 块（无 main store 时为 `null`，渲染 `dead_memories   : -`）。
- **R7 说明（不改算法、不按 `warm_ready=0` 排旧行）**：旧行补的 `warm_ready=0` 与真降级不可区分，所以 R7 不按它过滤。**部署 #11 重启后 7 天内 R7 偏高属预期**（窗口里混着重启前的旧行）；要看重启之后的窗口请用 `--now` 或时间过滤。若要按“代码纪元”分段，需 `recall_event.semantics_epoch` 列（schema v2），列为待定项。

`memory_stats["obs"]` 同时给出 24h 摘要（读 `obs_daily` + `obs_meta`，不扫 raw），平时看一眼 `memory_stats` 就够。

---

## 5. 设计原则（为什么可以放心开）

- **fail-open**：观测路径全部 `try/except`，失败只累加 `suppressed_writes` 并把 `degraded` 置真；写入在调用方热路径锁之外；recall 永远不受影响。
- **有界**：单事件字段全部限长（query ≤200 字、items ≤30、每项 missing ≤5、matched_ids ≤10、error ≤200 字）；sidecar 20MB 硬上限 + 14 天 raw + 180 天 daily。
- **只诊断不行动**：报告只给“触发实测值 + 旋钮 + 证据样本 + 复核命令”，不自动改记忆、不自动改配置。
- **口径可复算**：所有分位以固定桶直方图落库再插值（字段带 `_est`）；跨 rollup 边界 raw 与 daily 不双计；回放数据（`replay/fixture`）不进日汇总。
- **旧库显式失败**：schema 漂移会得到 `stale obs schema: missing …; delete <path>` 的明确提示并进入只读降级，不会静默丢事件或报 `IndexError`。

---

## 6. 测试

```bash
python3 -m pytest tests -q          # 249 passed（jieba 分支 + bigram 分支；fresh clone: 247 passed, 2 skipped）
python tests/venv_smoke.py          # 仅标准库环境（bigram 分支）冒烟
```

需要 Python **3.11+**（使用 `datetime.UTC`/`dataclass(slots=True)`）；`pytest` 和 `jieba` 可选（有则跑 jieba 分支与完整用例，无则 bigram 兜底）。部分 `tests/e2e/*` 宿主链路测试需要本机有 Hermes Agent 源码树，缺失时自动跳过。

---

## 7. 已知边界

- 单人、单机、本地 SQLite；并发安全限于单进程多线程（`ObsStore` 全部入口 `RLock`），不是分布式存储。
- 代理信号（`lexical_reuse` / `searched_again`）是**启发式代理**，不是“模型真的用了这条记忆”的因果判断；死记忆/冗余记忆只给候选清单。
- `why-memory` / `why-query` 逐事件回放只在 raw 窗口（14 天）内可用；更早只能看 `obs_daily` 汇总。
- `query_terms` 只作粗量纲（去重 token 数，未做 fuzzy 展开），不与 coverage 分母比较。
- 极少数情况下 WAL 自动 checkpoint 会让单次观测写入偶发到几十毫秒（在锁外、可接受）；报告不承诺 p99。
- 事件层的 `channel` 目前恒为 `'recall'`：记忆工具（`memory_search`）的主动查询暂不产生 `recall_event` 行，rollup 只统计 `channel='recall'`。
- 事件级 `candidates` 是 admit 前口径（各层 `kept` 之和），`tiers_json[].candidates` 是各层 search 在 `limit` 内的原始命中数——同名不同含义；`tiers_json[].budget_cut` 在 admit 循环内计数。
- 折叠重组（C2）：`on_pre_compress` 只产 carry text（`## ledger carry (pre-compression)`，最多 20 条已锚定 active 行，模板 `{carrier_line} (ledger:{memory_id} v{version})`），不再重注入、不清台账；失效与可重注入资格在折叠后下一次 `sync_turn(messages=…)`（transcript 里必须带 `_compressed_summary` 消息）结算：carrier 已从存活 transcript 消失的条目标 `released_at`（行保留、可重注入）并计 `carried_n`/`gone_n`，unbound 行只在非摘要消息里按 `carrier_line` 补绑（多条命中取最新），找不到则释放。已释放行不再计入“本 session 已注入”。
- 会话轮换（压缩后新 session）：`on_session_switch(reason="compression")` 只把 active 的注入台账行搬到新 session（`recall_event.session_id` 不跟着搬，已释放行留在旧 session 作历史）；因此全窗口 join 对账只在同一 `session_id` 内成立，跨轮换的会话按 `memory_id` 对。轮换后迁移来的行按上述折叠语义结算，允许重新注入。
- carrier 对账观测入口只有 `memory_stats["carrier"]`：`alive_n/carried_n/gone_n/unbound_n/carried_unknown_n/released_n` 是进程/会话内累计，随会话轮换或进程重启归零；`ledger_active_n` 是主库实时在册数。它不进 obs CLI（`health`/`advice` 读 sidecar 的 14 天窗口，口径不含主库台账状态）。
- `injection_ledger` 的 `carrier_line`/`released_at` 是增量列；旧库首次打开时惰性 `ALTER`，旧行 `released_at IS NULL`（active）、`carrier_line` NULL（无字节可判，按 gone 计 `carried_unknown_n`）。已在加 CHECK 之前迁移过的旧 sidecar 的 `channel` 列没有 CHECK 约束，非法值靠写入侧保证。
- prefetch 入口清洗（`core/query_clean.py`，纯函数、确定性、幂等）只在 `adapter/provider.py` 的 `queue_prefetch`/`prefetch` 生效：换行归一 → 去围栏代码块（`code_block`，只有代码时回退不删）→ 多角色 transcript 取末轮 user 块（`last_user`，只识别围栏外的角色头）→ 空白整理 → 超 800 字取头 400 + 尾 399 带词边界回退（`truncated`）；单遍结果不是不动点（截断接缝把中段 `User:`/围栏标记顶到行首、或外围空白剥掉后露出 4 空格缩进的角色头）时循环至固定点（每步变化都严格变短，终止性由长度递减保证，无魔法轮数上限；flags 跨轮累积，描述相对原始输入的变化），保证 `clean(clean(x).text).text == clean(x).text`。`core` 的 `search/tiered_search` 与 `memory_search` 工具**不做隐式清洗**（金标对原始输入逐位一致）。判断清洗是否生效看 `query_used_len` 分布与 `query_used_flags`；R3 的长/多行判定仍按 raw 的 `query_len/query_lines`（规则 v2.3 在这之上按语义 flag 分桶，见 §4.5）。清洗后的 used query 同时是 prefetch 缓存键、`hit_window` 取词与 `last_recall.query` 的来源。
- 首查等待预算（P2）：`prepare()` 在取 `_search_lock` 之前、两把锁之外等待后台预热/全量重建，预算独立为 `LEDGER_WARM_WAIT_MS`（默认 7000ms，宿主 8s join 内）；等待不是搜索工作量，不计入 `deadline_ms`。`_plan_sync()` 只做增量/干净判定：干净或增量（毫秒级）不等待；需要全量重建（首次加载、物理删除、token branch 切换）时起后台单飞预热线程并只等不建；预算耗尽才降级（全零 `TierTrace` + `deadline_hit=1` + `corpus_missing=()`，`cold_start=1` 由 provider 按"进程内首查"置位）。`memory_search` 工具的等待预算取自身 `_tool_deadline_ms`。
- 内部截止时间（`tiered_search(deadline_ms=…)`，默认 4000ms）**从各层索引就绪之后起算**：先解析/建好本次要用的层索引（耗时计入 `build_ms` 与 duration，不计入 deadline），再开始计时；只在**每层开始前**检查：`deadline_hit=1` 的唯一条件是“某一层开始前已超时、因而跳过该层（至少一层未执行）”，此时剩余层补零值 `TierTrace`（`kept<=candidates`、`candidates==sum(kept)` 恒等式保持）。四层全部跑完即使总耗时超过预算也不算命中。截止时间不中断已在运行的层（不保证单层上界），`corpus_missing` 与 `deadline_hit` 无联动、总是正常计算返回（唯一例外：后台预热在预算内没完成、全局索引尚未就绪时返回降级空结果且 `corpus_missing=()`）。`outcome` 定义不变（异常→`error`、无注入→`empty`、否则 `ok`）；`deadline_hit`/`build_ms` 落增量列（旧行 `0` = 未观察）；`memory_search` 工具走自己的宽松截止时间（默认 2000ms，见 §4.3）。第一版只进 raw 事件列，不进 `obs_daily`、`health` 文本输出与 Q4 规则。
- 索引增量维护快路径（P1-cheap）：行级快照不再携带 `tokens` blob（`_meta_rows` 只读 id/kind/tags/token_branch/superseded_by/version；tokens 仅对实际变化的行经 `_fetch_tokens` 分块按 id 取）；`_plan_sync()` 用单条聚合 SQL 探测（`COUNT(*)` + 分支不符行数，5k 行约 15ms）代替整表 meta 扫描，`_sync_index` 每次同步只读一次轻量 meta；外部实例写入后首查 prepare 从 ~100ms 降到 ~15ms 量级（实测 4k 副本：plan 32ms→ 热缓存 15ms、外部写后 tiered 总计 ~95ms、clean 10.9ms）。
- 索引维护与后台预热：任意 `memories` 写入后不重建全量——用 vendor `add_document`/`set_document` 增量维护全局索引（`self._index`，global 层直接复用它，不再建第二份）与各 scope 缓存；单行快照（`id/kind/tags/superseded_by/version/tokens/token_branch`，存内存、不建新表）与 `PRAGMA data_version` 做 diff，`_invalidate` 是唯一失效/增量入口；物理删除（vendor 无 remove）、token branch 切换或首次加载才走全量兜底，且只丢弃受影响的 scope 缓存（不整表清空）。`provider.initialize` 起 daemon 单飞预热线程（`store.start_prewarm`；**调用方契约**：必须把本次 `tiered_search` 会用到的全部 scope 传进预热，provider 已传 session/project/profile；未预热的 scope 首次检索仍会在请求线程懒建，列为 P2 backlog；快照按 `SNAPSHOT_CHUNK=400` 行分块读、块间放 `_conn_lock`，安装前用 `data_version`/`_write_gen` 校验快照未被写穿；GIL 让出在构建/分词/候选循环内按“计数 或 距上次让出 ≥10ms”触发；GC 只在本次 build 内暂停：`gc.collect() → gc.disable() → finally 只 gc.enable()(若原先启用，不做装后全量 collect，避免首查尾部 150–270ms gen2 停顿)`，**禁止 `gc.freeze()`**；构建期不持锁，完成后在锁内原子安装并把此前已缓存的 scope 索引一并重建，期间 DB 有写入则丢弃重试）。**任何全量重建（物理删除、token branch 切换、首次加载）都只在后台单飞预热线程分片执行**，请求线程只经 `prepare()` 在锁外等待 `WARM_WAIT_MS` 或降级，不在请求线程做全量重建（删除后立即 prefetch：`build_ms≈0`，总时长=后台构建时长，期间心跳间隔 <1s）。增量结果与 fresh 全建逐位一致（`tests/test_index_maintenance.py` 随机 add/supersede/delete 差分）。约定：`tx()` 提交不再清索引，但**修改 `memories` 的写路径必须显式 `mark_dirty()`**（置 dirty + 递增 write_gen；遗漏 = 静默陈旧索引）。
- 维护约定（索引缓存）：`tx()` 提交**不再**兜底清空 BM25 索引/作用域缓存（`claim_injections`/`record_injections`/release/`set_watermark` 等台账写每轮多次提交，清缓存会让下一次检索重付全量建索引）；因此**凡是修改 `memories` 表且影响检索文本/标签/一致性（supersede、delete、restore、access_count/weight 等）的写路径必须显式调用 `mark_dirty()`**，新增写路径漏调 = 静默使用陈旧索引。`store.add`/`batch`/rollback 与 `core/lifecycle.py` 各写路径已覆盖（守卫：`test_memory_writes_update_index_incrementally_and_delete_rebuilds`、`test_incremental_matches_fresh_rebuild_bit_for_bit`）。
- GIL 分片让出（P2）：`_yield_gil()`（`time.sleep(0)`）只出现在循环边界——单 scope 候选循环每 64 条或距上次 ≥10ms、`_tiered_search_run` 每层开始前、预热分词每 8 行或 ≥10ms、预热建索引每 `PREWARM_CHUNK=8` 条或 ≥10ms；**不改变任何打分/排序/去重/截断逻辑**（9 条金标与增量差分逐位一致）；`deadline_ms` 是墙钟，让出时间计入即可，超时仍走"已收集部分结果"路径。仍不可中断的是 vendor `index.search(query, top_k)` 单次调用（vendor 冻结，不改）。
- 双锁（P1-2）：`LedgerStore` 用 `_conn_lock`（sqlite 连接 + 写侧状态：`_dirty`/`_write_gen`）与 `_search_lock`（`_ensure_index`/增量与全量重建/候选循环/coverage/`corpus_missing`/索引快照安装）两把锁，锁序只允许 `_search_lock → _conn_lock`；写路径（`add`/supersede/rollback/prune/`claim_injections`/`record_injections`/`set_watermark`…）只拿 `_conn_lock`，长搜索评分阶段不持 `_conn_lock`（一次 `add` 从 658ms 降到 ≤50ms 量级）；并发搜索仍由 `_search_lock` 串行；搜索取定快照后与后续写入隔离（读快照语义，看不到刚提交的行）。
- 主库 `ledger.db` 与 `ledger_obs.db` 都是 `journal_mode=WAL` + `synchronous=NORMAL`：断电最多丢最近一批提交、不损一致性；台账侧后果是同一条记忆可能重复注入一次，下一轮自愈。

**旧观测库（`ledger_obs.db`）的兼容承诺**（已有 sidecar 的人升级后按这几条兑现）：

- `cold_start`：进程内第一次检索（建索引那一次）标 `cold_start=1`，只进 `cold_start.n/max`，不进时延直方图与 R7；该列出现之前写入的旧行默认 `cold_start=0`，语义是“未知，按 warm 处理”，不追溯修正。
- 时延直方图 `dur` 固定 17 桶，边界 `1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 60000, 120000`（ms），末桶开口（`p95_est` 取下沿并标 `p95_ms_open=true`）；`obs_daily` 一旦落库，桶边界不再改动（动它就要迁 180 天日汇总）。
- 结构变更分两类：**增量列**（可空或常量 `DEFAULT`）必须登记在 `core/obs/store.py` 的 `ADDITIVE_COLUMNS` 白名单，打开旧库时幂等 `ALTER TABLE ADD COLUMN` 补齐，`schema_version` 不变（仍为 1）；改名 / 改类型 / 改约束 / 删列 / 改语义属**语义变更**，必须升 `schema_version`。
- 遇到未知的更高 `schema_version` 的 sidecar：只读降级（不写、不迁移）；缺必需列且不在白名单：明确报 `stale obs schema: missing …; delete <path>`，不静默丢事件。
- 加列迁移只补列、不改已有行：旧行的取值与统计口径保持不变。
- 投递段两列 `delivered_at TEXT`（NULL = 未投递/未观察）、`channel TEXT NOT NULL DEFAULT 'recall'` 同属增量列；`obs_meta.delivery_epoch_id` 在首次建库或升级后首次打开时写一次（旧行 `id <= epoch` 视为投递状态未观察），之后不再刷新。
- 投递明细两列 `injected INTEGER` / `injected_ids TEXT`（JSON 字符串数组）同为 ADDITIVE 惰性迁移列，由 `record_delivery(event_id, injected_ids=None, at=None)` 在同一条 UPDATE 回填：`None` 保持两列 NULL（旧调用形态），`[]` 写 `0`/`'[]'`（已投递零注入），未投递行两列 NULL 是合法半途信号；幂等与 retention 命中 0 行静默 no-op 不变，`injected_ids` 与注入台账按 `(session_id, memory_id)` join 对账。
- 服务化骨架（协议 v0，2026-12-27）：新增 `service/`（`python -m service --port 0 --state-dir <dir>`）——loopback HTTP/1.1、`service.json` 原子写入（protocol/pid/port/token/started_at/server_version）、`GET /v1/health` 免鉴权、其余 `POST /v1/<method>` 需 `Authorization: Bearer <token>`、仅接受 loopback 来源、请求体上限 4MB（`Content-Length` 检查，流式拒绝）、写类方法按 `(instance,id)` 幂等（TTL 10min / LRU 1024）；方法表共 15 个：协议 v0 的 13 个（`instance.initialize/shutdown`、`prefetch`、`queue_prefetch`、`sync_turn`、`session.switch/end/pre_compress`、`memory.write`、`anchor.carrier`、`turn.start`、`tool.call`、`tools.list`）加上 `maintenance.archive` 与 `service.stop`。`adapter/service_client.py` 为 stdlib 薄客户端（线程本地长连接、失败重读 `service.json` 重试一次、`call_degraded`）；`adapter/service_provider.py` 为 `LEDGER_TRANSPORT=service` 时的薄 provider（prefetch 失败→`""`、tool 失败→`{"error": ...}` 字符串、hooks/sync no-op、业务 400→`{"error": message}`）；`plugin/ledger/__init__.py` 按 `LEDGER_TRANSPORT`（默认 `inproc`）选择 provider；`plugin/install.py` 打包 `service/`。已知限制：Windows 硬杀进程不会清理 `service.json`（客户端对失效文件按服务不可用降级）；优雅停止/重启已实现（`python -m service stop|restart`，走 `service.stop` 端点），服务重启后 adapter 自动重连并重放 `instance.initialize`。
- 单 scope 工具结果补齐 additive 键 `build_ms`（`SearchResult.build_ms`，与 `deadline_hit` 并列；`memory_search` 两条路径返回 `build_ms`）。
- 入口校验（V1 批次 + #3b，2026-12-27）：`memory_search`/`memory_add` 的 `tags` 上限 **1024**（单 tag 仍 ≤128 字）；**新 `tags/kinds` 组合的 scope BM25 不再在请求线程同步构建**——`tiered_search`/`search` 经 `prepare(scopes=…)` 把所需 scope 并入后台单飞预热（`_warm_scope_keys` 并集；worker 用内存快照分片构建、让 GIL、GC 作用域暂停、安装前 gen/dv 校验），请求线程只在锁外等待 `WARM_WAIT_MS`（`memory_search` 用自身工具预算），超时降级返回空/已得部分并置 `deadline_hit=1`，请求路径 `build_ms=0`；增量 delta 也由 worker 应用；prefetch/queue_prefetch 原始 query 超 `MAX_RAW_QUERY_CHARS=65536` 先截尾并置 `query_used_flags` 末位 `raw_truncated`（不改前三 flag 相对顺序）；`memory_search` 工具参数：args JSON ≤256KB（超限返回 error 字符串）、`tags` ≤1024×128 字、`kind` ≤32、id ≤128；`memory_add` tags 同上限；`sync_turn` 改为截断+warning（user/assistant 各 ≤100k、`messages` 取最后 200 条且 ≤200k 字、turn 文本 ≤100k，不再整条丢弃）；`on_memory_write` content/previous ≤100k 截断+warning；`memory_duplicates` 结果分组 ≤200 并返回 `count/returned/truncated`；`memory_decay` `factor∈(0,1]`/`floor∈[0,1)`/`max_fraction∈(0,1]` 越界回退/clamp + `config_warning`；`anchor_carrier` ids ≤1000 且每 id ≤128、carrier ≤128；`_scope_cache` 加 LRU（`MAX_SCOPE_CACHE=16`，最旧淘汰）。
- obs 归因列 `phase_json TEXT NOT NULL DEFAULT ''`（additive，schema_version 仍 1）：冻结 6 键 `prepare_ms/lock_wait_ms/tiers_ms/other_ms/sync(clean|incremental|full)/dirty(none|local|external|both)`，`other_ms=duration_ms−build_ms−prepare_ms−lock_wait_ms−tiers_ms`；`tiers_json` 单行 ≤8KB（超限从尾部裁 `matched_ids`）。
- 清洗与截止时间四列 `query_used_trim TEXT NOT NULL DEFAULT ''`、`query_used_len INTEGER NOT NULL DEFAULT 0`、`query_used_flags TEXT NOT NULL DEFAULT ''`、`deadline_hit INTEGER NOT NULL DEFAULT 0` 同属增量列（`schema_version` 仍为 1）；旧行读作 `''/0/''/0`（等价于 `query_trim`/`query_len`、未观察），旧 CLI 按列名读取不受新列影响。
- 索引构建耗时列 `build_ms REAL NOT NULL DEFAULT 0` 同属增量列（`schema_version` 仍为 1），旧行读作 `0`（未记录）。
- `obs_daily.long_query_low_cov` 是**遗留列**：rollup 仍写入，但口径已变成 v2.3 的 eligible（含多行、不含 cleaned/legacy），而 report 已不读取它（R3 走 raw 明细分桶 `_r3_split`，日汇总拿不到分母）；新脚本不要拿它计算 R3 率。
- 观测规则 v2.3 的两条已知边界（不算缺陷）：① `created_at` 解析不出来时按“老”处理（保守计入 R8 候选集）；② 30d 窗口中 raw 已过期的 rolled 天整体不进 R3（`obs_daily` 不含 `query_used_*` 列），由 `long_query_rolled_days_no_raw=N` 与 note 披露。
- 预热预算与超容量（batch4 契约 2，2026-12-27）：预算按 token 计价 `est_build_ms(tokens)=ceil(tokens/1000)×1.2`（`WARM_COST_MS_PER_1K_TOKENS`，标定值/机器相关/不承诺），`WARM_WAIT_MS=7000`、`ENTRY_BUDGET_MS=7000`、`ENTRY_GLOBAL_RESERVE_MS=400` 不变；容量判定在建索引前完成，`registry.stats()` 给出 `warm_tokens_global / warm_est_global_ms / warm_est_scopes_ms / warm_over_budget / warm_scope_order`（scope 按 `(est_scope_ms 升序, label)` 确定性排序）。容量内保证 `t_global ≤ budget`（`budget = min(warm_wait, entry_budget − reserve)`）；超容量（`warm_over_budget=1`，约 >4.4M tokens @6000ms 预算，2× 库当前在容量内）后台照常构建、首查按现有降级语义（`deadline_hit=1`、零证据、不造部分就绪证据）并自愈。**超容量首查的行为上界 = `budget + min(ENTRY_GLOBAL_RESERVE_MS, budget/2) + 20ms`**（= `_entry_bounds` 的 hard deadline `entry + reserve` + 20ms：`prepare` 可吃满 `budget−reserve`，reserve 留给降级路径不可抢占的一步 vendor 打分；实测 2× 库该步 ~460ms，所以不是 `budget+20`）。

### 7.1 Rust 打分内核（issue #3，batch7）

- **位置与制品**：crate 源码在 `native/ledger-core-rs/`（`src/kernel.rs` 纯内核 + `src/pyglue.rs` pyo3 绑定，`#[cfg(feature="python")]`；`cargo test --no-default-features` 不链 libpython 跑 Rust 单测）。`tools/build_rust.py` 用 maturin 构建单个 `abi3-py311` 制品写到 `vendor/ledger_core_rs/ledger_core_rs.abi3.pyd`（POSIX 为 `.so`），**制品入仓**（abi3 覆盖 CPython ≥3.11；Linux 需在发布机重建 `.so`），`native/**/target/` 与 wheel 不进 git；`plugin/install.py` 的 `vendor/**` 拷贝自动带走制品，运行期零网络、无 cargo 依赖。`NOTICE` 已列 crate 依赖许可。
- **分工**：分词留在 Python（bigram/jieba 分支、`query_fn`/`normalize` 未动）；Rust 吃持久化的索引 token 与归一化后的 query term，负责建索引 + 打分，并镜像 vendor 的 `add_document` / `set_document`（df 记账、posting 追加/替换、pair posting、`_df` 顺序在 df 归零后重插时移到末尾）。`normalize`（`stem_term`）在 Rust 里按同一组 ASCII 后缀规则复刻（Latin 折叠表只存在于 Python 分词侧，不复制）。
- **装配（`core/_backend.py`）**：进程内**一次**探测（`importlib` 按文件路径加载制品 + `abi_probe()` 标签 + 空语料 round-trip）。导入失败 → 全程 `fallback-import`；标签/绑定检查失败 → 全程 `fallback-abi`；不每调用重试。**探测失败的原因写进事件**：`Backend.impl_value()` 是唯一来源（探测失败 → `fallback-import`/`fallback-abi`；熔断或任何探测后 Rust 异常未恢复 → `fallback-error`；健康 → `rust`）。探测成功后**任何** Rust 异常（`build_kernel`、`from_snapshot`、`search`）都计入连续计数并置 error latch，Python 重算的结果本事件记 `fallback-error`；**一次成功的 Rust 打分**才清计数与 latch；连续 3 次 → 进程内熔断（reason `breaker`，之后每个事件 `fallback-error`，打一条 WARNING），需 `reset_backend()` 或重启才重新探测。`python` 只留给不经过内核的 plain Python 索引（测试自建 vendor BM25）。`token_blob` 校验 token 不含任何空白（`str.isspace`，含 `\n`/空格/tab/全角空格），命中 `raise ValueError` → 计为 build 失败（`fallback-error`）。
- **Rust 路径的索引对象**：内核可用时 `retrieval.build_index` 返回 `core.retrieval.RustIndex`（vendor BM25 表面：`search`/`_expand`/`_idf_of`/`len`/`add_document`/`set_document`/`normalize`/`query_fn` + 表钩子 `doc_ids/total_len/df_counter/doc_term_counts/doc_len`）。`_docs`/`_df`/`_lens`/`_order`/`_seqs`/`_postings`/`_pair_postings` 这类 Python 表**首次访问才从保留的 token 惰性物化并缓存**——全量建索引不再付 Python 侧 2s 的表构造成本。`core/index_registry.py` 的 `OverlayLayer.fresh/shadow` 与 `CombinedIndex` 改走表钩子（`CombinedIndex` 不再每 publish 复制 5000 行的 `_docs`）。
- **overlay 视图仍然走 Rust**：`_scored_view` 仍复制层索引并覆盖 `_n/_df/_avgdl/_seqs`，但会清掉 `_ledger_fuzzy` 与 `_rs_kernel` 并置 `_rs_view=True`，把层索引的 Python 表交给视图；`_backend` 首次用到视图时用 `Kernel.from_snapshot(...)` 以视图自己的统计（union `_df` 顺序、`_avgdl`、`seqs_ok = len(_seqs)==_n`）建一个不可变内核，并用 `(n, avgdl, len(_seqs), id(_df))` 签名做失效守卫（测试里改 `_seqs` 模拟 proximity 关闭时会重建快照，与 vendor 行为一致）。`CombinedIndex.search_traced` 聚合并行各部分的 `impl`。
- **`impl` 列（additive）**：`recall_event.impl TEXT NOT NULL DEFAULT ''`，值域 `''|python|rust|fallback-import|fallback-abi|fallback-error`（`core/obs/model.py::IMPLS`，`''`=旧行/短路事件）。四条同步路径同既有 additive 列惯例（DDL / `REQUIRED_COLUMNS` / `ADDITIVE_COLUMNS` / `ROW_COLUMNS` 末尾 + `to_row`/`row_to_event`）；`schema_version` 仍 1、`outcome` CHECK 与 `phase_json` 键集不动。值域由 `model.normalize_impl` 在**三个写入点**统一执行（`build_event`、`RecallEvent.to_row`、`ObsStore.insert_event`；`C3` 的 `normalize_tokenizer_branch` 同形）——手构越界值落库读回为 `''`，不加 DB CHECK。`SearchResult.impl` / `TieredResult.impl` 透传到 `build_event`（`build_event(..., impl="")` 可显式覆盖，短路分支恒 `''`）。多层聚合：全部一致取该值；混合时含 `fallback-error` 记 `fallback-error`，否则 `fallback-import`/`fallback-abi` → `python`（**`rust` 只代表每个被打分的层都走 Rust**，生产验收按 `impl='rust'` 切片）。`health` 输出 `impl` 分布（`rust/python/fallback-*/unset`，仅 raw 事件）与 `render_health` 的 `impl` 行。
- **语义冻结与两处有意差异**：(1) `_expand` 访问未知词的顺序统一为首次出现顺序（A2/A4）——vendor 迭代 `set(terms)` 随 `PYTHONHASHSEED` 变化，本身不可复现；每 query ≤1 个未知词时与 vendor 逐位一致，多未知词时每词选中的词相同、扩展集相同、id 顺序相同，分数和按 rtol ≤1e-12 容差（Python 快路径 `_LedgerBM25._expand` 与 Rust 两侧一致）。(2) vendor 的 `_expand` 全词表扫描改成**删除签名候选索引**（候选按 `_df` 插入顺序访问，仍是「df 最大者胜、同 df 取先者」；`abs(len)<=1` + `_within_one_edit` 同谓词），Python 与 Rust 各一份实现、同一算法。Rust 侧模糊词典按 `_df` 顺序物化，惰性构建（仅当 query 出现未知 ASCII ≥6 字母词）。`idf` 用 Rust `f64::ln`，本机与 Python `math.log` 逐位一致（已对 n=5005 全 df 校验）。**顺序口径（合同 A3）**：vendor 实测是 `q_pairs` → `q_distinct` → `_expand`（`tokenize.py:1082-1105`），扩展词**不进** pairs/distinct；Rust 与 Python 两侧都按此实现。
- **未改动的冻结点**：`vendor/brain4agent/*` 一字节未改；`retrieval.build_index` / `store.search` 签名不变；`_scored_view` 的统计覆盖规则不变（只是额外清缓存）；`phase_json` 六键 + 两 budget 键不变。
- **两入口（合同 A7 补遗）**：`retrieval.build_index` 接受 `(doc_id, tokens: str | Sequence[str])`。`str` 入口是持久化 `memories.tokens` 原串：Python 侧只 `encode`（不 join、不 split），`RustIndex` 的惰性 Python 表与 `_python_index` 回退按需 `str.split()`。内核切分统一按 **Python 空白**（`PyTokens`：`\t \n \v \f \r`、空格、`\x1c..\x1f` 与 Unicode 空白，即 `str.split()`），所以 list 入口 blob（`\n` 分隔、已校验无空白）与 str 入口切出同一 token 流。`token_blob` 对 list 入口先走快速校验（`bytes.translate` 只留 ASCII 空白 + `C2/E1/E2/E3` 引导字节，合法输入恰为 `len(tokens)-1` 个 `\n`），不满足再回退逐字符正则。pyo3 `Kernel(ids, blobs, config)` 借用 `PyBytes` 切片（不再复制 12MB）。`store` 调用点尚未接入原串（`state.tokens` 被多处当 list 消费）。
- **成本与门槛（bigram，隔离进程，A7-M 协议：1 warmup + 5 计时，list 入口判门）**：冻结语料（5000 行 / 1.90M tokens / 110k 词）rust 臂 `build_index` **中位 86.1 ms**（样本 85.06 / 83.96 / 100.79 / 86.88 / 86.10；warmup 81.7）——**达 <100ms 门**；str 入口 ~61 ms（INFO）。拆段：`token_blob` 35ms（join 21 / encode 8 / 快速校验 6）、Rust 内核 ≈41ms（分块并行 18、哈希分区词表合并 10+1、缓冲分配+散射+seq/pair remap 11、pair+ids 3）、pyo3+glue ≈5ms。并行构建结构：分块本地 interner（term 文本在 arena）、扁平 posting、全局 posting 精确容量并行分配+散射、**词表按 `hash & 63` 分 64 桶并行合并**（`order_key: u64 = (chunk << 40) | local_id` 保 `_df` 首现序，全局 term id 顺序不保证）、分块数 `min(threads, 8)`。2× 语料 164ms（INFO）；STRESS-INFO 165k 词 104ms；python 臂 ~1880ms。查询侧：120 terms 长 query 1.1ms、zh800 1.0ms、`mixed_typo` 2.4ms；`_expand` 1×/2× ≈0.001ms（底噪）。
- **测试**：`tests/test_b7_rust.py`（parity、视图/store 层 `impl`、add/set 同步、`_expand` 参照 veto 与多未知词首现序、fallback-import/abi、单错同请求回退、3 次熔断与成功清零、build 失败记 `fallback-error`、`token_blob` 空白拒绝、`normalize_impl` 写入边界、`SHA256SUMS` 与 `git check-ignore`、`impl` 列与 health 分布）；`tests/test_plugin_loader.py` 断言 staged 含 `vendor/ledger_core_rs/ledger_core_rs.abi3.pyd` 与 `SHA256SUMS`；Rust 单测 `native/ledger-core-rs/src/kernel.rs`（11 条，并行 vs 顺序按词文本比 posting + `df_items` 全等）。CI 金标准与 tie 边界断言由 @verifier 的 `test/b7-golden` 落地。

### 7.2 issue #1 收口（batch7：M1b 首查 + jieba 分支 + D 挂载）

- **B1 空 scope 即就绪**：快照成员为 0 的 requested scope 立即就绪（`_EMPTY_SCOPE_INDEX` sentinel，`len()==0`，不调 `build_index`，`searched=0` 且 `warm_ready=1/deadline_hit=0`，global 证据照常）。worker 在 global 发布后、非空 scope 构建前写就绪标记（`_build_scopes_from_snapshot` 两遍：先发布空 scope，再建非空）；`_index_for` 命中缓存即就绪。空→非空不永久判空（写入标脏后该 scope 重新构建、可召回；Rust/Python 两臂都测）。零行 `build_index` 的根源（`_build_scope_index`/global 用 `build_index([])` 做 seed + `add_document` 循环）已去掉：改为一次 `build_index(prepared)`。
- **B2 预算分层**：`SCOPE_WAIT_CAP_MS = 2500.0`（模块常数，非 env）；`scope_deadline = min(global_ready_at + SCOPE_WAIT_CAP_MS, prep_deadline)`（`global_ready_at` 取 `_prepare_wait` 首次观察到 global 就绪的时刻）；global 阶段仍吃满 `PREPARE_WAIT_CEIL_MS = 6600`；`HARD_CEIL_MS = ENTRY_BUDGET_MS + ENTRY_GLOBAL_RESERVE_MS = 7400`；不变量 `7400 + 20 < 7500 < 8000`；`DEFAULT_WARM_WAIT_MS=7000`/`ENTRY_BUDGET_MS=7000`/`ENTRY_GLOBAL_RESERVE_MS=400`/`_warm_budget_ms()=6600` 不变；`warm_ready`/`deadline_hit`/降级语义与 `phase_json` 键集不改；超 cap 走既有部分就绪 + `carry_over` 路径（实测：慢 global 300ms warm_wait/700 entry 在 `300+400+20ms` 内返回零证据降级；慢 scope（0.3s/5s）在 2500ms 处部分就绪降级）。
- **C1 分支选择单一来源**：`core/retrieval.py::parse_tokenizer_branch(raw) -> (branch, warning)`（纯函数，strip+lower；空/`bigram`→bigram；`jieba`→jieba；其它 → bigram + `invalid LEDGER_TOKENIZER_BRANCH '<raw>'; using bigram`）与 `resolve_tokenizer_branch(raw)`（jieba 但 `b4a_tok.load_jieba() is None` → bigram + `LEDGER_TOKENIZER_BRANCH=jieba requested but jieba is not importable; using bigram`）。`tokenizers()`/`tokenizer_branch()`/`store._branch`/provider `_load_search_config` 全走它们；**默认 bigram**，即便解释器装了 jieba 也不自动切；provider 把 warning 并入 `config_warning`（未设时仍 `None`）。`force_branch="jieba"` 无 jieba 仍按 vendor 行为静默降级到 bigram（测试须先断言 `tokenizer_available()`，不可用即 FAIL 不 skip）。
  - **C1.6 默认切 bigram 后改动的既有测试（断言保留、预期按新语义）**：`tests/test_warm_budget.py`（3 处 `est_build_ms` 预期改为后端感知 `est_build_ms(..., rust=LedgerStore._warm_cost_rust())`；over-budget 用例预算 1ms → 0.1ms 使 python(1.2)/rust(0.25) 两档都超容量）、`tests/test_b7_rust.py`（`ROW_COLUMNS[-1] == "impl"` → `tuple(ROW_COLUMNS[-2:]) == ("impl", "tokenizer_branch")`；新增 `SHA256SUMS` LF 断言）、`tests/test_entry_validation.py::test_tiered_scope_budget_exceeded_degrades_zero_traces`（B1 后空 scope 即就绪，改为先写入 `profile:dev2` 行再用未预热的非空 scope 触发超时）。依赖 jieba 的既有测试原本就显式 `force_branch="jieba"` 或设 env，零改动。
- **C2 可中止的分支切换任务**：`RetokenizeJob`（`state` running/done/cancelled/failed、`done_count`、`total`、`cancel()`、`wait(timeout)`）+ `LedgerStore.retokenize_branch(target)`/`retokenize_status()`；`RETOKENIZE_CHUNK = 200`（模块常数）。每块一个 `tx()` 同事务写 `tokens` + `token_branch`（不会出现半迁移行），块间 `_yield_gil()` 并检查 `cancel`；同 target 运行中重复调用返回同一 job；不同 target 先 `cancel` 旧 job；`total` = 启动时 `COUNT(token_branch IS NULL OR token_branch != target OR tokens 空)`；跳过已是目标分支的行（续做只重分词剩余行：`index_fn` 调用数 == remaining）；非法 target → `ValueError`；从未跑过时 `retokenize_status() is None`；结束后 `_store_dirty=True` + `write_gen += 1` + `_clear_scopes()`，下一次 prepare/search 按目标分支重建。provider `stats()["retokenize"]` 透出。
  - **分支切换入口委托**：`_prewarm_once`（fresh 快照）、`_full_rebuild`、`_full_state_from_db` 遇 `token_branch != store._branch` 的行**不再内联重分词**（原 28s 不可中止循环），这些行暂不入本轮索引并启动 `retokenize_branch(store._branch)`；`entry.cancel` 在 `_build_scopes_from_snapshot` 边界仍生效。`prepare(warm_wait_ms=200)` 对 99 行切换 DB 实测 200.3ms 返回（≤225），job 状态 running/done、`total=99`。实测耗时：300 行 bigram→jieba 一次切换 309–323ms；稳态（df 复用：新 jieba store 打开 jieba tokens）prepare 8–33ms、`index_fn` 调用 0；回滚 bigram 300 行 <1ms（单块短文，写入仅 300 行）。
- **C3 obs `tokenizer_branch`（additive）**：`recall_event.tokenizer_branch TEXT NOT NULL DEFAULT ''`，值域 `''|bigram|jieba`（`core/obs/model.py::TOKENIZER_BRANCHES`/`normalize_tokenizer_branch`，三写入点 `build_event`/`to_row`/`ObsStore.insert_event`）；非短路事件记 `store.branch`，模板短路事件记 `''`；越界落 `''`；`schema_version` 仍 1、`outcome` CHECK 不变、`phase_json` 不污染；`obs_daily` 不加列；`health()["tokenizer_branch"]` 分布 + `render_health` 一行 + `stats()["tokenizer_branch"]`。
- **C4 成本模型按后端分档**：`WARM_COST_MS_PER_1K_TOKENS = 1.2` 不动；新增 `WARM_COST_MS_PER_1K_TOKENS_RUST = 0.25`；`est_build_ms(tokens, *, rust=False)`；`_warm_cost_rust()` = `core._backend.backend().probe()`，`_warm_plan`/`_record_warm_stats` 据此计价并写 `stats()["warm_cost_backend"]`。现网只读副本（5002 行）容量表：bigram 1,942,103 tokens → python 2331.6ms / rust 485.8ms；jieba 5,640,810 tokens → python **6769.2ms > 6600 → `warm_over_budget=True`** + WARNING（提示修 Rust 制品或手动切 `LEDGER_TOKENIZER_BRANCH=bigram`，**不自动回滚**）/ rust 1410.2ms。README 双语写明告警处理。
- **C5 vendor jieba 0.42.1**：`vendor/jieba/`（由官方 sdist 0.42.1 拷贝）：`__init__.py`、`__main__.py`、`_compat.py`、`dict.txt`、`finalseg/*`；裁剪 `posseg/`、`analyse/`、`lac_small/`（与本机 site-packages 完整 0.42.1 实测 `jieba.cut` 与 `jieba.tokenize` 输出逐位一致；算法与 `dict.txt` 未动）。sdist 不含 LICENSE，上游 MIT 原文取自 jieba 仓库（`Copyright (c) 2013 Sun Junyi`）放 `vendor/jieba/LICENSE`；`NOTICE` 增 jieba 0.42.1 MIT 条目。**`dict.txt` sha256 = `7197c3211ddd98962b036cdf40324d1ea2bfaa12bd028e68faa70111a88e12a8`**（5,071,852 B，与上游一致；测试常量固定）。体积（干净树口径，git tracked 文件）：`vendor/jieba` **7.70 MB**、`vendor/` 合计 **8.31 MB**、staged 插件（`plugin/install.py` 到临时 home）总 ~9.1 MB（注：工作树若混入运行期 `__pycache__`，`du` 会把 `vendor/jieba` 读成 8.94 MB / `vendor/` 9.60 MB，那是含缓存的口径，不是入仓体积）。冷 import（fresh 解释器）：`import core.retrieval` 27.5ms（不含 jieba）；`load_jieba()` 12.7ms（模块 import，词典未加载）；首次 `lcut`（首次加载词典）293.4ms。`core/retrieval.load_jieba()` 经 `b4a_tok.load_jieba()`（`vendor/` 在 `sys.path[0]`）并校验 `jieba.__file__` 位于 `vendor/jieba/` 下，`sys.modules` 已有外部 jieba 时 `raise ImportError("foreign 'jieba' module ...")`（不静默用错包）；Hermes 网关 venv（本身无 jieba）离线 import vendored jieba 与 `force_branch="jieba"` 分词正常。`tests/test_plugin_loader.py` staged 断言增加 `vendor/jieba/{__init__.py,dict.txt,LICENSE,finalseg/__init__.py}`。
- **C6 coverage**：`DEFAULT_MIN_COVERAGE` 不动（0.0，`parse_min_coverage(None)` 仍 `(0.0, None)`）；`tests/test_b7_tokenizer_branch.py::test_c6_...` 用固定短句断言 jieba 分支的 `corpus_missing` 只含 jieba 词、不含跨词界 bigram 切片（语料 "部署日志检索" / query "部署日志检索管道参数" → `("管道", "参数")`，`索管`/`道参` 永不出现）。基线：fixture 语料（4 queries）bigram p50 0.270 / p10 0.097 / min 0.097 / `<0.15` 0.25，jieba p50 0.296 / p10 0.129 / min 0.129 / `<0.15` 0.25，`corpus_missing=[]`；现网只读副本 30 条真实 query（每条 10 条 evidence，共 300）：bigram p50 0.540 / p10 0.263 / min 0.174 / `<0.15` 0；jieba p50 0.595 / p10 0.362 / min 0.203 / `<0.15` 0。
- **D（A7-① / M1 / 发布门挂载）**：`_prewarm_once`（global）、`_full_rebuild`、`_full_state_from_db`、`_build_scope_index`、`_index_for`（按需 scope）对 `token_branch == store._branch` 的行把 DB `memories.tokens` 原串（`str`）直接交 `retrieval.build_index`，内存 list 只作回退（list/str 混入可用）；`state.tokens` 仍是 list（其它消费点不动）。600 行同进程对照：str 入口中位 13.2ms vs list 31.0ms。M1：`tools/build_rust.py` 写 `SHA256SUMS` 改 `write_bytes` + 断言无 CR；已提交的 `vendor/ledger_core_rs/SHA256SUMS` 以 LF 重提交（`.pyd` 未重编，sha 仍 `5f433ee5e6c4b7b1d5353d297e10f8a4721ee604d983719a6b4fecfe88ddc949`，541,696 B）；`tests/test_b7_rust.py` 加 LF 断言。发布门：`tools/release_gate.py` 末尾子进程执行 `tools/b7_golden_gate.py --skip-probes` 作为硬门（rc≠0 计 `hard_fail += golden_gate`；`b7_golden_gate.py` 不回调 `release_gate`，无递归）；发布前仍须跑完整 `python3 tools/b7_golden_gate.py`（含性能探针），README 双语已写。
- **O2 说明（分支切换未完成时的 `global_ready`）**：以 `LEDGER_TOKENIZER_BRANCH=jieba` 打开仍是 bigram 行的库时，`prepare(warm_wait_ms=200)` 可能很快返回 `global_ready=True`，此刻 RetokenizeJob 尚未把行迁到目标分支、本轮索引只含目标分支已有的行（`_tokens` 对尚未迁移的行是占位）。召回面以 `warm_ready`/`deadline_hit` 与部分就绪降级为准：切换未完成时 `tiered_search` 会给出 `warm_ready=False`（可在 `deadline_hit=True` 时拿到全局已有证据），job 完成后标脏重建即 `warm_ready=True`。`PrepareOutcome.global_ready` 只断言 global 索引对象已发布。
- **测试面**：新增 `tests/test_b7_m1b.py`（B1×4 两臂、B2×4）与 `tests/test_b7_tokenizer_branch.py`（C1/C2/C3/C5/C6 共 13 条）。

### 7.3 install 集合判定与部署清单（issue #7，batch8）

- **分界**：jieba 入仓（`vendor/jieba/`）与 `recall_event.tokenizer_branch` 已由 batch7/T7-ISSUE1 覆盖；本节只讲 `plugin/install.py` 的部署模型。
- **manifest**：`<hermes_home>/plugins/ledger/.tal-install-manifest.json`，内容 `{"version": 1, "files": [...]}`（`sort_keys`，UTF-8，尾换行）；`files = deploy_files()` —— 本次从仓库拷出的全部目标相对 posix 路径 = `plugin/ledger/**`（落在 target 根）+ `COPY_DIRS` 树 + 存在的 `COPY_FILES`，排除 `__pycache__` / `*.pyc` / `*.pyo` 与 manifest 自身。
- **判定（按集合，不硬编码路径）**：`known = 旧 manifest.files`（无旧 manifest 时 `= deploy_files()`）；`target_files = scan_target(target) - {manifest}`（跳过 `__pycache__` 目录、`*.pyc`/`*.pyo`，记录空目录为带尾 `/` 的条目）；`extras = sorted(target 中不在 known 里的条目)`。
- **旧版 ship、新版删的文件**：它在旧 manifest 里 → 不是 extras → 随重建删除（不会永久残留）。**首装无旧 manifest** 的回退：`known = deploy`，target 里不在当前部署集的文件保守保留一次并打印 `note: no previous install manifest; comparing against this repo deploy list`，写回 manifest 后不再误判；用户按打印清单人工清理。**坏 manifest**（解析失败/结构不符）不中止：打印 `note: install manifest unreadable; falling back to repo deploy list`，行为同回退。
- **保留流程**：`extras` 先 `copy2` 暂存到 target 兄弟目录 `.ledger-install-preserve-<pid>-<rand>` → `rmtree(target)` → 拷 repo（忽略 `__pycache__`/`*.pyc`/`*.pyo`）→ 把 extras 写回 target → 逐文件验存在且字节数一致（目录存在）→ 成功才删暂存目录；任一步失败 `raise RuntimeError("install failed to preserve local additions: ...")`，异常消息带暂存目录路径且不删暂存、不静默丢。
- **stdout**：每个 extra 一行 `preserve: <rel>`（排序，目录带尾 `/`）；非空时一行 `preserved N repo-external path(s) not shipped by this install`；无旧 manifest 且有 extras 时再加 `note:` 行；无 extras 不打印任何 preserve/汇总/note（普通输出干净）。`install()` 返回值仍 `Path`（target）；`main()` 仍打 `installed ledger provider -> <target>`；`--check` 不变。
- **守卫与边界**：`is_real_profile_home` 一字未改，未授权真实 home 在**读 target/写任何东西之前** `raise PermissionError`（target 不变）；`--allow-real` 与普通路径共用同一保留逻辑。`home` 不存在 → `NotADirectoryError`；`target` 存在但不是目录 → `NotADirectoryError`（新增明确化）；target 内出现符号链接或非普通文件 → `scan_target` 在任何改动前 `raise RuntimeError`（防 `rmtree` 跟链）。
- **测试**：`tests/test_install_preserve.py`（deploy 集、干净装、增补保留+打印+pycache 清理、旧 ship 文件删除、无 manifest 回退 note、坏 manifest 不中止、guard/target-is-file、未授权真实 home 不动 target + allow-real 保留）；探针 `tests/acceptance/b8_issues/p2_issue7.py` 14 项（13 PASS + 1 INFO symlink skip）。

### 7.4 prewarm 请求集与 LRU 淘汰收敛（issue #8，batch8）

- **根因**：`_publish_scope_state` 的 LRU 淘汰只删 `scopes`/`scope_order`，被淘汰 key 还留在 `entry.warm_scope_keys` → worker 的 `missing` 恒非空 → 在 `range(8)` 里反复重建刚淘汰的 scope（45 scope / cap 16 / 5000 行基准修前：45 次 prepare 合计 7381–7969 ms、最差 497–522 ms、`_build_scope_index` 1006–1041 次）；请求集无锁、worker 直接迭代裸 `set`，与 `update` 并发会 `RuntimeError: Set changed size during iteration` 被 worker 的 `except Exception: pass` 吞掉 → 预热静默中止。
- **不变量**：I1 稳态 `warm_scope_keys ⊆ scope_cache` 且 `len <= MAX_SCOPE_CACHE(16)`；I2 LRU 淘汰（cap）同刻从请求集移出（在 `entry.current = IndexState(...)` **发布之后**，同一 `build_lock` 临界区内），失效/全量重建（`_drop_scope`/`_clear_scopes`/`_publish_locked` 清 scopes）**不**移出请求集（预热需要重建）；I3 请求集稳定且 ≤cap 时 worker `missing == []` 可达并退出；I4 任何线程不在无保护下迭代/修改请求集。
- **Entry（`core/index_registry.py`）**：`warm_keys_lock = threading.Lock()` 是 **leaf lock**（只包住 set 的拷贝/合并/discard，不跨 I/O、不调 `_plan_warm`、不嵌套 `build_lock`/`conn_lock`；锁序只允许 `build_lock → warm_keys_lock`）。helper：`add_warm_scope_keys(keys)`、`discard_warm_scope_keys(keys)`、`warm_scope_keys_snapshot() -> frozenset`。`LedgerStore._warm_scope_keys` 属性改返回快照 `frozenset`（只读视图）。store 内所有读写点（`prepare` 入口、`start_prewarm`、`_prewarm_worker`、`_prewarm_once`、`_plan_warm` 传参、`_prewarm_once` 末尾 scope 列表）全部走 helper / 快照，无裸 set 迭代残留。
- **B1 联动**：空 scope 的「应立即就绪」记在 `entry.empty_scope_ready`（同锁）：`_publish_scope_state` 发布 `_EMPTY_SCOPE_INDEX` 时记入、发布真实索引/失效时移出（`_drop_scope`/`_clear_scopes`/`_publish_locked` 丢弃的 key）。这样 cap < 请求空 scope 数时，被 LRU 淘汰的空 scope 仍算 ready（`ready_scopes` 含请求键、不建 0 行 index），且请求集按淘汰规则 ≤ cap。`_index_for` 对零成员 scope 直接发布 marker（不再走 0 行 `build_index`）。
- **请求多于 cap 不风暴**：`_prepare_wait` 增加收敛出口——global 就绪、worker 空闲且 `warm_scope_keys ⊆ scope_cache` 时立即以部分就绪返回（否则「请求的 scope 永远多于可缓存数」会让 `start_prewarm` 反复重拉 worker 形成淘汰风暴）。请求 4 scope / cap 2 实测 `_build_scope_index` 恰 4 次、返回值 `global_ready=True`、`len(_warm_scope_keys)==2`。
- **不改**：`MAX_SCOPE_CACHE=16` 与 LRU 语义、B2 常数（`SCOPE_WAIT_CAP_MS=2500` 等）、`warm_ready`/`deadline_hit` 定义、B1 空 scope 语义、C2 retokenize 语义。
- **基准（冻结协议：5000 行 / 45 `session:s00..s44` / cap 16 / 仅 prepare 45 次 / rust 臂）**：修前（验收方基线）合计 7381–7969 ms、最差 497–522 ms、构建 1006–1041 次；**修后** 3 次重复合计 **417.8 / 423.7 / 446.3 ms**（中位 423.7 < 1000）、最差 **14.3 / 16.5 / 15.8 ms**（中位 15.8 < 100）、构建 **45 次**（≤46）、每次后 `len(_warm_scope_keys) <= 16`、末次 `wait_warm` 真且 `warming=False`。
- **测试**：`tests/test_b8_prewarm_scopes.py`（cap=2 顺序 3 scope 与请求集同步、重请求已淘汰 scope +1 次、一次请求 4 scope 无风暴、失效保留请求集并重建、并发 1s 无异常且收敛、B1 空 scope 超 cap ready 不构建、Entry helper/锁契约）+ `tests/test_entry_validation.py::test_scope_cache_lru_evicts_oldest` 扩一条淘汰后 `warm_scope_keys ⊆ scope_cache` 且 `len<=2` 断言；探针 `tests/acceptance/b8_issues/p3_issue8.py` 7/7 PASS。

### 7.5 多 profile 同进程加载隔离与服务客户端超时同步（OPS-FIX，2027-01-01）

- **问题**：(a) multiplexed gateway 在同一进程按各 profile home 加载 `plugins/ledger` 副本；原 `plugin/ledger/__init__.py` 在 **import 期**就无条件 `sys.path.insert(_ROOT)` 并 `from adapter.provider import LedgerProvider`（连带顶层 `core`），于是先加载的 home 占用顶层名、后加载的 home 被 namespace guard 拒载（`top-level module 'core' is already loaded from …/profiles/<x>/plugins/ledger/core/__init__.py`），即使 `LEDGER_TRANSPORT=service` 也一样。(b) `adapter/service_client.py::_request` 只在 `HTTPConnection` 建连时应用 `conn.timeout`：复用 keep-alive 连接的 socket 超时停留在**首请求**（`provider.initialize` 的 3.0s），后续 `prefetch`(契约 7.6s)/`tool.call`(24/30s) 在 ~3s 被客户端 fail-open 截断。
- **修复**：
  - `plugin/ledger/__init__.py` 按 `LEDGER_TRANSPORT` 分流：`service` 模式只在本插件包命名空间内加载薄客户端（`__package__` 相对导入；无 package 上下文的 bare load 用按插件目录 hash 的私有合成包名）——**零插件根 `sys.path` 注入、零顶层 `core`/`adapter`/`service`/`brain4agent`/`vendor` 占用、不 import `core`/`vendor`/jieba**；`inproc` 模式保留原 `_find_root` + namespace guard（ruling 10）+ `sys.path` 注入 + `LedgerProvider` 导入，行为不变。`register(ctx)` 按调用时的 env 选 provider（service 模式导入后若改回 inproc，懒加载 inproc 类，guard 仍生效）。
  - `adapter/service_provider.py` 改包内相对导入（`.service_client` / `.tool_schemas`），可在任意合成包命名空间下加载；`service_client.py`/`tool_schemas.py` 仍只依赖 stdlib（service_provider 额外依赖 Hermes `agent.memory_provider`），维持 `core`/`vendor` 零 import 红线（`tests/test_architecture.py`）。
  - `adapter/service_client.py::_request`：每次请求取 `timeout_s = timeout if timeout is not None else default_timeout`，写 `conn.timeout` 并对**已连接** socket 调用 `conn.sock.settimeout(timeout_s)`（未连接时 connect 沿用 `conn.timeout`）→ 每个请求按各自 timeout 生效（升、降均可）；服务端不回包时仍在该 timeout 抛 `ServiceError`（provider fail-open 返回 `""` / `{"error": …}`，不卡宿主线程）。
- **测试**：`tests/test_service_keepalive_timeout.py`（真实 loopback：首请求短超时成功后第二慢请求在较长 timeout 内成功；超时可再降回；服务端不回包时按 deadline fail-open 不卡线程）；`tests/test_ops_svc_multiplex.py`（两份插件副本在不同合成包名下同进程同时 import + `register(ctx)`，先 A 后 B / 先 B 后 A 两序，连同一真实 service 完成 initialize/prefetch/memory_add/memory_search/memory_stats；断言无 guard、`sys.path` 不变、`sys.modules` 无顶层 `core`/`adapter`/`service`/`brain4agent`/`vendor`/`jieba`、两 provider 各得独立 instance；inproc 第二副本仍被 guard 拒绝；薄客户端模块 AST 无绝对 `core`/`adapter`/`service`/`vendor` import）。
- **注意**：service 模式不再占用顶层命名空间，但插件目录仍须完整（`core/`/`adapter/`/`vendor/` 留在原地，供 inproc 回退与 `install.py` 清单校验）；`plugin/ledger/__init__.py` 源码仍含 `register_memory_provider(...)` 调用（loader AST/文本识别不变）。

### 7.6 jieba 查询侧噪声过滤 C-QN（T-CQN / #裁决-13，2027-01-01）

- **问题（RED-2）**：jieba 支路把纯标点（`，` df 30%、`？` 2.8%）与单字闭类虚词（`是` 22%、`把` 19.7%、`你` 14.5%、`它` 12.5%）当查询词，候选槽被高 df 噪声挤满 → 会话内注入去重后 10/200 事件为空注入、r0 新鲜注入 228(bigram)→189(jieba)。不是切词错误，也不是无匹配。
- **规则（只动查询侧 jieba 支路，`core/retrieval.py`）**：`_jieba_query_zh` 改为显式组合函数：`raw = list(b4a_tok.query_tokens(text))` → `filter_jieba_query_noise(raw)`（R1 丢 `re.match(r"^[\W_]+$", tok)` 纯符号 token；R2 丢 `len(tok)==1 and tok in JIEBA_SINGLE_NOISE`，集合逐字 19 个单字符 `为 从 他 以 们 你 其 她 它 对 我 把 是 给 被 让 跟 这 那`，禁入否定/连词/内容量词如 `不 没 无 别 未 和 及 或 会 用 问 先 做 有 上 下 内 外 多 少 高 低 各 本 该 每 等 一 个`）→ `filter_zh_stopwords(kept)`（保留 `LEDGER_ZH_STOPWORDS` 开关与既有 fallback）→ **R3**：仅当 `raw` 非空而结果为空时，取 `raw` 中最长非符号 token（并列取首），若 `raw` 全为纯符号则取 `max(raw, key=len)`；空输入仍为空。`b4a_tok.query_tokens` 本体、索引侧 `both_tokens`、`_bigram_query_zh`、BM25 参数（k1/b/phrase/proximity/fuzzy）、`vendor`/`adapter`/`service`/`tools` 均未动，不新增 env、不做 df/N 阈值、不搬 evo 的 484 词表 / `len<2` 全删 / `META_WORDS`。
- **实测**（G2 zh bench `bench/zh/zh_eval.json` 40 answerable / 127 轮，index=`both_tokens`，k1=1.5 b=0.75）：ledger 现状基线 `_zh_wrap(b4a_tok.query_tokens)` **hit@1 38/40、hit@5 40/40、MRR 0.9633**；交付 `_jieba_query_zh` **hit@1 37/40、hit@5 40/40、MRR 0.9479**（逐题 diff：`zh001` 5→4、`zh037` 1→3，−1 题由去标点后 phrase pair 变化引起；1 题=0.025，bench 仅作回归门，不作 RED-2 判据）。门线 hit@1 ≥37/40、MRR ≥0.9433、hit@5 ≥40/40 达标（贴线过）。注释：`query_tokens`/jieba 把拉丁词折成小写（`HTTP/1.1` → `http`、`/`、`1.1`；`Content-Type` → `content`、`-`、`type`），R1 只滤 `/`、`-` 这类纯符号 token，有效片段保留。
- **G3 真跑**（新 `run-<ts>`，快照 `snapshot-20270101T085344Z` pre-run sha `b6e1a15d…`，`queries.json` sha `33728325…`，A=`inproc+bigram`（main@2f7b2bf 部署树），B=`service+jieba`（分支树，私有临时 service ephem port+私有副本，不碰 live DB/正式 service），B-ship=未过滤 `service+jieba`（main@2f7b2bf 树）仅作延迟守卫）：结果见 `D:\hermes-workspace\tal-rollout\run-cqn-*` 与交付报告；正式口径只呈现 A vs B 一组对比，B-ship 单列守卫。
- **测试**：`tests/test_jieba_query_noise.py`（G1 ①–⑦ + `filter_jieba_query_noise` 直接用例 + `LEDGER_ZH_STOPWORDS=0` 下 R1/R2 仍生效且 R3 不返回空 + 空输入为空 + bigram/both_tokens golden 哨兵）。

### 7.7 公开可复用的服务开机自启与进程守护（`tools/service_task.py`，T-AUTOSTART / #裁决-19，2027-01-01）

- **定位**：面向外部用户的 Windows 参考实现（仅标准库、无本机路径、无 token 输出）；不照搬本机上的 `.cmd` 启动器（那套写死本机路径、S4U 需要提权、且不能区分「故意停」与「被误杀」）。复用仓库原生入口 `python -m service run|stop|restart|status`，不新增协议/鉴权行为。
- **子命令**：`install`（`--mode logon|boot`、`--task-name`、`--state-dir`、`--port`、`--python`、`--plugin-root`、`--tokenizer-branch bigram|jieba`、`--hermes-agent-root`、`--user`、`--restart-count`、`--restart-interval`、`--backup-dir`、`--dry-run`）、`uninstall`、`status`（`--json`；读 `service.json` 只取 `pid/port/started_at/server_version/protocol`，**永不打印 token**；`/v1/health` 仅取 `ok/pid/tokenizer_branch/started_at`；附 `service-supervisor.log` 尾部 5 行）、`supervise`（兼容旧写法 `--supervise`；`--restart-delay` 默认 3.0、`--max-restarts` 默认 0=无限）。
- **任务 XML（UTF-16 带 BOM，`ElementTree.fromstring` 校验后再交给 `schtasks /Create /TN … /XML <tmp> /F`）**：`Task version="1.3"`、`Task Scheduler` 命名空间；固定设置 `ExecutionTimeLimit=PT0S`、`MultipleInstancesPolicy=IgnoreNew`、`RestartOnFailure(Count=999, Interval=PT1M)`（可调）、`StartWhenAvailable=true`、`DisallowStartIfOnBatteries=false`、`StopIfGoingOnBatteries=false`、`UseUnifiedSchedulingEngine=true`；动作 `Exec` 直接跑 `python.exe service_task.py supervise …`，`WorkingDirectory=<plugin-root>`，参数逐个按需加双引号并做 XML 转义（`& < >`；拒绝含引号/控制字符的参数）。
  - `logon`（默认）：`LogonTrigger(Delay=PT15S, UserId=<current user>)` + `Principal/LogonType=InteractiveToken` + `RunLevel=LeastPrivilege` → 普通用户可注册，需登录桌面会话才运行。
  - `boot`：`BootTrigger(Delay=PT10S)` + `LogonTrigger(Delay=PT15S)` + `LogonType=S4U` + `RunLevel=LeastPrivilege`（与 logon 一致，显式写出）→ 免交互登录启动，注册需要管理员；`schtasks` 返回拒绝访问（`Access is denied`/`拒绝访问`/`0x80070005`/elevation）时映射为退出码 5 并提示用管理员终端重跑或改用 `--mode logon`，不留下坏任务。
  - **备份保护与 dry-run 顺序**：`install` 先做只读 `schtasks /Query /TN <name> /XML`；`--dry-run` 在任何写盘之前直接打印 XML 并返回 0（既有同名任务只在 stderr 提示「真实安装会需要 `--backup-dir`」或「会先备份到…」，**不写备份、不建目录、不调 `/Create`**）；真实安装时同名任务已存在而没给 `--backup-dir` → 退出码 2、不做任何改动；给了则写 `<backup-dir>/<task>-<UTC 时间戳>.xml`，重名自动追加 `-1`/`-2` 永不覆盖已有备份。`uninstall` 删不存在任务视为成功（提示 not installed）；`Access is denied` → 5，其余失败 → 1。
  - 非 Windows（`os.name != "nt"`）`install/uninstall/status` 退出码 2 并提示改用 systemd / launchd 片段（README 已给）。
- **supervisor 语义**：`cwd=<plugin-root>`；子进程环境 `PYTHONPATH=<plugin-root>/vendor;<plugin-root>[;<hermes-agent-root>][;<原 PYTHONPATH>]`（**vendor 最前**，vendored jieba 优先于 site-packages；`--hermes-agent-root` 仅在需要 import `agent.*` 时附加）；给了 `--tokenizer-branch` 就写 `LEDGER_TOKENIZER_BRANCH`。循环 `python -m service run --port <port> --state-dir <dir>`：**`rc==0`（`python -m service stop` 的优雅停止）→ 记录后退出 0，不再重拉**；**非零 rc（被强杀/崩溃）→ 记日志、等 `--restart-delay` 后重拉**（`RestartOnFailure` 由计划任务兜住 supervisor 本身被杀/重启）。启动前若分支为 `jieba`，先用子解释器 `import jieba` 解析 `__file__` 并要求落在 `<plugin-root>/vendor/jieba` 下，否则记 `jieba self-check FAILED` 并以退出码 4 退出、不启动服务。日志一律写 `<state-dir>/service-supervisor.log`（带 UTC 时间戳；子进程 stdout/stderr 也追加到该文件）；全程不读不写不打印 `service.json` 里的 token。`KeyboardInterrupt` 记日志后退出 130。
- **边界**：跨平台守护不自造 daemon——Linux 用 `systemd` 单元（`Restart=on-failure`、`RestartSec=3`、`WantedBy=multi-user.target`），macOS 用 `launchd` plist（`RunAtLoad` + `KeepAlive/SuccessfulExit=false`，只在异常退出时重拉）；两段原生片段都写在两份 README 的「服务模式」小节。升级重装前须先优雅停服务（运行中的服务/gateway 会映射 `vendor/ledger_core_rs/*.pyd`，Windows 下不可删）。
- **测试**（`tests/test_service_task.py`，34 用例）：纯单测覆盖 XML 两模式/字段（含 boot 的 `RunLevel=LeastPrivilege`）/转义/参数引号/非法输入（端口、间隔、模式）、`parse_task_mode`、`install` 既有任务无 `--backup-dir` 拒绝（不写任何文件）、备份不覆盖、首装免备份、`--dry-run` 三情形（首装 / 既有任务无 `--backup-dir` → rc 0 + 提示 / 既有任务带 `--backup-dir` → rc 0 + 提示 + 备份目录零新文件）均零落盘零 `/Create`、权限失败三种文案（英文/中文/HRESULT）→ 退出码 5 与指引、参数/plugin-root 校验先于任何 `schtasks` 调用、非 Windows 指引、`uninstall` 三路径、`status --json` 与文本模式不泄露 token（假 `service.json` 带哨兵 token，断言 stdout 不含）、supervisor 注入 runner 的 `rc=1→0` 重拉/`rc=0` 不重拉/`--max-restarts`/jieba 自检成功·落在 vendor 外·import 失败/`--supervise` 别名/日志不含 token。**真实子进程集成用例**（`test_supervise_real_subprocess_respawn_and_clean_stop`）用临时 `--state-dir` + 临时 `HERMES_MEMORY_DB` + 空闲私有端口真跑 supervisor→service：`/v1/health` 通 → 只强杀 service 子进程（保留 supervisor）→ 断言自动拉起的 `service.json` 新 pid 且 health 恢复（pid 已变）→ `python -m service stop` 优雅停止 → supervisor 以 0 退出且不再重启、`service.json` 消失、health 不可达；测试不注册任何真实计划任务（`schtasks` 边界由注入的假 runner 承担），也不触碰生产 service/任务/端口。另在开发机做过一次真实 `schtasks` 冒烟（独立临时任务名 `TAL_ServiceTask_Smoke`，`logon` 模式 `install → status --json → uninstall`，确认生成 XML 被 Task Scheduler 真实接受、`status` 解析真实 `/Query /XML` 为 `mode=logon`、卸载后任务消失、生产任务未动）。

---

## 8. 归属

见 [`NOTICE`](NOTICE)：`vendor/brain4agent/` 为 Apache-2.0 的逐字节第三方副本；其余代码为本项目原创。
