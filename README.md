# TaggedAgentLedger

**给 AI agent 用的本地长期记忆账本 —— 标签门控、四级检索、每次召回都看得见。**

![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003b57)
![Hermes Agent](https://img.shields.io/badge/Hermes%20Agent-memory%20provider-6b4fbb)

## 为什么需要 TaggedAgentLedger

Agent 跨会话要记事：用户偏好、项目背景、做过的决定。全部塞进上下文不行——太长、会丢；
上一套向量库又太重——要模型、要外部服务，而且“这次为什么没把那条记忆找回来”没人答得上来。

TaggedAgentLedger 是 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 的一个
memory provider 插件。每条记忆是一行带**种类（kind）+ 标签（tags）**的文本，存在本地 SQLite；
召回按**会话 → 项目 → 画像 → 全局**四层做 BM25 检索，每次最多注入 10 条。前三层按
会话 / 项目 / 画像严格门控，第四层 `global` 是不分作用域的全库兜底（默认最多占 3 条）——
跨项目、跨会话的记忆只从 global 层来。每次召回还会在旁边的 `ledger_obs.db` 里留一条结构化事件：命中了哪几层、
丢了多少候选、耗时多少——出了问题能直接回答“为什么这条没召回”“哪类查询总落空”“该拧哪个旋钮”。

整套东西纯本地运行：无网络、无 embedding、无 LLM 调用；打开或关闭观测，召回结果逐位一致（有测试守着）。

## 特性

- **四级分层召回**：`session → project → profile → global` 各建独立 BM25 索引，每层有预算
  （默认 `(2, 3, 2, 3)`），没用完的顺延给下一层；`jieba` 可用时中文走词级分词，否则 bigram 兜底。
- **标签门控是强制的**：没有标签写不进去；前三层（会话 / 项目 / 画像）只在各自作用域里找，
  第四层 `global` 是全库兜底（默认最多 3 条），跨项目记忆只从这里来。
- **生命周期完整**：`supersede`（版本递增、旧 id 重定向）/ `delete`（进墓地）/ `restore` /
  `decay` / `prune` / `duplicates`（simhash + 内容哈希的重复候选）。
- **注入账本**：记住某个会话已经注入过哪条记忆的哪个版本，同一个会话不会反复收到同一条；
  压缩折叠后会按载体行（carrier line）重新对账。
- **归档器**：把 Hermes `state.db` 里的历史会话消息确定性归档成记忆。滚动窗口（默认 72 小时）
  或固定某一天，幂等水位线，逐会话对账等式；由零模型 cron 注册（本机每 3 小时一次）。
- **可观测 sidecar + 热分析 CLI**：`recall_event` 事件保留 14 天，日汇总保留 180 天，
  文件硬上限 20MB；`health / advice / bad-queries / why-memory / why-query / trace` 直接出结论。
- **冷启动有预算**：首次查询最多等后台预热 7 秒（两段式：全局索引先就绪），等不到就降级返回，
  不拖垮宿主事件循环；单次召回还有 7 秒入口墙钟兜底。
- **`raw_turn` 自动保留**：单条写入截断到 8000 字；按 7 天 / 每会话 200 条 / 2MB / 全局 5000 条
  先归档再裁剪，墓碑表保证次日归档不重插。
- **服务化可选**：`LEDGER_TRANSPORT=service` 时插件经由本机 loopback HTTP 服务访问同一个账本
  （默认仍是 `inproc`，进程内直接调用）。

## 架构

```mermaid
flowchart LR
  subgraph host["Hermes Agent 宿主进程"]
    T["对话轮次"] --> P["LedgerProvider<br/>prefetch · sync_turn · 8 个记忆工具"]
  end

  subgraph plugin["plugins/ledger"]
    P --> S["LedgerStore<br/>四级 BM25 检索 · 注入账本 · 生命周期"]
    P --> O["ObsStore<br/>召回事件 · 日汇总"]
  end

  S --> DB[("ledger.db<br/>memories · graveyard · tombstone<br/>injection_ledger · archive_watermark")]
  O --> OBS[("ledger_obs.db<br/>recall_event · obs_daily")]

  SRC[("Hermes state.db")] -->|每 3 小时 cron| AR["Archiver<br/>窗口归档 · 幂等 · 对账"] --> S
  OBS --> CLI["python -m core.obs.cli<br/>health · advice · why-memory"]
  P -.->|LEDGER_TRANSPORT=service| SVC["service · 本机 loopback HTTP"]
```

- `core/` 是纯库：不导入 Hermes、不联网、不调模型，可单独测试和复用。
- `adapter/` 是宿主胶水：`provider.py` 实现 Hermes 的 `MemoryProvider`，`archiver.py` 负责归档。
- `plugin/` 是安装入口与 cron 任务体；`vendor/brain4agent/` 是逐字节保留的第三方分词/相似度实现。

## 快速开始

**前置条件**

- Python **3.11+**（用到 `datetime.UTC` 与 `dataclass(slots=True)`）
- 可选 `jieba`：装了就走词级中文分词，没装走 bigram 兜底，两条分支都有测试

**1. 安装为 Hermes Agent 插件**

```bash
python plugin/install.py <HERMES_HOME> --allow-real
# 把插件入口、core/、adapter/、vendor/、service/ 拷到 <HERMES_HOME>/plugins/ledger/
```

**2. 启用并重启 Hermes**

在 `<HERMES_HOME>/config.yaml` 里：

```yaml
memory:
  provider: ledger
  memory_enabled: true
```

> `install.py` 只负责拷文件，不改配置；装完需要重启宿主进程，运行中的进程不会热加载插件。

**3. 确认可用**

重启后直接对 agent 说一句“记一下：我在用 WSL 跑训练”，再问它“我平时怎么跑训练的”，
或者让它调用 `memory_stats` 看记忆库与观测摘要。

**数据在哪**：默认 `%LOCALAPPDATA%\hermes-memory\ledger.db`（POSIX：`~/.local/share/hermes-memory/`）。
优先级：显式参数 > `HERMES_MEMORY_DB`（文件全路径）> `HERMES_MEMORY_HOME`（目录）> 默认。

## Agent 工具（8 个）

| 工具 | 作用 |
|---|---|
| `memory_search` | 主动检索：`query`（超 2000 字按头尾截断）、可选 `tags` / `kind` / `tiers=true`（四层）；默认 2s 宽松截止，超时返回已得部分 |
| `memory_add` | 写入一条记忆：`kind` + 至少一个 `tag` + `text`（≤100k 字，超限报错） |
| `memory_supersede` | 用新版本替换旧记忆，旧 id 重定向到新 id |
| `memory_delete` | 移入墓地（记墓碑，次日归档不会把它插回来） |
| `memory_restore` | 从墓地按 id 原样恢复 |
| `memory_duplicates` | 重复候选分组报告（最多 200 组，带 `count/returned/truncated`） |
| `memory_decay` | 可选的权重衰减与清理（有保护阈值） |
| `memory_stats` | 记忆库概览、`last_recall`、观测 24h 摘要、载体对账计数 |

## 观测与调优

每次 `prefetch` 往 `ledger_obs.db` 写一行 `recall_event`：清洗后实际送检的 query、
四层漏斗（预算/已评分候选/保留/重复丢弃/覆盖不达标/超时截断/耗时）、注入条目、
缺词与全库缺词、`deadline_hit` / `warm_ready` / `build_ms` / `phase_json` 等。
原始事件保留 **14 天**，日汇总保留 **180 天**，sidecar 硬上限 **20MB**（从最旧的一天整日删，
今天永不删）；观测路径全部 fail-open，出错只记 `suppressed_writes`，绝不影响召回。

```bash
# 在 <HERMES_HOME>/plugins/ledger 或源码仓库根目录下执行
python -m core.obs.cli health             # 最近 24 小时整体健康度（--window 7d|30d）
python -m core.obs.cli advice             # 下一步该调哪里（带实测值、旋钮、证据、复核命令）
python -m core.obs.cli bad-queries        # 哪类查询效果差（长度 / 多行 / 重复 / 层级）
python -m core.obs.cli why-memory <id>    # 某条记忆为什么没被召回 / 被召回（8 步漏斗）
python -m core.obs.cli why-query --query "..."   # 某类查询为什么落空
python -m core.obs.cli trace --memory-id <id>    # 单条记忆的完整轨迹
python -m core.obs.cli maintenance        # 手动跑一次 rollup + 保留/容量清理
```

通用开关：`--json`（与文本同构）、`--include-origin replay,fixture`（默认只看 live）、
`--obs-db`、`--main-db`、`--now <ISO>`（冻结时钟做回放）、`--session <sid>`。
退出码：0 正常、1 错误/旧 schema、2 无观测数据。真实事件满 30 条后判断类规则才会触发。

`health` 输出示例（节选）：

```text
== Q1 HEALTH window=24h ==
events          : 42  (ok=30 empty=10 error=2)
hit_rate        : 0.71   zero_hit=0.24   error_rate=0.05
latency_ms      : p50_est=11.2  p95_est=48.0  max=233.4
drop_reason     : already_injected=210  budget=37  low_coverage=19  duplicate=8
top_missing     : ...
verdict         : 2 items flagged -> see Q4
```

`advice` 的 9 条规则（R1–R9）把现象映射到旋钮：预算截断、覆盖度/停用词、长 query 清洗、
重复查询、跨层去重、注入位置与文案长度、时延回退、死记忆候选、低引用记忆候选；
阈值集中在 `core/obs/model.py`，detail 表和字段口径见 [NOTES.md](NOTES.md)。

## 配置（常用环境变量）

四个时间预算各管一段、实际生效取当时最紧的那个：**工具层 2s 宽松截止**（`memory_search`）/
**入口 7s 整通墙钟**（含预热等待，超时降级）/ **单次 `tiered_search` 内部 4s 截止** /
**预热等待 ≤7s 且被入口剩余时间封顶**。

| 变量 | 默认 | 作用 |
|---|---|---|
| `LEDGER_TIER_BUDGETS` | `2,3,2,3` | 四层预算（session,project,profile,global） |
| `LEDGER_FINAL_LIMIT` | `10` | 单次召回最多注入条数 |
| `LEDGER_PER_TIER_LIMIT` | `8` | 每层候选上限 |
| `LEDGER_MIN_COVERAGE` | `0`（关） | 每层覆盖度准入门槛（0~1） |
| `LEDGER_SEARCH_DEADLINE_MS` | `4000` | 单次 `tiered_search` 内部截止（ms，`0` 关闭） |
| `LEDGER_WARM_WAIT_MS` | `7000` | 首查等待后台预热的独立预算（ms） |
| `LEDGER_ENTRY_BUDGET_MS` | `7000` | 召回入口墙钟兜底（ms，钳制在 500–30000） |
| `LEDGER_MEMORY_SEARCH_DEADLINE_MS` | `2000` | `memory_search` 工具的宽松截止（ms） |
| `LEDGER_EN_STOPWORDS` | `1` | 英文 query 虚词过滤开关 |
| `HERMES_MEMORY_OBS` | `1` | 观测总开关（`0` = 不建库、不读配置外文件） |
| `HERMES_MEMORY_OBS_DB` | 主库旁 `ledger_obs.db` | 观测 sidecar 路径 |
| `HERMES_MEMORY_OBS_CAP_BYTES` | 20MB | sidecar 容量硬上限 |
| `LEDGER_TRANSPORT` | `inproc` | `service` 时走本机 loopback HTTP 服务 |
| `LEDGER_ARCHIVE_*` | — | cron 归档参数（`ROOT`/`LOOKBACK_HOURS`/`DATE`/`REPORT_DIR`/`DRY_RUN`/`PROFILES`） |

非法值一律回退默认值，并把原因记进 `memory_stats.config_warning`，不会静默生效。

## 归档

```bash
# 先大窗口回填一次（水位线只前进，重复跑安全）
python -m adapter.archiver --hermes-root <HERMES_ROOT> --lookback-hours 168 --report report.md

# 日常：滚动窗口（默认 72h，覆盖机器关了一晚的补跑）
python -m adapter.archiver --hermes-root <HERMES_ROOT>
```

cron 任务体是 `plugin/ledger/cron/ledger_archive.py`，由 Hermes 的零模型 cron 注册（本机每 3 小时一次）：
先归档，再顺手做 obs 的 rollup 与保留/容量清理（obs 失败不影响归档结果）。
窗口模式是 `[now-Nh, now)`；也可以 `--date YYYY-MM-DD` 补固定某天。

## 设计原则

- **fail-open**：观测全部 try/except，失败只累加 `suppressed_writes`，召回永远不受影响。
- **有界**：事件字段限长、sidecar 20MB 硬上限、观测原始事件 14 天 / 日汇总 180 天、单次召回 7s 墙钟。
- **只诊断不行动**：报告只给“实测值 + 旋钮 + 证据 + 复核命令”，不自动改记忆、不改配置。
- **口径可复算**：分位由固定桶直方图落库后插值（带 `_est`），观测原始事件与日汇总不双计。
- **旧库显式失败**：schema 漂移会明确报 `stale obs schema: missing …`，不静默丢事件。

## 测试

```bash
python3 -m pytest tests -q      # 435 passed（装了 jieba 的机器；干净 clone 下 433 passed + 2 skipped）
python tests/venv_smoke.py      # 仅标准库环境（bigram 分支）冒烟
```

`pytest` 与 `jieba` 都是可选的：没有 jieba 就用 bigram 分支跑。依赖参考快照的 2 条 vendor
一致性用例在没有 `_references` 目录时会自动跳过。测试覆盖检索语义、金标逐位回归、
增量维护与全量重建逐位一致、归档幂等、观测 schema 迁移和 CLI 输出。

## 已知边界

- 单人、单机、本地 SQLite（WAL）；并发安全限于单进程多线程，不是分布式存储或多租户服务。
- 不是向量库：召回基于 BM25 + 标签门控，不做 embedding、不调用模型。
- 代理信号（`lexical_reuse` / `searched_again`）是启发式代理，不是因果判断；死记忆/冗余记忆只给候选清单。
- `why-memory` / `why-query` 的逐事件回放只在 14 天观测窗口内可用；更早只能看日汇总。
- 多个 provider 实例同时冷启动时共享索引/进程内快照的改造（`IndexRegistry`）还在进行中；
  当前默认 `inproc`，每个 provider 实例各自预热。
- `LEDGER_TRANSPORT=service` 的服务化骨架已就位但默认不启用，协议兼容与 2× 库预热仍在推进。

实现层的不变量、字段口径与历史决策（原 README §7）见 [NOTES.md](NOTES.md)。

## 归属

见 [`NOTICE`](NOTICE)：`vendor/brain4agent/` 为 Apache-2.0 的逐字节第三方副本；其余代码为本项目原创。
