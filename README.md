# TaggedAgentLedger

**给 AI agent 用的本地长期记忆账本 —— 标签门控、四级检索、每次召回都看得见。**

![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003b57)
![Hermes Agent](https://img.shields.io/badge/Hermes%20Agent-memory%20provider-6b4fbb)

TaggedAgentLedger 是 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 的一个
memory provider 插件：每条记忆是一行带**种类（kind）+ 标签（tags）**的文本，存在本地 SQLite；
召回按**会话 → 项目 → 画像 → 全局**四层做 BM25 检索，每次最多注入 10 条。前三层按
会话 / 项目 / 画像严格门控，第四层 `global` 是不分作用域的全库兜底（默认最多占 3 条）——
跨项目、跨会话的记忆只从 global 层来。每次召回还会在旁边的 `ledger_obs.db` 里留一条结构化事件：
命中了哪几层、丢了多少候选、耗时多少——出了问题能直接回答“为什么这条没召回”“哪类查询总落空”
“该拧哪个旋钮”。整套东西纯本地运行：无网络、无 embedding、无 LLM 调用。

在 ~5k 行库、单机、bigram 分支下，8k 字输入的热召回 p95 约 **1.4 s**（门限 3 s）；
6976 行库上 4 个 provider 实例并发冷启动 **12/12 无空召回**（改前 16/20 空召回）——见[实测](#实测)，可复现。

## 看它跑起来

下面是**干净临时库现场跑**的真实输出节选（`tests/acceptance/readme_demo/readme_demo2.py`，
不含任何线上数据，路径与 id 已缩短；脚本还会打印 `memory_add` 与 `memory_stats` 节选）：

```text
$ python tests/acceptance/readme_demo/readme_demo2.py

== prefetch('我平时怎么跑训练的') ==
## ledger recall (session=demo-sess, count=3, ref=7751cf76)
Recalled memory — use only if relevant to the current turn.
- [project] (preference) [作者:dev] 训练偏好：用 WSL 跑训练，日志放 ~/train/logs
- [project] (procedure) [作者:dev] 起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0
- [project] (fact) 训练脚本入口：python train.py --config configs/tiny.yaml
corpus missing terms: 我平, 平时, 时怎, 怎么, 么跑, 练的

== obs cli health (clean demo db, 1 event) ==
== Q1 HEALTH window=24h (raw_days=1, rolled_days=0, origins=live) ==
events          : 1  (ok=1 empty=0 error=0)
hit_rate        : 1.00   zero_hit=0.00   dedup_empty=0.00 (0)   error_rate=0.00
cold_start      : n=1  max=0.909  (excluded from latency hists / R7)
injected        : 3 rows / 1 events (avg 3.0)
drop_reason     : duplicate=6 low_coverage=0 budget=0 already_injected=0
tier_funnel     : session s/c/k 0/0/0 cut=0 | project s/c/k 3/3/3 cut=0 | profile s/c/k 3/3/0 cut=0 | global s/c/k 3/3/0 cut=0
verdict         : insufficient_window (events=1 < 30)
```

几个不太直观的字段（同一脚本的 `readme_demo.py` 还会打印 `deadline_hit` / `warm_ready`）：

- `count=3`：这次注入的三条，全部来自 `project` 层；`[author]`/`kind` 是标签门控命中的依据。
- `corpus missing terms`：查询里**全库都没出现过**的词（bigram 分支按双字切分；装了 `jieba` 时是词级，切成 `我 / 平时 / 的`）。
- `duplicate=6`：`profile`、`global` 层又搜到的同样三条被去重丢掉，不再占预算。
- `drop_reason` 其余为 0、`tier_funnel` 的 `cut=0`：没有触发预算截断。
- `verdict: insufficient_window (events=1 < 30)`：判断类规则要满 30 条事件才触发，只有 1 条时照实报“窗口不够”。
- `cold_start`：进程内首查被单列，不混进时延直方图和 R7 规则。

<details>
<summary>复现命令</summary>

```bash
git clone git@github.com:zyplanet/TaggedAgentLedger.git && cd TaggedAgentLedger
python3 tests/acceptance/readme_demo/readme_demo.py    # store 级：3× add + tiered_search
python3 tests/acceptance/readme_demo/readme_demo2.py   # provider 级：prefetch + memory_stats + obs health
```

两个脚本会在本机 scratch 目录下各建一个干净临时库并清理旧目录（可用 `DEMO_DIR` 指定位置）；
`readme_demo2.py` 需要本机有 `hermes-agent` 源码树，可用 `HERMES_AGENT_ROOT` 指定（默认 `%LOCALAPPDATA%\hermes\hermes-agent`）；
`B3_ROOT` 默认指向 `D:/hermes-workspace/hermes-memory`，换 checkout 时请显式设置。

</details>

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
- **冷启动有预算、进程内共享索引**：首次查询最多等后台预热 7 秒（两段式：全局索引先就绪），
  等不到就降级返回；同一库的多个 provider 实例共享一份不可变索引快照（见[实测](#实测)）。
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
- 进程内 `core/index_registry.py` 按 `(db 路径, 分词分支)` 维护一份不可变 `IndexState` 与单飞预热，
  多个 provider 实例共享同一快照；读路径不持锁。

## 快速开始

**前置条件**

- Python **3.11+**（用到 `datetime.UTC` 与 `dataclass(slots=True)`）
- 可选 `jieba`：装了就走词级中文分词，没装走 bigram 兜底，两条分支都有测试

**1. 安装为 Hermes Agent 插件**

```bash
python plugin/install.py <HERMES_HOME> --allow-real
# 把插件入口、core/、adapter/、vendor/、service/、README/NOTES 拷到 <HERMES_HOME>/plugins/ledger/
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

## 实测

**问题**：记忆库几千行、单进程内，召回有多快、多稳？并发冷启动还会不会空召回？

环境：Windows 11、单机、单进程，网关 venv 的 Python（无 `jieba`，走 bigram 分支）；
运行日期 2026-12-27。两张表分属不同数据集，来源列分开标。

**A. 回归门（`tools/release_gate.py` 自建的 ~5.0k 行库，1× 库）**

| 指标 | 门限 | 实测 | 来源 |
|---|---|---|---|
| 预热完成时间（prewarm 1×） | 完成即可 | **1942.7 ms** | `release_gate.py` @ `073d3cf`，`gate_b3d_verifier.log`（19:26） |
| 8k 字输入 warm 召回 p95 | ≤ 3000 ms | **1395.8 ms**（7 次，p50 1323.8） | 同上 |
| 并发写入最大耗时（concurrent add max） | ≤ 500 ms | **392.18 ms**（median 9.5 / p95 242.8） | 同上；同提交另两次 run 为 188.9 / 266.0 ms，随机器负载波动 |
| 事件循环心跳最大间隔 | ≤ 1000 ms | **98.0 ms** | 同上 |
| 检索等锁 p95（lock_wait） | ≤ 150 ms（目标 ≤ 50） | **34.5 ms**（max 91.7） | 同上 |

门限就是 `tools/release_gate.py` 的硬门，超过即失败；最后一列的数字都可以用同一脚本复现。

**B. 同一件事改前 / 改后：4 个 provider 实例并发冷启动**

数据集：6976 行冻结副本（`_references/asof-6976-ledger.db`，15:09 冻结，不入库）；4 线程同参数同时冷起。

| 版本 | 空召回 | 最大耗时 | 备注 |
|---|---|---|---|
| batch2 `1587f4c` | **16/20** | 8475.7 ms | 每个实例自己建一份索引，prepare 超出预算上限最多 +4660 ms |
| batch2d `071083f` | 7/8 | 6618 ms | 预算约束收住了，但 4 份冷建仍在 GIL 上串行 |
| batch3d `073d3cf` | **0/12** | 5361 ms（区间 3473–5361） | 同库共享一份索引、只预热一次；`warm_ready=1, deadline_hit=0, count=10`，`build_count=1` |

来源：`tests/acceptance/b3_index_registry/g1_cold4.py` ×3 轮（`b3d_runall.log`，19:19–19:22）；
改前数字见验收报告 `reports/acceptance_batch2b_1587f4c.md`（内部归档）与 `tests/acceptance/b2_1587f4c/v_b2_cold4.py`。
同口径的降级出口实测：clean 状态占用构建锁时 `lock_wait_ms = 0`、仍返回完整证据；
stale 状态下占用构建锁时 `lock_wait_ms ≈ 607 ms` 并显式标 `deadline_hit=1, warm_ready=0`（证据来自旧快照、不含新行）。

**能说明什么，不能说明什么**

- 同一提交的 `concurrent add max` 在三次 run 里是 189 / 266 / 392 ms——单机波动大，引用时要带“一次 run”。
- 门限（3000 / 500 / 1000 / 150 ms）是 `release_gate.py` 的内部回归门，不是对外承诺；
  入口 7 s、内部 4 s、预热 7 s 是**降级预算**，和门限是两套数，别混用。
- **TARGET-OPEN**：2× 库（10014 行）预热 **7497.6 ms**（超过 7 s 预热预算）、8k p95 **2628.2 ms**；
  多个**不同** DB 同时首次加载（跨库冷建）6948.9 / 6994.9 ms——这类跨库场景不计门，也尚未解决。
- 这些数字只代表一台机器、一个 ~5k–7k 行库、bigram 分支；换机器/换库请在本地复跑。

<details>
<summary>复现方法</summary>

8k 输入取自 `tools/release_gate.py` 里的固定样例（122 字重复 100 次后截 8000，防止数字口径漂移）：

```python
BASE = (
    "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警，"
    "需要你帮忙看一下是不是因为连接池参数的问题。另外顺便确认一下上次说的缓存预热策略，"
    "如果每次请求都要重新建立连接，延迟肯定下不来，麻烦给一个明确的排查顺序和验证方法。"
)
Q8K = (BASE * 100)[:8000]
assert len(BASE) == 122 and len(Q8K) == 8000
assert hashlib.sha256(Q8K.encode()).hexdigest() == (
    "71cc84c8b980596c1aa4d77f3dc88adf6cdde601dc42b77392e1cb212623b10c"
)
```

调用参数同 gate：`tiered_search(Q8K, session_id=<库里首个 session:*>, project=<首个 project:*>, profile="default", deadline_ms=4000)`，`entry_budget_ms` 走默认（7000），warm 态跑 7 次取 p50/p95。

```bash
python3 tools/release_gate.py                                  # A 表：硬门 + bench（自建库，无需外部文件）
# B 表与 G1–G5（需要 6976 行冻结副本，见下）
B3_ROOT=<checkout> B3_SOURCE_DB=<path>/asof-6976-ledger.db \
  python tests/acceptance/b3_index_registry/run_all.py --runs 3
B2_ROOT=<checkout> python tests/acceptance/b2_1587f4c/v_b2_cold4.py 1              # 改前基线（用 live 库）
```

- **B 表前置条件（6976 行冻结副本）**：`tests/acceptance/b3_index_registry/` 默认读 `_references/asof-6976-ledger.db`，
  也可用 `B3_SOURCE_DB=<path>` 指定。它不随仓库分发：2026-12-27 15:09（raw_turn 保留裁剪之前）从当时的
  live `ledger.db` 用 SQLite backup API 拷出，共 6976 行；可用 `sqlite3 <db> 'select count(*) from memories'` 校验等于 6976。
  缺这份副本时脚本会打印 WARNING 并回退到 live 库的 as-of 切片，行数不等于 6976，B 表数字不可复现（也不再判 FAIL dataset）。
- **运行产物不落仓库**：G1–G5 的工作库与报告写到系统临时目录（`B3_SCRATCH` 可覆盖），不会脏 `git status`。
- 注：`release_gate.py` 用的是它自建的 ~5k/10k 行库，G1 用的是 6976 行真实库副本——两张表数字不可交叉引用。

</details>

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
四层漏斗、注入条目、缺词与全库缺词、`deadline_hit` / `warm_ready` / `build_ms` / `phase_json` 等。
观测路径全部 fail-open，出错只记 `suppressed_writes`，绝不影响召回。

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
退出码：0 正常、1 错误/旧 schema、2 无观测数据。`health` 的真实输出见[看它跑起来](#看它跑起来)。
事件保留 14 天、日汇总保留 180 天、文件上限 20MB（超了从最旧一天整日删，今天永不删）。

`advice` 的 9 条规则（R1–R9）把现象映射到旋钮：预算截断、覆盖度/停用词、长 query 清洗、
重复查询、跨层去重、注入位置与文案长度、时延回退、死记忆候选、低引用记忆候选；
阈值集中在 `core/obs/model.py`，详细口径见 [NOTES.md](NOTES.md)。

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
| `LEDGER_ZH_STOPWORDS` | `1` | 中文 query 闭类虚词过滤开关（只动查询侧，非法值回退默认并写 `config_warning`） |
| `HERMES_MEMORY_OBS` | `1` | 观测总开关（`0` = 不建库、不读配置外文件） |
| `HERMES_MEMORY_OBS_DB` | 主库旁 `ledger_obs.db` | 观测 sidecar 路径 |
| `HERMES_MEMORY_OBS_CAP_BYTES` | 20MB | sidecar 容量硬上限 |
| `LEDGER_TRANSPORT` | `inproc` | `service` 时走本机 loopback HTTP 服务 |
| `LEDGER_TOKENIZER_BRANCH` | 未设（解释器探测） | `bigram` 或 `jieba`，显式钉住分词分支（服务进程与健康检查 `tokenizer_branch` 同源） |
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
它只是轻量客户端，向本机 ledger service 发 `POST /v1/maintenance.archive` 发起归档（不直接开库写；
服务未运行时明确失败退出 1），由服务进程完成归档并顺手做 obs 的 rollup 与保留/容量清理（obs 失败不影响归档结果）。
窗口模式是 `[now-Nh, now)`；也可以 `--date YYYY-MM-DD` 补固定某天。
单条消息长度超过 `MAX_CONTENT_CHARS`（100_000）时按头部截断入库（保留前 99936 字 + 固定标记 `
…[archiver truncated N chars]`），不再阻塞会话；截断次数在报告里另计 `truncated_oversize`（不计入对账分割和，该消息仍计入 `inserted`）。

## 设计原则

- **fail-open**：观测全部 try/except，失败只累加 `suppressed_writes`，召回永远不受影响。
- **有界**：事件字段限长、sidecar 20MB 硬上限、保留期与单次召回预算见「观测与调优」「配置」。
- **只诊断不行动**：报告只给“实测值 + 旋钮 + 证据 + 复核命令”，不自动改记忆、不改配置。
- **口径可复算**：分位由固定桶直方图落库后插值（带 `_est`），观测原始事件与日汇总不双计。
- **旧库显式失败**：schema 漂移会明确报 `stale obs schema: missing …`，不静默丢事件。

## 测试

```bash
python3 -m pytest tests -q      # 446 passed（装了 jieba 的机器；干净 clone 下 444 passed + 2 skipped）
python tests/venv_smoke.py      # 仅标准库环境（bigram 分支）冒烟
```

`pytest` 与 `jieba` 都是可选的：没有 jieba 就用 bigram 分支跑。依赖参考快照的 2 条 vendor
一致性用例在没有 `_references` 目录时会自动跳过。测试覆盖检索语义、金标逐位回归、
增量维护与全量重建逐位一致、归档幂等、观测 schema 迁移和 CLI 输出；
`tests/acceptance/` 下是验收脚本（`b3_index_registry/` 对应[实测](#实测)的 G1–G5，`readme_demo/` 对应[看它跑起来](#看它跑起来)）。

## 已知边界

- 单人、单机、本地 SQLite（WAL）；并发安全限于单进程多线程，不是分布式存储或多租户服务。
- 不是向量库：召回基于 BM25 + 标签门控，不做 embedding、不调用模型。
- 代理信号（`lexical_reuse` / `searched_again`）是启发式代理，不是因果判断；死记忆/冗余记忆只给候选清单。
- `why-memory` / `why-query` 的逐事件回放只在 14 天观测窗口内可用；更早只能看日汇总。
- 同一 DB 多实例已共享一份索引；**多个不同 DB 同时首次加载（跨库冷建）仍无法共享**，冷启动会互相争抢（见[实测](#实测)的 TARGET-OPEN）。
- 2× 库（万行量级）的预热时间仍超出 7 s 预热预算（见[实测](#实测)）。
- `LEDGER_TRANSPORT=service` 的服务化骨架已就位但默认不启用，协议兼容与 2× 库预热仍在推进。

实现层的不变量、字段口径与历史决策（原 README §2–§7）见 [NOTES.md](NOTES.md)。

## 归属

见 [`NOTICE`](NOTICE)：`vendor/brain4agent/` 为 Apache-2.0 的逐字节第三方副本；其余代码为本项目原创。
