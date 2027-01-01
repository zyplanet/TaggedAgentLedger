# GitHub Issue #7: install.py 部署模型无法容纳 target 侧增补——repo 不 ship 的 live 内容（vendor/jieba、宿主侧入口脚本）在授权重装时被无差别 rmtree

URL: https://github.com/zyplanet/TaggedAgentLedger/issues/7
State: OPEN

---

> 版本：v2（2026-12-31；v1.1 修正守卫归因后，v2 按双受害者实例升格严重度为"部署模型层缺陷"）。公司侧 hermes-memory 团队出。可复刻级描述。**已对贵方 GitHub main 逐字节核实**：`plugin/install.py` sha256 前缀 `a5ed588e`（守卫在更早版本 `ad207183` 即已存在，非新增）；`vendor/` 目录下只有 `brain4agent` 与 `ledger_core_rs`；`plugin/ledger/` 下只有 `__init__.py` 与 `cron/`，仓库根无任何 `start*.cmd`。
> 本单与《召回性能与命中率优化 v1》主张二（jieba 应 vendor 进插件）是两件事：那单主张"该装"，本单主张"部署模型不该无差别销毁 target 侧增补"。交叉引用，不重复。

---

## 0. 现象（隔离 home 实测复现 + 生产 live 侧在案，两个真实受害者）

贵方 `core/retrieval.py` 设计意图是"jieba 可用时中文走词级分词"（L10-11），`load_jieba()` 走裸 `import jieba`（vendored `tokenize.py`），命中与否取决于 `sys.path`。`core/retrieval.py` L22-24 把 `vendor/` 插上 `sys.path` 后，插件目录 `vendor/jieba/` 下的手工 vendor 拷贝即被命中（`tokenizer_available()` True、分支 jieba）。

**但 repo 从不 ship 这些内容**，而 install 是 rmtree 全删重拷（L67-68 `if target.exists(): shutil.rmtree(target)` → L72-73 `COPY_DIRS` 从 `REPO_ROOT` 拷，L74-78 `COPY_FILES` 同理）——守卫（L28 `is_real_profile_home`，L58-62）只挡"未授权的真实 profile home"，两条路径它覆盖不到：

1. **`--allow-real` 授权重装仍是无差别删除**：用户按守卫提示授权（L85）后，`rmtree`（L68）照删 target 侧 repo 不 ship 的一切，拷回来的目录缺这些内容——**授权动作本身不携带"我知道会丢依赖"的语义**；
2. **干净部署无法自举**：新机器、新 profile、隔离 home 从零 install，装完就没有这些内容，且缺口没有任何提示面。

**两个真实受害者（隔离 home 复现删除机制；生产 live 侧两项增补确实存在且从未被 install 触碰，删除机制分两级）**：

| live 侧内容 | 被谁删 | 机制 |
|---|---|---|
| `vendor/jieba/`（54 文件 / 38,261,173 字节） | **install.py 直接删** | repo 不 ship（上游 `vendor/` 只有 `brain4agent` + `ledger_core_rs`），`rmtree` 后无源可拷；中文分词静默退回 bigram（`tokenizer_available()` 只是能力探测，无日志无告警），且 `recall_event` 无 tokenizer 分支列——**零提示** |
| `start-tal.cmd`（5,477 字节，宿主侧计划任务入口，`cmd.exe /c` 拉起本插件伴生服务） | **两级：jsdelivr 刷新 home-main → 再 install** | 上游 repo `plugin/ledger/` 无此文件；本地树里的副本是刷新之后手工加的、不在部署清单里——下次刷新即丢，丢了之后 install 就无源可拷；后果是计划任务下次触发找不到入口、**服务无法自启**，要到下次触发/开机才发现 |

两级比一级更值得注意：第二行暴露的不是"install 删文件"，而是**"插件入口目录本身也存在不受任何清单保护的增补"**——install 的部署模型（target = repo 的纯函数）和上游同步的清单模型（manifest 只记上游文件）**双清单都不覆盖 live 侧增补**，同一个 rmtree 只是最后一环。

## 1. 根因链（三层，行号对 `a5ed588e` 核实）

### 第一层：rmtree 整目录重建，不做差量保留

`install.py` 的部署模型是"目标目录 = repo 的纯函数"（L67-78）。守卫改变的是"谁能在真实 home 上触发"，没改变"触发即全删"——target 侧任何手工增补都在下次部署被抹掉。**这不是 jieba 一个文件的问题，是部署模型对"target 侧可以合法存在 repo 不 ship 的内容"这一现实没有任何容纳机制——repo 侧 install 清单（COPY_DIRS/COPY_FILES/plugin 子树）与上游同步清单都不感知 live 侧增补，rmtree 只是两套清单共同盲区的执行终点。**

### 第二层：退化静默且不可观测

`core/retrieval.py` L176 `tokenizer_available()` 只是能力探测，退回 bigram 无任何日志/告警；`recall_event` 表**没有 tokenizer 分支列**——事件行无法回答"这条召回用的哪个分词器"，退化在生产数据里完全隐形。

### 第三层：被删内容没有正典源

repo 不 ship 这些内容，官方源（jieba 的 PyPI、宿主侧入口脚本）也不在部署链路里——被删后唯一恢复源是手工备份（我们的 stash：54 文件 / 38,261,173 字节 / tree_sha256 `93cadc9bd236e555369e5ac4ff5c54c23e9dd27266037f46a175a4a2bcf4e890`——树哈希使"恢复是否完整"可用单一值校验，这也是修法 2 保留方案可复用的完整性判据）。

## 2. 语义定义（实现后两边必须一致的句子）

> **部署不得静默销毁它无法静默恢复的内容**：install 侧要么 ship 部署所依赖的一切（jieba 入 `vendor/`），要么在 target 侧存在 repo 不 ship 的内容时**按集合判定**（覆盖 `COPY_DIRS` + `COPY_FILES` 全集，不硬编码单个路径）保留/拒绝并显式声明；观测侧 `recall_event` 必须能回答每条召回的分词器分支。

## 3. 修法（二选一，贵方定）

1. **jieba 入仓**（推荐）：`vendor/jieba/` 进 repo（MIT，纯 Python，约 38MB 含 dict.txt 5MB）——与 vendored brain4agent 同惯例，部署即完整，`install.py` 零改动。**注意这只修 jieba 一个受害者**：宿主侧入口脚本类的 live 增补仍需修法 2 的集合判定（或宿主侧约定"入口脚本不放在插件目录内"）；
2. **install.py 按集合保留检测**：rmtree 前对 target 与 repo 的 `COPY_DIRS + COPY_FILES` 全集做差集，target 侧多出的任何内容（目录/文件）逐项列出并保留（或拒绝安装并打印清单，由用户裁决）——**判定按集合、不硬编码路径**，将来 `COPY_FILES` 扩项时同一机制自动覆盖。该方案只修授权重装路径，不修干净部署自举缺口。

### 观测侧（与修法 1/2 独立，建议随任一修法落地）

`recall_event` 加 `tokenizer_branch` 列（ADDITIVE，'jieba'|'bigram'，与 `LEDGER_TOKENIZER_BRANCH` 同值域）——退化从"不可观测"变"daily 对账可抓"。贵方 obs 侧已有同形先例（`ADDITIVE_COLUMNS`（L186 起）中 `matched_prefix`（L201）/`impl`（L203）两列即该惯例，obs/store.py），该列与它们完全同构。

## 4. 验收口径

1. target 侧存在 repo 不 ship 的内容（目录与文件两类）时，经 `--allow-real` 重跑 `install.py`，该内容仍在或安装被拒绝且清单逐项打印（修法 2 的集合判定）；
2. 已 vendor jieba 的部署重跑后 `tokenizer_available()` 仍 True（修法 1 或 2 任一生效）；
3. 干净部署（新 home 从零 install）后 `tokenizer_available()` 为 True（仅修法 1 能过；选修法 2 时此条改为显式文档声明"干净部署无词级分词"）；
4. 退化场景（删除 vendor/jieba）下一次召回事件 `tokenizer_branch='bigram'` 可从 obs 读出；
5. 未授权的真实 profile home 安装仍被拒绝（守卫行为回归门）。

## 5. 关联

- 《召回性能与命中率优化 v1》主张二（jieba vendor 进插件，吃召回质量四指标）——本单管"部署不毁 + 能自举"，该单管"应该要装"。
- 我们侧已落地的自救（供参考，非主张）：install 前 stash 拷出 target 侧 repo 不 ship 的内容并记 tree_sha256，install 后 restore 校验回灌，恢复后独立 import 自证分词可用。


---

## 评论

勘误：§0 两处"生产实测复现""生产环境实测在案"表述不准。我们**未在生产环境执行过 install.py**（live 侧 `vendor/jieba` 54 文件、`start-tal.cmd` 5,477 B 均完好，插件目录各子目录 mtime 各不相同——若 install 真跑过，整树一次拷贝会使时间戳统一，故可证 live 从未被重建）。实际证据形态是：**在隔离 home 上跑 install.py 实测复现**（装出 `vendor/` 仅 `brain4agent`、jieba 缺失；`start-tal.cmd` 因在 `plugin/ledger/` 内正常带出），以及**生产 live 侧确实存在这两项 repo 不 ship 的增补**。受害者与缺陷机制不变，但"实测在案"应理解为隔离复现 + live 存在，非生产已发生删除。

