# GitHub Issue #3: 贡献：BM25 内核 Rust 扩展（建索引+打分两个纯函数入口，实测基线 + 端到端可行性已验证）

URL: https://github.com/zyplanet/TaggedAgentLedger/issues/3
State: OPEN

---

# 给 TaggedAgentLedger 的贡献 issue：BM25 内核性能优化单（Rust 扩展：建索引 + 打分两个纯函数入口，实测数据 + 端到端可行性）

> 版本：v1（2026-12-29，公司侧 hermes-memory 团队出）。本单与既有两单（#1 性能与命中率优化、#2 观测口径修正）的关系：**#1 主张四的增量同步降"触发次数"、本单主张 Rust 内核降"每次成本"，同根因（全量重建）的两条互补解法**，可独立实施也可并行。数据源：我方生产环境 `ledger_obs.db` 采样（98 事件）+ 隔离副本微基准 profile，全部数字三方独立复核钉死。

---

## 0. 我方实测证据（为什么值得做）

**生产观测（98 live 事件）**：全量重建家族（`sync=full dirty=external`）28/99 事件、单次 600–2000ms，是时延 p95 尾巴的主体（我方全代际 p95 基线 1811ms）；长 query（120+ terms 模板类）单次搜索 57.6ms。

**隔离副本微基准（5005 行 / 6.48M chars，bigram 分支）**：

| 段 | 实测 | 说明 |
|---|---|---|
| 分词段（全量重建时） | ≈0（增量行一次性付） | tokens 列已持久化 5004/5006，`_full_state_from_db`（store.py L697–720）吃持久化 tokens，只对缺失/branch 不匹配行重算并回写——**我们最初把"存量行一次性回填"误计入重建成本，亲读代码勘误在此** |
| 建索引段（全量重建 5000 行） | **937ms** | 全量重建的主成本段 |
| 长 query 搜索（120+ terms） | **57.6ms/次** | 与 query token 数正相关（corr=0.43，实测） |
| 短 query 搜索 | 0.7–2.7ms | 非瓶颈 |

**端到端可行性（我方已验证）**：pyo3 0.29.3 + maturin 构建 cp314 wheel、同版 python 3.14.9 import + 调用成功。**pyo3 版本坑：0.23.5 不支持 Python 3.14，必须 ≥0.26。**

---

## 主张一：BM25 建索引 + 打分内核的 Rust 扩展（两个纯函数入口）

### 根因

BM25 打分是纯 Python（vendored B4A tokenize.py 1205 行），建索引 937ms/5000 行、长 query 打分 57.6ms——该成本**乘在每次全量重建与每次长 query 召回上**（乘性成本），且形态对 Rust 极友好：纯函数、无 IO、无网络。

### 语义定义（实现后两边必须一致的句子）

> **分词不进 Rust**（query 侧 tokens 统一在 Python 算好——bigram/jieba 分支留在 Python，绕开 jieba-rs 词表对齐坑）；**Rust 扩展只提供两个纯函数入口**：`build_index(tokens) -> Index` / `search(query_tokens) -> [(doc_id, score)]`；Python 侧 `core/retrieval.py build_index` 与 `store.py search` 调用点签名不变，实现面在装配层切换；**Rust 不可用时自动回退纯 Python B4A**（与既有 jieba/bigram 双分支测试双跑惯例同构）；**obs 每条召回事件记录实际走的实现路径**（rust/python/fallback-reason 三态）——否则双实现漂移时验收数字混两套样本，"达标"可能是 fallback 抢救的假绿。

### 修法（行为级）

1. Rust crate（建议名 `ledger-core-rs`）：pyo3 ≥0.26 绑定，maturin 构建，两个入口吃持久化 tokens 列；
2. Python 装配层按"Rust 可用→crate，不可用→纯 Python B4A"切换，切换对上层调用点零感知；
3. obs schema 增实现路径落点（`recall_event` 加 `impl` 列或 `phase_json` 加 `impl` 键）——现有 `search_source` 全 99 行恒 'search'、`phase_json` 键集无 impl 键，**这是 schema 缺口，伴生交付**；
4. 验收数字只取 rust 路径样本判定，**fallback 样本单列报数不进达标判定**——fallback 触发率本身是部署健康指标。

### 验收口径

1. 建索引段微基准（隔离副本 5000 行）：937ms → **<100ms**（rust 路径样本）；
2. 长 query 打分（120+ terms）：57.6ms → **<5ms**（同上）；
3. bit-exact 金标准：同一份 fixture 语料 + 同批 query，Python 与 Rust 双跑**排序逐位相等（含 tie 序）**——见配套 issue（bit-exact 保障体系单），本单不验收语义等价，但实现不得绕过该保障；
4. obs 每条事件可回答"走的哪条实现"；fallback 触发率可见。

---

## 主张二：Python 侧的收益上限声明（分词段不进承诺）

**分词段（1109ms 量级）不由本扩展解决**：tokens 持久化后全量重建不付分词成本（新行入库一次性付 + 回写），增量行分词是 Python 侧摊平的；jieba（issue #1 主张二）落地后 token 数再减半，进一步压缩。**任何"Rust 把重建降到 X"的承诺必须按段拆**，混报全额会在验收时对不上账——我方自己踩过（最初报"重建 2s 全额"含一次性回填，勘误记录见 §0）。

---

## 附：我方工具链踩坑清单（Rust 构建环境备注）

- pyo3 ≥0.26 是 Python 3.14 的硬门槛（0.23.5 实测不支持）；
- 受限网络环境（进程白名单代理）下 cargo 拉依赖可能需要 CONNECT 中继，我方方案：本地 python relay（90 行）转发 cargo → 白名单代理 → crates.io——**pip/maturin 走镜像与 cargo 走代理两者不能混设**，混设必炸；
- 构建产物为纯本地 wheel，运行期无网络依赖，与贵方"一切本地"的设计原则一致。

