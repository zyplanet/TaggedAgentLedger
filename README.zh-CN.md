# TaggedAgentLedger

**给 AI agent 用的本地长期记忆账本 —— 标签门控、四级检索、每次召回都看得见。**

![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003b57)
![Hermes Agent](https://img.shields.io/badge/Hermes%20Agent-memory%20provider-6b4fbb)

[English](./README.md) | 简体中文

TaggedAgentLedger 是 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 的 memory provider 插件：每条记忆是一行带**种类（kind）+ 标签（tags）**的文本，存在本地 SQLite。召回按**会话 → 项目 → 画像 → 全局**四层做 BM25 检索，每次最多注入 10 条；前三层按会话 / 项目 / 画像严格门控，第四层 `global` 是唯一跨项目通道（默认最多 3 条）。每次召回还会在旁边的 `ledger_obs.db` 里写一条结构化事件：命中了哪几层、丢了什么、为什么丢、耗时多少——出了问题能直接回答“为什么这条没召回”“哪类查询总落空”“该拧哪个旋钮”。整套东西纯本地运行：无网络、无 embedding、无 LLM 调用。

在 ~5k 行库、单机、bigram 分支下，8,000 字输入的热召回 **p95 1,620 ms**（门限 3,000 ms）；6,976 行冻结副本上 4 个 provider 实例并发冷启动 **12/12 有证据**。门限、实测数字以及它们**不能说明什么**都在[实测](#实测)。

## 看它跑起来

下面是干净临时库现场跑的真实输出（`tests/acceptance/readme_demo/readme_demo2.py`，id 已缩短，不含任何线上数据）：

```text
$ python3 tests/acceptance/readme_demo/readme_demo2.py

== prefetch('我平时怎么跑训练的') ==
## ledger recall (session=demo-sess, count=3, ref=f27a02e7)
Recalled memory — use only if relevant to the current turn.
- [project] (preference) [作者:dev] 训练偏好：用 WSL 跑训练，日志放 ~/train/logs
- [project] (fact) 训练脚本入口：python train.py --config configs/tiny.yaml
- [project] (procedure) [作者:dev] 起训练前先 source ~/venv/bin/activate，再 export CUDA_VISIBLE_DEVICES=0
corpus missing terms: 我, 平时

== memory_stats (excerpt) ==
{"by_kind": {"fact": 1, "preference": 1, "procedure": 1}, "graveyard": 0, "last_recall": {"session_id": "demo-sess",
 "query": "我平时怎么跑训练的", "count": 3, "deadline_hit": false, "warm_ready": true, "injected_ids": [...]}}

== obs cli health (clean demo db, 1 event) ==
== Q1 HEALTH window=24h (2026-12-27 → 2026-12-28, raw_days=1, rolled_days=0, origins=live) ==
events          : 1  (ok=1 empty=0 error=0)
hit_rate        : 1.00   zero_hit=0.00   dedup_empty=0.00 (0)   error_rate=0.00
injected        : 3 rows / 1 events (avg 3.0)
drop_reason     : duplicate=6 low_coverage=0 budget=0 already_injected=0
tier_funnel     : session s/c/k 0/0/0 cut=0 | project s/c/k 3/3/3 cut=0 | profile s/c/k 3/3/0 cut=0 | global s/c/k 3/3/0 cut=0
top_missing     : 平时×3 我×3 跑×2 (n_terms=8, 模板疑似占比=0.0)
corpus_missing  : 平时×1 我×1 (n_terms=2)
long_query_low_cov: 0 / 0 (0.00)  cleaned=0 legacy=0  basis=raw_detail
dead_memories   : non_raw_live=3 eligible=0 dead=0 ratio=0.00 (grace=3d, no flag (denominator < min))  raw_turn live=0 (not counted as dead; retention window)
repeat_query    : 0 / 1 (0.00)  top: c81efc2e984ddf94×1
verdict         : insufficient_window (events=1 < 30)
```

几个不太直观的字段：

- `count=3`：注入的三条全部来自 `project` 层；`[author]` 和 `kind` 是标签门控命中的依据。
- `corpus missing terms`：查询里**全库都没出现过**的词（bigram 分支按双字切分；装了 `jieba` 时是词级，报 `我, 平时`）。
- `duplicate=6`：`profile`、`global` 层又搜到的同样三条被去重丢掉，不再占预算。
- `long_query_low_cov` 和 `dead_memories` 是规则 v2.3 新加的两条：长/多行 query 的低覆盖比例**只按 raw 明细**算（`basis=raw_detail`，语义清洗过的和 legacy 事件单独分桶），以及超过 3 天宽限期的陈旧非 `raw_turn` 记忆（`raw_turn` 只报告、不算死记忆）。
- `verdict: insufficient_window (events=1 < 30)`：判断类规则要窗口内满 30 条事件才触发，只有 1 条时照实报“窗口不够”。

<details>
<summary>复现命令</summary>

```bash
git clone git@github.com:zyplanet/TaggedAgentLedger.git && cd TaggedAgentLedger
python3 tests/acceptance/readme_demo/readme_demo.py    # store 级：3× add + tiered_search
python3 tests/acceptance/readme_demo/readme_demo2.py   # provider 级：prefetch + memory_stats + obs health
```

两个脚本各建一个干净临时库并清理旧目录（`DEMO_DIR` 可指定位置）；`readme_demo2.py` 还需要本机有 `hermes-agent`
源码树（`HERMES_AGENT_ROOT`，默认 `%LOCALAPPDATA%\hermes\hermes-agent`）和本仓库的 checkout（`B3_ROOT`）。

</details>

## 特性

- **四级分层召回**：`session → project → profile → global` 各建独立 BM25 索引，各有预算（默认 `2,3,2,3`），没用完的顺延给下一层；`jieba` 可用时走词级分词，否则 bigram 兜底，两条分支都有测试。
- **标签门控是强制的**：没有标签写不进去；前三层只在各自作用域里找，跨项目记忆只从 `global` 层来（默认最多 3 条）。
- **生命周期完整**：`supersede`（版本递增、旧 id 重定向）/ `delete`（进墓地，留墓碑）/ `restore` / `decay` / `prune` / `duplicates`（simhash + 内容哈希的重复候选组）。
- **注入账本**：记住某个会话已经收到过哪条记忆的哪个版本，同一条不会重复注入；历史压缩折叠后按载体行（carrier line）重新对账。
- **带层的增量索引**：写入只追加一个不可变 overlay **层**并发布新快照，查询从不持锁；后台维护按二进制计数器方式归并大小相近的层，只有被覆盖副本超过其他层活跃文档数时才重建该层。层链打分与“整份重建 overlay”逐位相等。
- **有界的预热**：首查最多等 7 s（`LEDGER_WARM_WAIT_MS`，被 7 s 入口预算封顶）；全球索引先装，作用域索引在同一预算内尽力而为（global 就绪后，等剩余 scope 索引的追加等待上限为 2.5 s，`SCOPE_WAIT_CAP_MS`；请求的 scope 若快照成员为 0 则立即就绪、不建 0 行索引）。预热成本按 **token** 计价且**按后端分档**（Python 后端 `est_build_ms = ceil(tokens/1000) × 1.2 ms`，Rust 内核探测成功时 `× 0.25 ms`；`stats()["warm_cost_backend"]`）；超出预算的语料会被标记（`warm_over_budget`），在预算内降级而不是挂住。`jieba` 在 Python 后端配 5.6 M token 库会超容量（6769 ms > 6600）：打一条 WARNING 并**继续跑请求的分支，不自动回滚**；处理方式 = 修好 Rust 制品，或手动设 `LEDGER_TOKENIZER_BRANCH=bigram`。
- **可观测 sidecar + CLI**：`recall_event` 保留 14 天，日汇总 180 天，文件上限 20 MB；`health / advice / bad-queries / why-memory / why-query / trace` 直接给结论。
- **归档器**：把 Hermes `state.db` 的历史消息确定性归档成记忆（滚动 72 小时窗口或固定某天），幂等水位线，逐会话对账；超长消息按头部截断并打标记。
- **`raw_turn` 自动保留**：单条写入截断到 8,000 字；先归档再按 7 天 / 每会话 200 条 / 每会话 2 MB / 全局 5,000 条裁剪，墓碑保证下次归档不重插。
- **服务化可选**：`LEDGER_TRANSPORT=service` 把账本搬到本机 loopback HTTP 服务进程（`python -m service run`）；默认 `inproc`。

## 架构

```mermaid
flowchart LR
  subgraph host["Hermes Agent 宿主进程"]
    T["对话轮次"] --> P["LedgerProvider<br/>prefetch · sync_turn · 8 个记忆工具"]
  end

  subgraph plugin["plugins/ledger"]
    P --> S["LedgerStore<br/>四级 BM25 · 注入账本 · 生命周期"]
    P --> O["ObsStore<br/>recall_event · 日汇总"]
  end

  S --> DB[("ledger.db<br/>memories · graveyard · tombstone<br/>injection_ledger · archive_watermark")]
  O --> OBS[("ledger_obs.db<br/>recall_event · obs_daily")]

  SRC[("Hermes state.db")] -->|每 3 小时 cron| AR["Archiver<br/>窗口归档 · 幂等 · 对账"] --> S
  OBS --> CLI["python -m core.obs.cli<br/>health · advice · why-memory"]
  P -.->|LEDGER_TRANSPORT=service| SVC["service · 本机 loopback HTTP<br/>开启时是唯一写者"]
```

- `core/` 是纯库：不导入 Hermes、不联网、不调模型，可单独测试和复用。
- `adapter/` 是宿主胶水：`provider.py` 实现 Hermes 的 `MemoryProvider`，`archiver.py` 负责归档，`service_provider.py` 是服务模式客户端。
- `plugin/` 是安装入口与 cron 任务体；`vendor/brain4agent/` 是逐字节保留的第三方副本（分词 / simhash）。
- `core/index_registry.py` 在进程内按 `(db 路径, 分词分支)` 维护一份不可变 `IndexState` 与单飞预热；读路径不持锁。

## 快速开始

**前置条件**

- Python **3.11+**（用到 `datetime.UTC` 与 `dataclass(slots=True)`）
- 可选 `jieba`：装了走词级中文分词，没装走 bigram 兜底，两条分支都有测试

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

> `install.py` 只拷文件，不改配置；装完需要重启宿主进程，运行中的进程不会热加载插件。

> **重装不毁本地增补（issue #7）**：`install.py` 把本次从仓库拷出的全部文件记在 `<plugins/ledger>/.tal-install-manifest.json`。下次装时，target 里**不在**该 manifest 中的文件或空目录都算「repo 之外的本机增补」（你自己加的入口脚本、笔记、额外目录）：先暂存到 target 兄弟目录 → 重建后再写回 → 逐文件校验字节数 → 打印 `preserve: <路径>` 和汇总行 `preserved N repo-external path(s) not shipped by this install`。上一版 manifest 里记过、当前仓库已不再 ship 的文件**不算**增补——重建时照删（不会永久残留）。`__pycache__`/`*.pyc`/`*.pyo` 永不算增补（重建会清掉）。首次安装没有旧 manifest 时退回拿「当前仓库部署清单」比较并打印 `note: no previous install manifest; comparing against this repo deploy list`：按打印的清单人工清理不需要的保留项，写出 manifest 后下一次不再出现该 note。

**3. 确认可用**

重启后对 agent 说一句“记一下：我在用 WSL 跑训练”，再问它“我平时怎么跑训练的”，或让它调用 `memory_stats`。

**数据在哪**：默认 `%LOCALAPPDATA%\hermes-memory\ledger.db`（POSIX：`~/.local/share/hermes-memory/`）。优先级：显式参数 > `HERMES_MEMORY_DB`（文件全路径）> `HERMES_MEMORY_HOME`（目录）> 默认。

## 实测

**问题**：几千行的记忆库、单进程内，召回有多快、多稳？并发冷启动还会不会空召回？

环境：Windows 11、单机、网关 venv 的 Python（无 `jieba`，走 bigram 分支），2026-12-28 在冻结树上测得。
`tools/release_gate.py` 复制 live 库并自建数据集：**1×** ≈ 5.0k 行，**2×** = 同样行复制一份（≈ 10.1k 行）。

**A. 1× 库硬门**——每行都是硬门，超了整次 run 失败（`tools/release_gate.py`）

| 指标 | 门限 | 实测 |
|---|---|---|
| 预热完成（prewarm 1×：global + 3 个 scope） | 完成即可 | **1,884 ms** |
| 8k 字输入热召回 `tiered_search` p95（7 次，p50 1,545 ms） | ≤ 3,000 ms | **1,620 ms** |
| 并发写入最大耗时（8k 检索同时 20 次 add；median 73.8 / p95 216.3 ms） | ≤ 500 ms | **266 ms** |
| 事件循环心跳最大间隔 | ≤ 1,000 ms | **93 ms** |
| 检索等锁 p95（max 89.5 ms） | ≤ 150 ms（目标 ≤ 50） | **26.7 ms** |
| 22 条对抗输入（空串、800 字边界、131k 字、代码块、NUL、16k 连续中文……） | 全部清洗成功、不触预算 | **22 / 22** |

同一次 run 的信息项——100 次 8k `raw_turn` 暖写之后，单次 add 的发布耗时：**p50 17.0 ms、p95 142.3 ms**（含分词 + 插入 + publish）。层链之前每次 publish 重建整份 overlay：短文档 32 / 64 / 128 / 200 篇 = 2.4 / 6.1 / 18.5 / 31.9 ms，512 / 1,000 篇 = 217 / 800 ms；长 `raw_turn` 文档（每篇 ≈ 6.8k token）≈ 1.1 ms × overlay 篇数（300 篇 → 335 ms）。两行口径不同（整份 overlay 重建 vs 端到端 add），比形状不比小数。

**B. 2× 库（≈ 10.1k 行）：容量规则，不是更大的超时**

预热成本按 token 计价（`est_build_ms = ceil(tokens/1000) × 1.2 ms`），预算 `min(warm_wait, entry − reserve) = 6,600 ms`：

| 项 | 值 | 含义 |
|---|---|---|
| `warm_tokens_global`（2×） | ≈ 3.86 M token | 计价输入 |
| `est_global_ms` | 4,636 ms | 预测的 global 构建耗时 |
| `t_global`（实测） | **4,748 ms** | ≤ 6,600 ms → `PASS prewarm_2x_global_within_est` |
| `t_all`（global + 3 个 scope） | 7,571 ms | scope 是 best-effort，不承诺 |
| `warm_over_budget` | false | `est_global_ms > budget` 时置位（WARNING + stats） |
| 2× 热召回 8k `tiered_search` p95 | 3,035 ms | **TARGET-OPEN**（目标 < 1,500 ms） |
| 2× 单次 vendor `index.search` | 1,764 ms | **TARGET-OPEN**——纯 Python 打分的底 |

**C. 同一个库，4 个 provider 实例同时冷启动**（6,976 行冻结副本）

| 版本 | 空召回 | 最大耗时 | 说明 |
|---|---|---|---|
| 共享注册表之前（batch2 `1587f4c`） | 16 / 20 | 8,476 ms | 每个实例自己建一份索引 |
| 共享索引、预算收紧（batch2d `071083f`） | 7 / 8 | 6,618 ms | 4 份冷建仍在 GIL 上串行 |
| batch3d `073d3cf` | **0 / 12** | 5,361 ms | 每库一份索引；`warm_ready=1, deadline_hit=0, count=10`，`build_count=1` |

来源：`tests/acceptance/b3_index_registry/g1_cold4.py` ×3 轮。同口径的降级出口：clean 态占用构建锁时 `lock_wait_ms = 0` 且返回完整证据；stale 态占用构建锁时 `lock_wait_ms ≈ 607 ms` 并显式标 `deadline_hit=1, warm_ready=0`（证据来自旧快照、不含新行）。

**D. 服务传输**（`tools/release_gate.py --transport service`，信息项，全新 1× 副本）

| 项 | 值 |
|---|---|
| `tools.list` IPC 往返（10 次） | p50 **0.39 ms**，p95 **1.13 ms** |
| 新服务进程的首次 prefetch（8k 输入） | 2,414 ms —— prepare 1,890 ms + tiers 389 ms，返回 **9 条记忆** |
| 热态重复 prefetch RPC（同 query 同 session） | 每次 **137–160 ms**，`deadline_hit=false`；tiers ≈ 130 ms，其余是 IPC |
| 上述重复调用的 `count` | 0 —— 注入账本不允许同一会话重复投递同样的行 |
| `tokenizer_branch`（`GET /v1/health`） | `bigram`（与网关 venv 一致） |

**能说明什么，不能说明什么**

- 硬门（3,000 / 500 / 1,000 / 150 ms）是 `release_gate.py` 的内部回归门，不是对外承诺；7 s 入口预算、4 s 内部截止、7 s 预热等待是**降级预算**，另一套数，别混用。
- `concurrent write max` 主要受 8k 检索线程抢 GIL 影响，不是写路径本身：没有并发检索时同一批 add 只要 4–5 ms；多次 run 落在 248–392 ms——引用要带“哪次 run”。
- **TARGET-OPEN** 行（2× 热召回 p95、单次 vendor 调用）是每次都会记录的已知未达标项，gate 不因此失败；要达标得靠更快的打分（Rust/C），不是加超时。
- **2× 预热不总能塞进 7 s 预算**：这里（3.86 M token）global 阶段塞得进（4,748 ms ≤ 6,600 ms），超的只是 best-effort 的 scope；而翻倍的 6,976 行快照是 5.98 M token → `est_global ≈ 7.2 s > 6.6 s`，会被标 `warm_over_budget`，首查在预算内降级、后台建完。抬超时只会把超时推到宿主的 8 s join。
- C 表 是 `073d3cf` 上测的；后续批次保持共享注册表路径并用 A 表硬门把关，但 G1 本身没有重跑。
- 单机、单 ~5k–7k 行库、bigram 分支；换机器/换库请在本地复跑。

## 复现

```bash
python3 tools/release_gate.py                                    # A/B 表 + 信息项；自建数据集（内嵌 b7_golden_gate.py --skip-probes 硬门）
python3 tools/b7_golden_gate.py                                  # 发布前必跑：完整位精确金标门（含性能探针）
python3 tools/release_gate.py --transport service --json g.json  # 追加 D 表（起一个本机服务）
python3 tests/acceptance/readme_demo/readme_demo2.py             # 上面的干净库 demo
python3 -m pytest tests -q                                       # 全量测试
```

8k 输入取自 `tools/release_gate.py` 里的固定字符串（122 字中文段落重复后截 8,000 字），保证数字口径不漂：

```python
BASE = (
    "我们这边昨天把服务的部署脚本改了一下，结果今天早上发现日志里出现了很多超时报警，"
    "需要你帮忙看一下是不是因为连接池参数的问题。另外顺便确认一下上次说的缓存预热策略，"
    "如果每次请求都要重新建立连接，延迟肯定下不来，麻烦给一个明确的排查顺序和验证方法。"
)
Q8K = (BASE * 100)[:8000]
assert hashlib.sha256(Q8K.encode()).hexdigest() == (
    "71cc84c8b980596c1aa4d77f3dc88adf6cdde601dc42b77392e1cb212623b10c"
)
```

C 表需要 6,976 行冻结副本（`B3_SOURCE_DB`，默认 `_references/asof-6976-ledger.db`，不随仓库分发）：它在 `raw_turn` 裁剪之前用 SQLite backup API 拷出，可用 `select count(*) from memories` 校验等于 6976。脚本的工作库写到系统临时目录，不会脏工作区。

## Agent 工具（8 个）

| 工具 | 作用 |
|---|---|
| `memory_search` | 主动检索：`query`（超 2,000 字按头尾截断）、可选 `tags` / `kind` / `tiers=true`（四层）；默认 2 s 宽松截止，超时返回已得部分 |
| `memory_add` | 写入一条记忆：`kind` + 至少一个 `tag` + `text`（≤ 100k 字，超限报错） |
| `memory_supersede` | 用新版本替换旧记忆，旧 id 重定向到新 id |
| `memory_delete` | 移入墓地（记墓碑，次日归档不会把它插回来） |
| `memory_restore` | 从墓地按 id 原样恢复 |
| `memory_duplicates` | 重复候选分组报告（最多 200 组，带 `count/returned/truncated`） |
| `memory_decay` | 可选的权重衰减与清理（有保护阈值） |
| `memory_stats` | 记忆库概览、`last_recall`、观测 24h 摘要、载体对账计数 |

## 观测与调优

每次 `prefetch` 往 `ledger_obs.db` 写一行 `recall_event`：清洗后实际送检的 query、四层漏斗、注入条目、缺词与全库缺词、`deadline_hit` / `warm_ready` / `build_ms` / `phase_json` 等。投递按 `delivered_at` / `injected` 记三态（`undelivered` / `injected_missing` / `recorded`，NULL 明细永不当 0），`health` 只在窗口内没有 rolled 天时给出按 `k=q*(n-1)` 线性插值的 `p50_exact` / `p95_exact`（排除 `cold_start` 与模板短路，直方图字段仍是 `_est` 桶估计），`join-claims` 默认按 `delivered_at`（±120 s）把事件的期望注入 id 与 claim 台账对齐。观测路径全部 fail-open，出错只记 `suppressed_writes`，绝不影响召回。

```bash
# 在 <HERMES_HOME>/plugins/ledger 或源码仓库根目录下执行
python -m core.obs.cli health             # 最近 24 小时整体健康度（--window 7d|30d）
python -m core.obs.cli advice             # 下一步该调哪里（实测值、旋钮、证据、复核命令）
python -m core.obs.cli bad-queries        # 哪类查询效果差（长度 / 多行 / 重复 / 层级）
python -m core.obs.cli why-memory <id>    # 某条记忆为什么没被召回 / 被召回（8 步漏斗）
python -m core.obs.cli why-query --query "..."   # 某类查询为什么落空
python -m core.obs.cli trace --memory-id <id>    # 单条记忆的完整轨迹
python -m core.obs.cli maintenance        # 手动跑一次 rollup + 保留/容量清理
```

通用开关：`--json`（与文本同构）、`--include-origin replay,fixture`（默认只看 live）、`--obs-db`、`--main-db`、`--now <ISO>`（冻结时钟做回放）、`--session <sid>`。退出码：0 正常、1 错误/旧 schema、2 无观测数据。事件保留 14 天、日汇总保留 180 天、文件上限 20 MB（超了从最旧一天整日删，今天永不删）。

`advice` 的 9 条规则（R1–R9）把现象映射到旋钮：预算截断、覆盖度/停用词、长 query 清洗、重复查询、跨层去重、注入位置与文案长度、时延回退、死记忆候选、低引用记忆候选；阈值集中在 `core/obs/model.py`，详细口径与 v2.3 变化（R3 分桶、R8 宽限期）见 [NOTES.md](./NOTES.md)。

## 配置（常用环境变量）

四个时间预算各管一段，实际生效取当时最紧的那个：**工具层 2 s 宽松截止**（`memory_search`）/ **入口 7 s 整通墙钟**（含预热等待，超时降级）/ **单次 `tiered_search` 内部 4 s 截止** / **预热等待 ≤ 7 s 且被入口剩余时间封顶**。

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
| `LEDGER_TOKENIZER_BRANCH` | `bigram` | 分词分支：`bigram`（默认）或 `jieba`（vendored 0.42.1，显式开启；即使解释器能 import jieba 也不自动切）。非法值或 jieba 不可 import 时回退 `bigram` 并写 `config_warning`。切换分支用可中止的后台任务全量重分词（`retokenize_branch` / `stats()["retokenize"]`） |
| `LEDGER_TEMPLATE_SHORTCIRCUIT_PREFIXES` | 空 | 额外模板头部前缀白名单（`;` 或换行分隔、4–64 字符、最多 16 条；内置五族已默认生效：`[discussion:`、`[internal notification`、`[important: background process `、`[async delegation batch complete`、`@url:`；非法条目跳过并写入 `config_warning`） |
| `HERMES_MEMORY_OBS` | `1` | 观测总开关（`0` = 不建库、不读配置外文件） |
| `HERMES_MEMORY_OBS_DB` | 主库旁 `ledger_obs.db` | 观测 sidecar 路径 |
| `HERMES_MEMORY_OBS_CAP_BYTES` | `20MB` | sidecar 容量硬上限 |
| `LEDGER_TRANSPORT` | `inproc` | `service` 时走本机 loopback HTTP 服务 |
| `LEDGER_TOKENIZER_BRANCH` | `bigram` | 建索引与查询用的分词分支：`bigram`（默认）或 `jieba`（vendored 0.42.1，显式开启——不因解释器能 import 而自动切）；health/stats 报 `tokenizer_branch`；非法值或 jieba 不可 import 回退 `bigram` 并写 `config_warning` |
| `LEDGER_ARCHIVE_*` | — | 归档参数（`ROOT`/`LOOKBACK_HOURS`/`DATE`/`REPORT_DIR`/`DRY_RUN`/`PROFILES`） |

非法值一律回退默认值，并把原因记进 `memory_stats.config_warning`，不会静默生效。

### 服务模式（`LEDGER_TRANSPORT=service`）

服务进程（`python -m service run --port 0 --state-dir <dir>`，写出带端口和 token 的 `service.json`）持有库和索引；网关经本机 loopback HTTP 用 Bearer token 访问它，客户端超时 7.6 s（高于服务端名义 7.4 s 入口上限、低于宿主 8 s join）。`prefetch` 把剩余墙钟作为 `budget_ms` 传给服务，服务端把入口预算封顶为 `min(7000, budget_ms − 200)`（下限 1 ms，永不传 0）。索引状态不出服务进程，服务进程是数据库的**唯一写者**。服务端上限：请求体 ≤ 4 MB、`prefetch.query` ≤ 200,000 字符、`tool.call.args` ≤ 1 MB、在飞请求 16（`503 overloaded`，`service.stop` 和 health 豁免）、实例 32（按最久未用驱逐）。`service` 模式下插件入口只在本插件包命名空间内加载 loopback 薄客户端：不向 `sys.path` 加任何路径、不占用顶层 `core`/`adapter`/`service` 名，因此默认 home 与 `profiles/<name>` 两份插件副本可以在同一个 multiplexed gateway 进程里各自 import + 注册（两个 profile 各自保留记忆 provider）。客户端每次请求把超时同步到复用的 keep-alive socket，首请求的短超时（如 `initialize` 3.0 s）不再封顶后续 `prefetch`（契约 7.6 s 预算）。

#### 开机自启与进程守护（Windows 计划任务 + supervisor）

服务模式只有在服务真的在跑时才有用。两件事得同时成立：机器重启或被误杀后服务自己回来；而你故意 `python -m service stop` 时它真的停住、不再被拉起。`tools/service_task.py` 是 Windows 上同时拿到这两点的通用参考实现（用任务计划程序，仅标准库、不自造守护 daemon）；Linux 与 macOS 用本节末尾的原生配置片段。

```powershell
# 把 PATH\TO 换成你自己的路径再粘贴。

# 登录用户时启动（默认模式，普通用户免管理员权限即可安装）
python tools\service_task.py install --plugin-root PATH\TO\plugin-root --state-dir PATH\TO\state-dir --port 18765 --python PATH\TO\python.exe --tokenizer-branch jieba --hermes-agent-root PATH\TO\hermes-agent

python tools\service_task.py status --json     # 任务模式、service.json 元数据（绝不含 token）、/v1/health、日志尾部
python tools\service_task.py uninstall         # 卸载计划任务

# 在插件根目录下执行，`python -m service` 才能解析到
python -m service stop --state-dir PATH\TO\state-dir      # 优雅停止（rc=0）→ supervisor 随之退出，不再重拉
python -m service restart --state-dir PATH\TO\state-dir   # 停掉并拉起新进程（仍受守护）
```

`status` 输出示例（`--json` 返回同样字段并附 `supervisor_log_tail`；bearer token 永不出现）：

```
task 'TAL_Ledger_Service': installed (mode=boot)
service: pid 24020 alive=True port 18765 started_at 2027-01-01T13:34:06+00:00
health : ok=True pid=24020 tokenizer_branch=jieba
```

- `--plugin-root` 是包含 `service/`、`core/`、`vendor/` 的目录（仓库根目录，或部署后的 `plugins/ledger`）。它会被放到 `PYTHONPATH` 上且 **`vendor` 在最前**，保证 `import jieba` 用 vendored 版本；服务会 import `agent.*` 时再加 `--hermes-agent-root`。`install --dry-run` 只打印将要注册的 XML，不写盘、不做任何改动。
- 守护分两层。supervisor 循环在服务**非零退出**（被强杀/崩溃）时等待 `--restart-delay` 秒（默认 3）后重拉；服务**干净退出**（`rc=0`，`python -m service stop` 就是这种）则 supervisor 一起退出。计划任务本身由 `RestartOnFailure`（默认 999 次 / 1 分钟）+ 触发器保活与跨重启拉起，并设 `ExecutionTimeLimit=PT0S`、`MultipleInstancesPolicy=IgnoreNew`、电池不限制。supervisor 日志（`<state-dir>/service-supervisor.log`）是追加写且**永不轮转**——变大请自行裁剪或删除；服务若持续崩溃，默认会一直按 `--restart-delay` 重拉，可用 `--max-restarts N` 设上限；PID 频繁变化时看 `status` 打印的日志尾部定位原因。`service.json` 里的 bearer token 永不打印、永不写日志。
- **按“启动”的含义选模式。** `--mode logon`（默认）注册 `LogonTrigger`（延迟 15 s）+ `InteractiveToken` + `LeastPrivilege`，普通用户可装，但需要该用户登录桌面后才会运行。`--mode boot` 注册 `BootTrigger`（延迟 10 s）+ `LogonTrigger`（延迟 15 s），`LogonType=S4U` + `RunLevel=LeastPrivilege`，无需交互登录即可启动；注册需要管理员（UAC 提权）终端，非管理员运行会以退出码 5 给出清晰指引，不会硬失败留下一堆坏状态。覆盖同名已有任务时必须显式给 `--backup-dir <dir>`：先导出旧任务 XML，**已有的备份文件永不覆盖**；不给该参数则拒绝安装（退出码 2）且不做任何改动。
- **分词分支与首次启动。** 传 `--tokenizer-branch jieba`（或安装时设 `LEDGER_TOKENIZER_BRANCH`）会把该环境变量固化进服务环境。把已有库从 `bigram` 切到 `jieba` 会在可中止的后台任务里重分词全部行——约 5000 行约需 40–60 s；窗口内召回按契约 fail-open 返回空而不是卡死，迁移完成后自动恢复稳态。
- **升级重装注意。** 升级前先优雅停服务：运行中的服务（以及 `inproc` 模式的 gateway）会内存映射 `vendor/ledger_core_rs/*.pyd` 等原生扩展，Windows 下被映射的文件删不掉。先 `python -m service stop --state-dir <state-dir>`，替换文件后再用计划任务（`schtasks /Run /TN <task-name>`）或 `python -m service restart` 拉起。
- **边界声明（它不负责什么）。** 它只守护服务进程，不守护 gateway 或 Hermes 本身；这个工具是 Windows 任务计划程序的包装（其它平台用下面的 systemd/launchd 片段替代）；`install --dry-run` 只打印将要注册的 XML，不做任何改动。

Linux / macOS 不套用这个 Windows 工具，直接用系统原生机制（命令仍是 `python -m service run`，`vendor` 放在 `PYTHONPATH` 最前）。下面的路径只是示例，请按你的安装位置调整。

```ini
# /etc/systemd/system/tal-ledger.service（用户级可放 ~/.config/systemd/user/tal-ledger.service）
[Unit]
Description=TAL ledger loopback service
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/tal-ledger
Environment=PYTHONPATH=/opt/tal-ledger/vendor:/opt/tal-ledger:/opt/hermes-agent
Environment=LEDGER_TOKENIZER_BRANCH=jieba
ExecStart=/usr/bin/python3 -m service run --port 18765 --state-dir /var/lib/tal-ledger
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```xml
<!-- ~/Library/LaunchAgents/com.example.tal-ledger.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.tal-ledger</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string><string>-m</string><string>service</string>
    <string>run</string><string>--port</string><string>18765</string>
    <string>--state-dir</string><string>/var/lib/tal-ledger</string>
  </array>
  <key>WorkingDirectory</key><string>/opt/tal-ledger</string>
  <key>EnvironmentVariables</key><dict>
    <key>PYTHONPATH</key><string>/opt/tal-ledger/vendor:/opt/tal-ledger:/opt/hermes-agent</string>
    <key>LEDGER_TOKENIZER_BRANCH</key><string>jieba</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
</dict></plist>
```

`Restart=on-failure` 与 `KeepAlive` 配 `SuccessfulExit=false` 都只在异常退出时重拉，因此干净的 `python -m service stop` 会让服务保持停止，直到下次显式启动。

## 归档

```bash
# 先大窗口回填一次（水位线只前进，重复跑安全）
python -m adapter.archiver --hermes-root <HERMES_ROOT> --lookback-hours 168 --report report.md

# 日常：滚动窗口（默认 72h，覆盖机器关了一晚的补跑）
python -m adapter.archiver --hermes-root <HERMES_ROOT>
```

cron 任务体是 `plugin/ledger/cron/ledger_archive.py`（由 Hermes 零模型 cron 注册，本机每 3 小时一次）。它是薄客户端：只向本机 ledger service 发 `POST /v1/maintenance.archive`，自己不开库——所以 **cron 路径要求服务模式在运行**（服务进程完成归档并顺手做 obs 的 rollup 与保留清理；obs 失败不影响归档结果）。窗口为 `[now−Nh, now)`；`--date YYYY-MM-DD` 可补固定某天。单条消息超过 `MAX_CONTENT_CHARS`（100,000）时按头部截断入库（前 99,936 字 + 标记 `…[archiver truncated N chars]`），不再阻塞会话；截断次数单列 `truncated_oversize`（不计入对账分割和，该消息仍计入 `inserted`）。

## 设计原则

- **fail-open**：观测全部包起来，失败只累加 `suppressed_writes`，召回永不受影响。
- **有界**：字段限长、sidecar 20 MB 硬上限、保留期与单次召回预算如上；服务端请求有体积、query、参数、并发、实例上限。
- **只诊断不行动**：报告只给“实测值 + 旋钮 + 证据 + 复核命令”，不自动改记忆、不改配置。
- **口径可复算**：分位由固定桶直方图落库后插值（带 `_est`），观测原始事件与日汇总不双计。
- **旧库显式失败**：schema 漂移会明确报 `stale obs schema: missing …`，不静默丢事件。

## 测试

```bash
python3 -m pytest tests -q      # 全量套件（Python 3.14，装了 jieba；当前用例数见 NOTES.md）
python tests/venv_smoke.py      # 仅标准库环境（bigram 分支）冒烟
```

一个已知 flaky：`tests/test_service_skeleton.py::test_auth_unknown_method_bad_request_and_body_limit` 在 Windows
回环上偶发 `ConnectionAbortedError: WinError 10053` 导致该次 run 失败，重跑通过（冻结树那次未复现）。

`pytest` 与 `jieba` 都是可选的：没有 jieba 就走 bigram 分支。依赖 `_references` 快照目录的 2 条 vendor 一致性用例在缺目录时自动跳过。测试覆盖检索语义、金标逐位回归、增量与全量重建逐位一致、层链不变量（部分 shadow、归并、重建）、token 计价预热容量、服务语义（预算链、资源上限、协议兼容夹具）、归档幂等、观测 schema 迁移和 CLI 输出；`tests/acceptance/` 是上表背后的验收脚本（`b3_index_registry/` 对应 C 表，`readme_demo/` 对应[看它跑起来](#看它跑起来)）。

## 已知边界

- 单人、单机、本地 SQLite（WAL）；并发安全限于单进程多线程，不是分布式存储或多租户服务。
- 不是向量库：召回基于 BM25 + 标签门控，不做 embedding、不调模型。
- 代理信号（`lexical_reuse` / `searched_again`）是启发式，不是因果判断；死记忆/冗余记忆只给候选清单。
- `why-memory` / `why-query` 逐事件回放只在 14 天观测窗口内可用，更早只有日汇总。
- 同一进程内同库多实例共享一份索引；**多个不同库同时首次加载（跨库冷建）不共享任何东西**，仍会互相争抢。
- 2× 库（≈ 10k 行）的 global 索引过得了 token 计价容量检查，但它的 8k 热召回 p95（≈ 3.0 s）和单次 vendor 打分（≈ 1.8 s）仍是 **TARGET-OPEN**——底是纯 Python BM25 打分。
- 服务模式可选、默认关闭；一旦开启，cron 归档路径要求服务在运行。inproc 部署下归档请直接跑 `python -m adapter.archiver`。
- `obs_daily.long_query_low_cov` 是遗留列（v2.3 口径是 eligible、含多行），report 已不读它；30 天 R3 率按 raw 明细算，raw 已过期的 rolled 天用 `rolled_days_no_raw` 披露，而不是当作干净。
- 规则 v2.3 细节、不变量与历史决策见 [NOTES.md](./NOTES.md)。

## 归属

见 [`NOTICE`](./NOTICE)：`vendor/brain4agent/` 为 Apache-2.0 的逐字节第三方副本，其余代码为本项目原创；生命周期规则（supersede 重定向、墓地/恢复、带保护的 decay、双时态窗口）是对 Brain4Agent 文档化行为的独立重实现，未拷贝其它 Brain4Agent 文件。仓库结构、topics 与双语 README 约定（`README.md` 英文、`README.zh-CN.md` 中文）沿用 [FlashFetcher](https://github.com/zyplanet/FlashFetcher-MCP) 的同一套做法。
