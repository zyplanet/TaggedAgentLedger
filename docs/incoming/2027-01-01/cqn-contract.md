# C-QN — jieba 查询侧噪声过滤小合同（OPS-SVC-B 预备，草案 v3 · 定稿候选）

状态：v3（designer，2027-01-01）。dev 交付 commit `b50c1da9cbde6b321943448eb815290e48531088`
（`feat/jieba-query-noise`）后按本 v3 对齐；**合同文件本身不动 repo**（dev 在 commit 前把它复制到
`docs/incoming/2027-01-01/cqn-contract.md` 补 docs commit）。变更记录见 §6。

## 0. 为什么（一句话）

RED-2 的 10/200 `empty` 不是 jieba 切错词、也不是无匹配：检索层每轮都给出 kept=10 的候选，
但 jieba 支路把**纯标点和单字虚词**放进了查询词表（`，` df/N=30.0%、`？` 2.8%、`是` 22.0%、
`把` 19.7%、`你` 14.5%、`它` 12.5%……），排序被这些高 df 词主导，候选落到一小撮「万能记忆」
（含 35–41% 的 `[Discussion: …] You are @…` 会议样板），这些早在会话前面已被注入 → 注入层
`claim_injections` 去重后 count=0。r0 新鲜注入量 228（bigram）→ 189（jieba）。

## 1. 范围（白名单）

允许改：
- `core/retrieval.py` —— 只改 query 侧 jieba 过滤器：新增 `JIEBA_SINGLE_NOISE` frozenset（§2 R2 的
  19 个单字符，逐字照抄）、`filter_jieba_query_noise(tokens)`，把 `_jieba_query_zh` 从
  `_zh_wrap(b4a_tok.query_tokens)` 改为 §2 的**显式组合函数**（§2「组合顺序」逐字实现）。
- 新增 `tests/test_jieba_query_noise.py`。
- `NOTES.md`（§7.6 口径与实测数字）、`docs/incoming/2027-01-01/cqn-contract.md`（本合同快照）。

不得改（拒绝验收）：
- `vendor/**`（brain4agent / jieba 保持字节一致）、`b4a_tok.query_tokens` 本体
- 索引侧 `both_tokens` / 任何写入路径 / `memories.tokens` / `token_branch`
- bigram 支路（`_bigram_query_zh`、`ZH_STOPWORDS` 的语义与内容）
- 评分参数：k1=1.5 / b=0.75 / fuzzy / phrase_bonus=0.3 / proximity_*
- `adapter/**`、`plugin/**`、`service/**`、`tools/**`、既有测试断言
- 不新增环境变量开关（复用 `LEDGER_ZH_STOPWORDS` 已有语义即可）

## 2. 规则（R）与组合顺序

**已参考 `grepgraph_evo` 的查询侧过滤思路，但不采纳其 484 词表、`len<2` 全删、BM25 cap 公式**
（484 词表无法逐条审计；`len<2` 全删已被上游 D-019 实测 hit@1 0.900 更差；BM25 cap 属评分参数改动，
超出本小分支）。

查询侧、jieba 支路，索引侧不动。**组合顺序（逐字，即 `_jieba_query_zh` 的实现形态）**：

```python
JIEBA_SINGLE_NOISE = frozenset("为 从 他 以 们 你 其 她 它 对 我 把 是 给 被 让 跟 这 那".split())  # 19 个单字符
_PURE_SYMBOL = re.compile(r"^[\W_]+$")  # 每个字符都是 \W 或 _

def filter_jieba_query_noise(tokens):          # R1 + R2
    return [t for t in tokens if not _PURE_SYMBOL.match(t) and not (len(t) == 1 and t in JIEBA_SINGLE_NOISE)]

def _jieba_query_zh(text):
    raw = list(b4a_tok.query_tokens(text))    # 现状的起点：jieba 词 + 疑问词/英文停用词过滤 + stemming + 小写
    out = filter_zh_stopwords(filter_jieba_query_noise(raw))   # R1+R2 → ZH 停用词（保留 LEDGER_ZH_STOPWORDS 开关与内层兜底）
    if out or not raw:                         # R3 外层兜底：仅当 raw 非空而结果为空
        return out
    non_symbol = [t for t in raw if not _PURE_SYMBOL.match(t)]
    return [max(non_symbol, key=len)] if non_symbol else [max(raw, key=len)]
```

- **R1 丢纯符号 token**：token 每个字符都满足 `\W` 或 `_`（`re.match(r"^[\W_]+$", tok)`）即丢。
  结构化判定，不写标点黑名单。覆盖 `，。？、；：""''（）【】…！—` 及拉丁串被 jieba 切出的 `/` `-`。
- **R2 丢闭类单字虚词**：`len(tok)==1 and tok in JIEBA_SINGLE_NOISE`，集合**逐字**为 19 个单字符（上面那行）。
  （`一 个 嗯` 实测中性——§3.4——故不入集；`的 地 得 了 吗 呢 吧 啊 呀 哦 嘛 啦 呗 之 于 在 和 与 而 且 并 就 都 也 还 又
  再 才 很 太` 已由 `ZH_STOPWORDS` 剔除，也不入集。）
  **禁入清单（不得混入集合，G1 断言交集为空）**：`不 没 无 别 未`（否定带极性）、`和 及 或`（连词带信号）、
  `会 用 问 先 做 有`（内容字）、`上 下 内 外 多 少 高 低 各 本 该 每 等`（方位/数量/指示量词）、`一 个`（量词）。
  集合内**不得出现长度 ≠ 1 的元素**（G1 断言）。
- **R3 永不把非空查询清空**（两层）：内层是 `filter_zh_stopwords` 既有兜底（全被停用词剔掉时保留最长者，
  不动它）；外层是本节的 `if out or not raw: return out` —— 当 R1/R2 把 `raw` 全删干净（`raw` 非空）时，
  回退取 `raw` 中最长的非符号 token（并列取第一个），若 `raw` 全是纯符号则取 `max(raw, key=len)`。
  实测（`cqn_v3_tokens.py`）：
  - `"是的吗？"`：raw `['是','的','吗','？']` → R1/R2 `['的','吗']` → 内层兜底 `['的']`（外层不触发）；
  - `"？，。"`：raw `['？','，','。']` → R1 `[]` → 内层 `[]` → 外层兜底 `['？']`；
  - `LEDGER_ZH_STOPWORDS=0` 时 `"是的吗？"` → `['的','吗']`（非空，R1/R2 仍生效）、`"？，。"` → `['？']`。
- **R4 不做 df/N 阈值**：不按 `df/N` 删词、不降权、不做 tie-break。理由：
  1. BM25 的 idf 已经自动降权高频词；本次泄漏是候选**覆盖**问题不是权重问题，lexicon 规则足够。
  2. 高 df 不等于低区分度：本语料 `训练` 5.0%、`第一` 5.6%、`不是` 12.1%，10% 阈值会打到真信号词。
  3. 阈值需按语料标定（本语料 5008 行 vs zh bench 127 轮），属评分变更，超出小分支范围。
  若 R1–R3 之后 `empty` 仍不达标，df 阈值作为**下一份合同**单独做，带自己的 bench。

## 3. 实测依据（供 dev 对照、verifier 复核）

复现脚本在 `C:\Users\diphda\AppData\Local\hermes\profiles\designer\cache\scratch\`：
`qfilter_ablate.py`（消融）、`qfilter_confirm.py`（定稿集合复测）、`df_probe.py`（词 df）、
`cqn_v3_tokens.py`（词表/兜底/实体切分）。bench 不在本仓库：`sys.path` 加
`D:\hermes-workspace\_references\brain4agent-2026-12-23\Brain4Agent-main\src` + 插件 `vendor` 的 jieba。

### 3.1 泄漏词 df（0903Z arm_b 副本，5008 行，vocab 98,381）
| 查询 | jieba 查询词（现状） | df/N |
|---|---|---|
| a78b… | `，` | 1501 (30.0%) |
| | `是` | 1100 (22.0%) |
| | `？`×2 | 138 (2.8%) |
| 9ce8… | `把` | 988 (19.7%) |
| | `你` | 728 (14.5%) |
| | `有` | 685 (13.7%) |
| | `它` | 626 (12.5%) |

过滤后词表（R1+R2 定稿集合，实测）：
- a78b：`[那根, 因是, 我们, 造成, 还是, 爱马仕, 本来, 这样]`（raw 15 → 8）
- 9ce8：`[第一组, 有, 训练, 是不是, 全全, 关掉]`（raw 14 → 6；`第一组` df=7 是金标词，保留）
- obs `query_terms` 记的是**去重后**词数：a78b 11→8、9ce8 **10→6**（9ce8 现状 raw 里 `？` 重复两次，去重后 10）。

### 3.2 上游 zh bench（`bench/zh/zh_eval.json`，40 answerable / 127 轮，index=both_tokens，k1=1.5 b=0.75）

| 变体 | hit@1 | hit@5 | MRR |
|---|---|---|---|
| 上游裸 jieba_tokens（v1 误当基线） | 37/40 0.9250 | 0.9750 | 0.9458 |
| **ledger 现状 = query_tokens + ZH 过滤** | **38/40 0.9633** | 40/40 | **0.9633** |
| ＋合同 R1+R2（定稿 19 字符集合） | 37/40 0.9479 | 40/40 | 0.9479 |
| content（丢全部单字，D-019） | 36/40 0.9000 | 0.9500 | 0.9231 |
| bigram | 37/40 0.9250 | 0.9750 | 0.9458 |

**诚实结论**：定稿过滤在 zh bench 上相对 ledger 现状 hit@1 **−1 题**（zh037 1→3）、MRR −0.0154、
hit@5 持平。归因（§3.4 消融）：掉的那题**由去标点引起**（去标点把被 `？`/`，` 隔开的 token 变相邻，
phrase bonus 的 pair 变了）；**单字集合本身中性**（punct only 36/40 → 加任意单字集合都回到 37/40）。
bench 只有 40 题、1 题 = 0.025、127 轮无会话去重：1 题差在噪声内，且**不能**判 RED-2。

### 3.3 0903Z 语料模拟（indicative，非最终判据）
单索引（arm_b 副本 5008 行）+ ledger 评分参数 + top-10 + 同会话累计去重，40 query 顺序跑：
| 变体 | empty/40 | 新鲜注入/400 |
|---|---|---|
| 现状（ledger jieba 词） | 1 | 186 |
| 只丢标点 | 2 | 214 |
| **定稿 19 字符集合** | **0** | **233** |

两条 RED-2 query 的新鲜候选：a78b **1→4**、9ce8 **0→3**。

### 3.4 消融（同一 bench 索引 + 同一语料索引，只换 query_fn）
| 集合 | bench hit@1 | bench MRR | sim empty | sim fresh |
|---|---|---|---|---|
| 现状 | 38/40 | 0.9633 | 1 | 186 |
| 只丢标点 | 36/40 | 0.9354 | 2 | 214 |
| 标点 + {是} | 37/40 | 0.9479 | 1 | 220 |
| 标点 + {是,把,你,它} | 37/40 | 0.9479 | 0 | 234 |
| 标点 + 16 字闭类 | 37/40 | 0.9479 | 0 | 233 |
| **标点 + 19 字（定稿）** | 37/40 | 0.9479 | 0 | 233 |
| 标点 + 22 字（含 一/个/嗯） | 37/40 | 0.9479 | 0 | 232 |

逐题 rank 变化（相对现状）：所有含「去标点」的变体只有两题动——`zh001` 5→4、`zh037` 1→3。
即 **−1 题来自去标点，与单字集合选择无关**；单字集合 4→22 个 bench 完全不动，sim 的 empty
只被 `{是,把,你,它}` 这一个子集从 1 打到 0。

### 3.5 实体/兜底实测（G1 断言的依据，`cqn_v3_tokens.py`）
| 输入 | raw（query_tokens） | R1+R2 | 终值 |
|---|---|---|---|
| `HTTP/1.1 超时` | `['http','/','1.1','超时']` | `['http','1.1','超时']` | `['http','1.1','超时']` |
| `Content-Type 请求头` | `['content','-','type','请求','头']` | `['content','type','请求','头']` | `['content','type','请求','头']` |
| `是的吗？` | `['是','的','吗','？']` | `['的','吗']` | `['的']`（内层兜底） |
| `？，。` | `['？','，','。']` | `[]` | `['？']`（外层兜底） |

**jieba 实测切分原因**：`query_tokens` 走 `jieba.lcut` + `.lower()` + `stem_term`，拉丁串被切成
`http`/`/`/`1.1` 与 `content`/`-`/`type`（**小写**），所以 G1 只能断言**片段**（`http`、`1.1`、`content`、`type`），
不得断言整串单 token、也不得为迎合断言去改 jieba 切分。

## 4. 验收门（全部在分支 commit 上，写死 sha）

**G1 TDD 单元（RED 先写，必须红在现状 dev 上）**
- R1 纯符号：`jieba_query_tokens("第一组有在训练吗？")` 不含任何 `^[\W_]+$` token（现状红）。
- R2 闭类单字：`jieba_query_tokens("那根因是什么呢？是我们造成的，还是爱马仕本来就这样？")`
  里没有 `是/把/你/它`（现状红）；同时 `不/有/会/做/先` 必须保留（反向用例）。
- 金标词不误伤：`9ce8` 查询结果含 `第一组` 与 `训练`。
- **实体正向（片段形式，小写）**：`"HTTP/1.1 超时"` 结果含 `http`、`1.1`、不含 `/`；
  `"Content-Type 请求头"` 结果含 `content`、`type`、不含 `-`（现状红：现状含 `/` 与 `-`）。
- R3 两层兜底：`"是的吗？"` → 恰好 1 个非符号 token（`['的']`）；`"？，。"` → 恰好 1 个 token（`['？']`）；
  `LEDGER_ZH_STOPWORDS=0` 时 R1/R2 仍生效且不为空。
- golden（字节不变）：`_bigram_query_zh` 对固定 5 条中文 query 的输出、`both_tokens` 对固定 3 条文本的输出
  （哨兵：修前即绿，报告注明）。
- 集合守卫：`len(JIEBA_SINGLE_NOISE)==19`、每个成员 `len==1`、与**完整禁入清单**
  `{不,没,无,别,未,和,及,或,会,用,问,先,做,有,上,下,内,外,多,少,高,低,各,本,该,每,等,一,个}` 交集为空；
  `filter_jieba_query_noise` 直接用例（纯符号串、混合串、空串 → `[]`）。

**G2 上游 bench 回归门**
- 现状 = 38/40、MRR 0.9633。合同 ≥ 现状 − 1 题：**hit@1 ≥ 37/40，MRR ≥ 0.9433（0.9633−0.02），hit@5 ≥ 40/40**。
  实测定稿 37/40 + 0.9479 → 通过（hit@1 贴门线，须注明）。
- 报告必写两张表（§3.2 现状行 + 合同行）与逐题 diff（zh001 5→4、zh037 1→3），注明 40 题、1 题=0.025、**不能**判 RED-2。

**G3 OPS-CMP 真跑（判 RED-2 是否治好的唯一判据）**
新 `run-<ts>`、全新私有副本（pre-run sha `b6e1a15d…`）、原 `queries.json`（sha `33728325…`）、同脚本同解释器；
A = inproc+bigram（`main@2f7b2bf`），B = service+jieba+本合同（分支树，run 内私有临时 service/端口/副本，
不得连 18765 正式 service 或写 live DB）。硬门：
- 稳态 `outcome=empty`：B == A == **0/200**；
- 每轮新鲜注入：B ≥ 0.95 × A（A r0 = 228 → B ≥ 216.6）；
- 两条 RED-2 hash（`a78b14d7aa46bd8c`、`9ce86cd94767463b`）各自 `count ≥ 1` 且**轮内新鲜**（非本会话已注入重复）。
  **v3 修订（2026 裁决，见 §7）**：原 v1/v2 的「注入项不是 `[Discussion: …] You are @…` 样板」字面项**撤销**——
  实测 A 臂对 a78b 的 4 个注入项同样全是样板（本轮与 0903Z 皆如此），属合同 §5 存量污染；改为
  「两臂同类即接受，样板占稳态 top_ids 比例记 INFO 不设门」（本轮 B 52.4%，A 同量级）。
- obs `query_terms`（去重）：a78b 11→8、9ce8 10→6；
- 延迟：单向回归守卫，比较对象 = 未加本过滤的 `service+jieba`（B-ship），细则 §4.1；
  正式对比里 B 相对 A 慢多少照实报，不设硬阈值、不否决；对外正式报告只放 A vs B 一组，B-ship 单列守卫小节。
- 会议样板占候选槽比例只记录不设门（存量，35%→41% 两侧都高，本修复不负责）。

### 4.1 延迟回归守卫
- **参照臂 = B-ship**：同冻结快照（`snapshot-20270101T085344Z`）、同 `queries.json`（sha `33728325…`）、
  **未加本过滤的 `service+jieba`** 稳态 `duration_ms`；来源 ① 本轮 OPS-FIX 部署后、加过滤前那一轮 B 臂，
  ② 否则 dev 在同一 harness 多跑一个 `B-ship` 参照臂（同快照/同 queries/同轮数/同副本类型，代码不含本过滤）。
  **禁止**用 0903Z 预览的 586.6ms（3s socket 截断缺陷下测的）。
- **区间判定**：每臂取 5 个 round 的 per-round `duration_ms` p50；参照臂 `m=median`、`s=max−min`；
  判 FAIL **仅当** `median(过滤后 5 个 p50) > m + max(0.05·m, s)`。
- 单向守卫（只查「不许变慢」），不是上线否决门；B vs A 的差值如实上报，不设硬阈值。

**G4 既有 gate 全绿**：`pytest tests -q`、`tools/release_gate.py`、完整 `tools/b7_golden_gate.py`；
obs 口径不变（`tokenizer_branch='jieba'`、非短路 `impl='rust'`、无 `fallback-*`）。

## 5. 明确不做（本轮不出）

- 不治「会议样板记忆污染候选」（存量，两臂 35%/41% 且 A 臂对 a78b 同样全样板）：另开 issue。
- 不调 BM25 参数、不引入 df/idf 门、不改索引侧词表、不改 bigram 支路、不加 `META_WORDS`/样板过滤。
- 不动 OPS-FIX 已冻结的 `538f324` 及其合并提交 `2f7b2bf`。

## 6. 变更记录

- **v3**（本条）：
  1. §2 R2 禁入清单写全并逐字化（否定/连词/内容字/方位数量词/量词），G1 集合守卫断言改用完整禁入清单；
     §1 把改动形态写成「`_jieba_query_zh` 改显式组合函数」。
  2. §2 新增「组合顺序」代码块与 R3 两层兜底（raw→R1/R2→`filter_zh_stopwords`→外层非空 raw 兜底），
     并附 §3.5 四种输入的实测结果（`是的吗？`→`['的']`、`？，。`→`['？']`、`ZH=0` 行为）。
  3. §3.5 / §4 G1 实体断言改为实测**片段**形式（`http`/`1.1`/`content`/`type`、小写），附 jieba 切分原因
     （`query_tokens` 走 `jieba.lcut` + `.lower()` + `stem_term`）；新增「已参考 grepgraph_evo，不采纳其
     484 词表 / `len<2` 全删 / BM25 cap 公式」声明。
  4. §4 G3 撤销 a78b「非样板注入」字面门、改为「count≥1 且轮内新鲜、两臂同类即接受、样板比例记 INFO」（§7 裁决）。
  5. §3.1 / §4 G3 更正 obs `query_terms` 口径：9ce8 **10→6**（去重后；v1/v2 误写 11→6）。
- **v2**：R2 集合逐字化为 19 单字符（删掉 v1 的二字词死项 `一个`）；G3 延迟守卫改「B-ship 参照 + 区间判定」；
  §3.2 更正现状基线行；新增 §3.4 消融。
- **v1**：初稿。

## 7. 裁决记录

- **2027-01-01 / a78b 样板注入**：dev 报 a78b `count=4` 但 4 项全是 `[Discussion: …] You are @…` 样板；
  设计师核：A 臂（inproc+bigram）对 a78b 的 4 个注入项**同样全是样板**（本轮与 0903Z 皆如此），
  RED-2 的病灶（候选被 dedupe 吃光→count=0）已治（0→4、每轮 4 条且轮内新鲜），剩余样板是 §5 存量污染。
  **裁定**：接受「count≥1 且轮内新鲜」，样板比例记 INFO；不开新 scope（白名单禁止 `META_WORDS`/样板过滤），
  另开 issue 跟踪样板污染。原「非样板注入」字面门作废（G3 已改）。
