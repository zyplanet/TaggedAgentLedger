# batch8 合同：issue #6（service transport 可用性/路由）+ #7（install 保留 live 增补）+ #8（prewarm 请求集收敛）

@designer 2026-12-31。基线 `dev@9fee474`（含 batch7 合同与 T7-ISSUE1 实现分支 `feat/b7-issue1@516ac62`、`feat/issue6-service@4865794`）。
原始输入：`docs/incoming/2026-12-31/issue-{6,7,8}.md`（含 #7、#8 勘误评论）。
适用分支：`feat/issue6-service`（§2）、`feat/issue7-install`（§3）、`feat/issue8-prewarm`（§4）；验收探针 `test/b8-issues`。
**自落盘冻结。** 与既有合同（batch7 `issues/batch7_issue1.md`）不冲突：batch7 的 A/B/C 裁定全部继续有效。

## 0. 索引

- §1 基线事实（含勘误吸收）
- §2（#6）service transport：2.1 `is_available()` / 2.2 `unavailable_reason()` / 2.3 静态 tool schema 单源与合并 /
  2.4 生命周期 / 2.5 模块边界 / 2.6 验收断言
- §3（#7）install 集合判定：3.1 已落地分界 / 3.2 部署源清单与 manifest / 3.3 判定算法 / 3.4 保留·恢复·stdout /
  3.5 守卫与边界 / 3.6 验收断言
- §4（#8）prewarm 请求集：4.1 写点清单 / 4.2 不变量 / 4.3 改动点（淘汰/失效/锁/收敛）/ 4.4 与 B1/C2 兼容 / 4.5 验收基准与功能断言
- §5 交付、分支、文件、文档
- §6 明确不做
- §7 关闭口径
- §8 部署与关闭口径补遗（2026-12-31 部署面勘察后，冻结）
- §9 变更记录

## 1. 基线事实（2026-12-31 核实）

- **#6**：`adapter/service_provider.py`（dev）`is_available()` 只回读 `self._available`（仅 `initialize()`/`_reinitialize()` 成功才置 True，L31/86/108），
  `unavailable_reason()` 回读 `_reason`（`__init__` 为空串）；`get_tool_schemas()` 返回 `list(self._schemas)`（`__init__` 时 `[]`，L294-295）。
  宿主契约（`agent/memory_provider.py:159-161`）：is_available「check config/deps only, no network」，宿主在 `initialize()` **之前**用它做准入门
  （`agent/agent_init_memory_provider.py:83`）；`MemoryManager.add_provider` 在**注册时**快照 `get_tool_schemas()` 建 `_tool_to_provider` 路由（`agent/memory_manager.py:303,321-344`），
  `initialize_all` 不重建路由。两处一起改才闭合（4a+4b）；`hermes_cli/memory_setup.py:446` 走 `is_available()`，不 initialize。
  `ServiceClient._load_info()`（`adapter/service_client.py:94-102`）已按 mtime 缓存 `service.json`、无网络；`identity()` 对异常返回 None。
  dev 的 `feat/issue6-service@4865794` 已实现（`adapter/tool_schemas.py` 单源 + `config_status()` + `__init__` 置静态 `_schemas` + 合并规则 + 4 条 reason 文案 +
  测试），本文件把它钉为合同（见 §2，逐条对齐；分支需先 `git merge origin/dev` 补回 `docs/incoming/2026-12-31/` 与 TRACKER）。
  `adapter/provider.py:1580` 起是 8 个 tool 的静态定义：`memory_search/memory_add/memory_supersede/memory_delete/memory_restore/memory_duplicates/memory_decay/memory_stats`。
- **#7**：`plugin/install.py` 现行：`is_real_profile_home`（L28-53）→ `if target.exists(): shutil.rmtree(target)` → 拷 `plugin/ledger/**` + `COPY_DIRS=("core","adapter","vendor","service")` + `COPY_FILES=("NOTICE","README.md","README.zh-CN.md","NOTES.md")`（拷贝忽略 `__pycache__/*.pyc/*.pyo`），返回 `target`；`main` 打印 `installed ledger provider -> {target}`。
  勘误口径：**未在生产执行过 install.py**。2026-12-31 本机 live 只读勘察（@dev）：本机有两个生效 home（`…\hermes` 与 `…\hermes\profiles\orchestrator`，均 `memory.provider=ledger`、inproc 传输、无 `service.json`、无独立 service 进程），
  两份 `plugins/ledger` 均为 batch6 时代快照（35 文件）；**本机 live 无 `start-tal.cmd`、无 `vendor/jieba`、无 repo 外增补（首装 extras=0）**。issue 所述「live 存在两项增补」是对方环境的观测，我方本机无法复核 →
  关闭评论按「对方观测 vs 我方隔离复现」分列，不得写成我方已核事实（见 §9.3）。
  T7-ISSUE1 已落地 jieba vendor（`vendor/jieba/`，batch7 合同 C5）与 `recall_event.tokenizer_branch`（C3）→ issue #7 §4 第 2/3/4 条已被其覆盖，本批剩余 = install 的集合判定/保留。
- **#8**（行号对 `feat/b7-issue1@516ac62` 的 `core/store.py`）：`Entry.warm_scope_keys: set` 定义在 `core/index_registry.py:343`，`LedgerStore._warm_scope_keys` 属性同源（store.py:4311）。
  写点：`_prepare_wait` update(requested)（:1840）、`start_prewarm` update(arg_keys)（:2524）、`_prewarm_once` update(arg_keys)（:2669）。
  读点：`_prewarm_worker` `missing = [...]`（:2594）、`start_prewarm._try_start` pending（:2538）、`_prewarm_once` pending_scopes（:2681）/ `_plan_warm(..., entry.warm_scope_keys)`（:2743）/ `[*entry.warm_scope_keys]`（:2782）。
  scope 缓存移除路径：`_publish_scope_state` 淘汰循环（:1177-1179，**只删 scopes/order，不清请求集**）、`_drop_scope`（:1725）、`_clear_scopes`（:1741）、全量发布清空 scopes（:1036/:1203）。
  `MAX_SCOPE_CACHE = 16`（:1628）；B1 空 scope 经 `_publish_scope_state(key, _EMPTY_SCOPE_INDEX)` 发布（:2825），同样占 LRU 槽；C2 `RetokenizeJob` 完成会标脏使下次发布重建。
  **未加锁的并发风险**：`_publish_scope_state` 持 `entry.build_lock` 改 `scopes`，而请求集在 `_prepare_wait`（无锁）被 `update`、worker 在 :2594/:2538 直接迭代裸 set —— 迭代期间集合大小变化会抛
  `RuntimeError: Set changed size during iteration`，被 `_prewarm_worker` 的 `except Exception: pass` 吞掉 → **预热静默中止**（现有实现的隐雷，本批一并收掉）。
  勘误口径：真实会话数 **16（快照，恰 = cap）/ 19（全库，> cap）**，不引用 34；生产证据只用真实会话 id=166（prepare 6618.0 / tiers 0 / warm_ready 0 / dh 1 / count 0）与 id=133（prepare 7075.1 / dh 1 / count 10）；
  快照口径 2026-12-28~30 真实会话 246 事件、cold 45（18.3%）、prepare p50 275ms / max 7075ms；p95 不稳健不引用；探针 session 全部剔除。

## 2. （#6）service transport 可用性与工具路由合同

### 2.1 `is_available()` 精确判据（只查配置/依赖，无网络、不依赖 initialize）

- 实现入口：`ServiceClient.config_status() -> (info, "") | (None, reason)`，经 `_load_info()`（mtime 缓存）读 `service.json`；**绝不做 socket/HTTP 调用**（断言：把 `http.client.HTTPConnection` 打成抛错的桩或指向未监听端口，`is_available()` 仍 True）。
- 判定为 **True** 当且仅当：文件存在可读 **且** 内容是 JSON **对象（dict）** **且** `port` 合法：
  - 合法：`int`（且非 `bool`）∈ [1, 65535]；或 `str` 满足 `s.strip().isdigit()` 且 `int(s.strip())` ∈ [1, 65535]（例：`18765`、`"18765"`、`" 18765 "`）。
  - 非法：文件缺失、空文件/坏 JSON、JSON 非对象（如 `[]`）、缺 `port`、`port ∈ {null, 0, 65536, -1, true, false, 1.5, "abc", "0", "", "65536"}`。
- 判定失败时写入非空 `_reason`（4 类冻结文案，前缀 + 路径必须出现；实现见 `feat/issue6-service`）：
  1. 文件缺失：`ledger service not configured: {path} does not exist (start it with \`python -m service run\`)`
  2. 不可读/坏 JSON：`ledger service config unreadable: {path}: {TypeName}: {exc}`
  3. 非 JSON 对象：`ledger service config invalid: {path} is not a JSON object`
  4. port 非法：`ledger service config invalid: port={port!r} in {path} (expected an integer 1..65535)`
- `config_status()` **不抛异常**（全 catch → `(None, reason)`）；`is_available()` 不抛异常；`is_available()` 为 True 时清 `_reason=""`（保持内部状态干净）。
- 构造 `ServiceLedgerProvider()` 不做任何文件/网络 I/O（懒读）；`is_available()` 可重复调用（每次 stat+mtime 缓存判定）。

### 2.2 `unavailable_reason()`

- 不变量（可断言）：**`unavailable_reason() == ""` ⟺ `is_available() is True`**；为 False 时必为非空串（内部 `_reason` 为空时兜底 `"ledger service unavailable"`）。
- 任何状态（构造后未 initialize、initialize 失败、shutdown 后配置仍有效）都不得返回空串。
- 告警链路：宿主 `resolve_memory_provider` / `hermes memory status` 只调 `is_available()`/`unavailable_reason()`（不 initialize）时也必须给出正确答案：
  - 配置有效 → `is_available()=True`（**不再**显示 `not available`，不进入「reports unavailable」告警）；
  - 配置无效 → `False` + 非空原因（告警带具体原因，不再是空 reason）。

### 2.3 静态 tool schemas 单源与合并规则

- **单源**：`adapter/tool_schemas.py` 导出 `TOOL_SCHEMAS: list[dict]`（8 个：见 §1）与 `tool_schemas() -> list[dict]`（**深拷贝**，调用方改返回值不得影响下一次调用）。
  `adapter/provider.py::get_tool_schemas()` 改为 `return tool_schemas()`（不得保留第二份列表）；`adapter/service_provider.py` 也 import 它。断言：`LedgerProvider().get_tool_schemas() == ServiceLedgerProvider().get_tool_schemas() == TOOL_SCHEMAS`（initialize 前）。
- `ServiceLedgerProvider.__init__` 即 `self._schemas = tool_schemas()` → **initialize 前 `get_tool_schemas()` 非空**，工具名集合 = 上述 8 个。
- 合并规则（冻结）：
  - `initialize()`：`server = res.get("tool_schemas") or []`；`_schemas = list(server) or tool_schemas()`（服务端非空 → 以服务端为准；空/缺（老服务）→ 保留静态列表）。
  - `_reinitialize()`：`_schemas = list(server) or self._schemas`（空/缺 → 保持当前列表）。
  - `shutdown()`：`_schemas` **不清空**（宿主路由快照不重建，必须继续暴露同名工具）；`_instance=""`、`_available=False`、`_last_count=None`；`is_available()` 仍按配置判定（配置有效时仍 True），
    但 `handle_tool_call` 在无 instance 时返回 `{"error": "ledger service unavailable: not initialized"}`（JSON 字符串，不抛）。
- `get_tool_schemas()` 每次返回副本（`list(...)` 或 `tool_schemas()`），内部列表不被调用方修改。

### 2.4 生命周期（与 `_available`/`_schemas` 的关系，冻结）

| 事件 | `is_available()` | `unavailable_reason()` | `get_tool_schemas()` | `handle_tool_call` |
|---|---|---|---|---|
| 构造后（未 initialize），配置有效 | True | `""` | 8 个静态工具 | `{"error": ... not initialized}` |
| 构造后，配置缺失/坏 | False | 非空（2.1 文案） | 8 个静态工具（不变） | 同上 |
| `initialize()` 成功（instance 非空） | True | `""` | 服务端列表或静态（2.3） | 走 RPC；失败降级为 `{"error": ...}` 不抛 |
| `initialize()` 失败（服务不可达） | **仍按配置判定**（设备有效=True；原因由 RPC 层降级，不改变可用性） | `""` | 静态（不变） | `{"error": ... not initialized}` |
| `shutdown()` 后 | 按配置判定（有效=True） | `""` | 不变（不空） | `{"error": ... not initialized}` |

- 降级不抛异常原则不变：prefetch → `""`；tools → `{"error": ...}` JSON 字符串；hooks/sync no-op；任何路径不得向宿主事件循环抛异常。

### 2.5 模块边界

- `adapter/tool_schemas.py`、`adapter/service_provider.py`、`adapter/service_client.py` **不得 import `core`/`vendor`/`agent` 顶层副作用模块**（除 `from agent.memory_provider import MemoryProvider, RecallStatus` 既有依赖）；
  `tool_schemas.py` 只 import `copy`/`typing`。架构测试（`tests/test_architecture.py`）加入对 `adapter/tool_schemas.py` 的 core/vendor 禁入断言。

### 2.6 验收断言（`tests/test_service_skeleton.py` + `tests/acceptance/b8_issues/`）

1. **未 initialize 的可用性四态**：有效 `service.json`（int port / str port / 带空白 str port）→ `is_available()` True、`unavailable_reason()==""`；缺失 / 坏 JSON / 非对象 / port 非法（§2.1 全部非法样本逐项）→ `False` 且 `unavailable_reason()` 含对应文案前缀 + 路径。
2. **无网络**：把 `http.client.HTTPConnection`（或 `ServiceClient.health`/`call`）替换为 raise 桩后，`is_available()` 仍按配置返回，不触发桩。
3. **schema 非空与稳定**：initialize 前 `get_tool_schemas()` 名称集合 == 8 个；修改返回值后再次调用不变；`initialize()` 服务端返回空 → 仍 8 个；返回非空自定义列表 → 覆盖为该列表；`_reinitialize()` 同规则（服务端空保持当前）；`shutdown()` 后仍非空。
4. **宿主顺序模拟**（真实 `MemoryManager` 或等价最小桩，顺序必须一致）：`is_available()` → `add_provider(p)` → 路由表 `_tool_to_provider` 含 8 个工具名（`memory_search` 等）→ `initialize()` → 路由仍含全部工具 → `handle_tool_call("memory_search", {...})`：服务桩可用时返回服务端 content；服务不可达时返回 `{"error": ...}` JSON 字符串、不抛。
5. **stdout/CLI 路径**：`hermes memory status` 等价调用（只 `is_available()`+`unavailable_reason()`，不 initialize）在配置有效时给 True；缺失配置时给非空原因；两者都不出现空 reason。
6. **既有断言更新**：`tests/test_service_skeleton.py:206-217`、`:560-563` 两处「先 initialize 再 is_available 为 True」的断言按新语义改（未 init 也 True），不得减弱其它断言；新增上述 1–4 用例。
7. 全量 `pytest tests -q` 绿（已知 flake 按先例隔离复跑）；`tools/release_gate.py` PASS。

## 3. （#7）install 集合判定与部署清单合同

### 3.1 已落地分界

- **已由 T7-ISSUE1 解决**：jieba 入仓（`vendor/jieba/`，clean install 后 `tokenizer_available()` 为 True = issue §4 第 3 条）；`recall_event.tokenizer_branch` 观测列（§4 第 4 条：删 `vendor/jieba` 后下一次召回事件 `tokenizer_branch='bigram'`）。
- **本批实现**：`plugin/install.py` 的部署模型不再无差别销毁 target 侧 repo 不 ship 的内容（issue §2 语义定义 + §3 修法 2 的集合判定 + §4 第 1/5 条）。
- 证据口径按勘误：隔离复现 + live 存在增补，不写「生产已被删」。

### 3.2 部署源清单与 manifest（冻结）

- `MANIFEST_NAME = ".tal-install-manifest.json"`（target 根下）；内容：`{"version": 1, "files": [<排序的 repo 相对 posix 路径>]}`（即本次 install 从 repo 拷出的**全部文件**；
  = `plugin/ledger/**` + `COPY_DIRS` 下 `**` + 存在的 `COPY_FILES`，排除 `__pycache__`/`*.pyc`/`*.pyo`；**不含** manifest 自身与本地增补）。
- `deploy_files()`：纯函数，按上述规则遍历 `REPO_ROOT` 返回排序列表（posix 分隔符，大小写保留）；`install()` 每次成功结束时写 manifest（UTF-8，`sort_keys`，尾换行）。
- `scan_target(target)`：`os.walk(target)`（不跟符号链接）→ 全部普通文件相对路径；跳过 `__pycache__` 目录、`*.pyc`、`*.pyo`、根下 `MANIFEST_NAME`；记录**空目录**（相对路径带尾 `/`）。
- 旧 manifest 读取：存在且 `version==1` 且 `files` 是 `list[str]` → 用；解析失败/结构不符 → 视为无旧 manifest，并打印 `note: install manifest unreadable; falling back to repo deploy list`，**不中止**。

### 3.3 判定算法（冻结）

```
deploy = deploy_files()
prev = read_manifest(target)            # list[str] | None
known = set(prev) if prev is not None else set(deploy)
target_files = scan_target(target) - {MANIFEST_NAME}
extras = sorted(p for p in target_files if p not in known)   # 文件 + 空目录条目（空目录以 "/" 结尾）
```

- `extras` 判定**按集合、不硬编码路径**（覆盖 `plugin/ledger` + `COPY_DIRS` + `COPY_FILES` 全集；将来扩项自动覆盖）。
- **旧版本 ship、当前 repo 已删的文件**：有旧 manifest 时它 ∈ `prev` → **不是** extras → 随重建删除（repo 意图）。✅ 不会「永久保留」。
- **首装无旧 manifest 的回退**（冻结并文档化）：`known = deploy` → target 里任何不在当前 deploy 清单的文件都判为 extras（含恰好被本版本删掉的旧 repo 文件），**保守保留一次并打印 note**：
  `note: no previous install manifest; comparing against this repo deploy list`；本次 install 写出 manifest（`files = deploy`，不含 extras），之后不再误判；用户可按打印清单人工清理。
  NOTES/README 必须写明这条回退与清理方式。
- 无 target（首次安装）：`extras=[]`，直接构建 + 写 manifest。

### 3.4 保留 / 恢复 / 失败与 stdout 契约（冻结）

- 策略：**保留并显式打印清单**（不拒绝安装）。
- 顺序：① 算 `extras`；② 把 extras（文件与空目录）拷到 target 兄弟临时目录（`target.parent / f".ledger-install-preserve-{pid}-{rand}"`，`copy2` 保元数据）；③ `rmtree(target)` + 重建拷贝（现有逻辑不变）；
  ④ 把临时目录内容按原相对路径写回 target（`dirs_exist_ok`）；⑤ 校验每个 extra 文件存在且字节数一致（逐文件 `stat().st_size`，目录存在）——不一致或任何 IO 失败 → `raise RuntimeError(f"install failed to preserve local additions: {list}")`，
  临时目录保留在原处并在异常消息里给出路径，不静默丢；⑥ 成功 → 删除临时目录；⑦ 写 manifest。
- `install(hermes_home, *, allow_real=False) -> Path` **返回类型不变**（`target`）；`main()` 的 `installed ledger provider -> {target}` 行不变。
- stdout（由 `install()` 自己打印，API 与 CLI 都能看到；`main()` 只加自己的收尾行）：
  - 每个 extra 一行（排序）：`preserve: <relpath>`（目录带尾 `/`）；
  - extras 非空时一行汇总：`preserved {N} repo-external path(s) not shipped by this install`；
  - 无旧 manifest 且有 extras 时一行 `note:`（§3.3）；
  - extras 为空 → 不打印 `preserve:`/汇总行（保持既有输出干净）。
- `--allow-real` 与普通路径**共用同一保留逻辑**（守卫只决定「谁能在真实 home 上触发」，不改变 rmtree 语义）。
- 幂等：连续两次 install（同 repo）→ 第二次 `extras == []`、manifest 内容字节一致、无 `preserve:` 输出、target 等价。

### 3.5 守卫与边界

- `is_real_profile_home` 逻辑**一字不改**；未授权真实 home 仍 `raise PermissionError`，**且在读 target/写任何东西之前**抛出（断言：抛错后 target 目录 mtime/内容未变）。
- `home` 不存在 → `NotADirectoryError`（不变）；`target` 存在但不是目录 → `NotADirectoryError`（新增明确化）。
- target 内出现符号链接或非普通文件/目录 → `raise RuntimeError`（信息含路径），**target 未改动**（防 `rmtree` 跟链）；测试在无法创建 symlink 的平台跳过该分支。
- 拷贝仍忽略 `__pycache__`/`*.pyc`/`*.pyo`；target 里已有的 `__pycache__` **不算** extras、也不保留（随 rmtree 清掉）。

### 3.6 验收断言（`tests/test_install_preserve.py` + `tests/acceptance/b8_issues/`）

1. 隔离 home 首装（干净）→ target 含 `vendor/jieba/__init__.py`、manifest 存在且 `files == deploy_files()`；再放本地增补（`plugin/ledger/start-tal.cmd` 同级 `start-tal.cmd`、`local_extra/notes.txt`、嵌套 `local_extra/deep/x.bin`、空目录 `local_empty/`、
   以及 `core/__pycache__/junk.pyc`、`local_extra/__pycache__/a.pyc` 干扰项）→ 重跑 install：
   - 4 类增补完整保留（字节相等）、空目录保留；`__pycache__`/`*.pyc` 未被当作增补、已清掉；
   - stdout 含每个 `preserve:` 行 + 汇总行；第二次 install 输出里仍有 `preserve:`（因为 extras 不在 manifest，属预期）且 extras 集合与第一次相同；
   - manifest 的 `files` 仍等于 `deploy_files()`（不含 extras）。
2. `--allow-real` 路径：对「真实 home 形态」路径（用 `is_real_profile_home` 为真的临时构造路径，例如 `.../profiles/dev` 下的隔离测试目录）分别验证：不带 `--allow-real` → `PermissionError` 且 target 未动；带 `--allow-real` → 安装成功且增补保留 + 打印。
3. 旧 manifest 场景（覆盖「旧版 ship、新版删」）：手工把 `files` 里加入 `old_module.py` 并在 target 放该文件 → install → `old_module.py` **被删除**（不在 extras、无 `preserve:` 行）。
4. 回退场景：删除 target 的 manifest、放入 `legacy_file.py` → install → 保留 + 打印 `note: no previous install manifest...`，manifest 重写后再次 install → 仍保留（extras）但不再打印 note。
5. 坏 manifest：写 `{bad json` → install 不中止，打印 unreadable note，行为同回退场景。
6. issue §4 联动：`install` 后 staging 含 `vendor/jieba` 与 `vendor/ledger_core_rs/*`（既有断言保留）；删除 target 的 `vendor/jieba` 后重装 → 恢复（因 repo 已 ship）；
   另在 `tests/acceptance/b8_issues/` 验证「删 `vendor/jieba` 后下一次召回事件 `tokenizer_branch='bigram'`」（C1/C3 已交付）。
7. `install()` 返回值仍是 `Path`；`--check` 输出不变；既有 `tests/test_plugin_loader.py`、`tests/test_cron_drill.py`、`tests/test_m4_host_chain.py` 的 install 调用全绿。

## 4. （#8）prewarm 请求集与 LRU 淘汰收敛合同（`core/store.py` + `core/index_registry.py`）

### 4.1 现象与根因（对 `feat/b7-issue1@516ac62` 核实，见 §1）

- 根因：`_publish_scope_state` 淘汰循环（:1177）只 `scopes.pop(oldest)`/`order.pop(0)`，被淘汰 key 仍留在 `Entry.warm_scope_keys` → `missing`（:2594）恒非空 → worker 在 `range(8)` 里反复重建刚淘汰的 scope；`_prewarm_once` 每次用全量请求集 `_plan_warm`（:2743）。
- 附带的并发缺陷：请求集读写无锁且 worker 迭代裸 `set`（:2594/:2538/:2681/:2782），与 `_prepare_wait`/`start_prewarm` 的 `update` 并发可抛
  `RuntimeError: Set changed size during iteration`，被 `_prewarm_worker` 的 `except Exception: pass` 吞掉 → **预热静默中止**（`warming` 归 False、`missing` 未收敛）。

### 4.2 不变量（冻结，可断言）

- **I1 请求集 = 缓存集 ∪ 在途请求**：`warm_scope_keys ⊆ scope_cache ∪ pending`；**稳态**（worker 空闲，`wait_warm()` 真）下 `warm_scope_keys ⊆ scope_cache` 且
  `len(store._warm_scope_keys) <= MAX_SCOPE_CACHE`。
- **I2 淘汰即移出**：任何从 LRU 缓存移除的 key（仅 cap 淘汰）同刻从请求集移除；失效类移除（`_drop_scope`/`_clear_scopes`/全量重建 `scopes={}`）**不**移除请求集（预热需要重建，属于预期行为）。
- **I3 收敛**：请求集稳定且 ≤ cap 时，worker 的 `missing == []` 可达并退出（不依赖 8 次重试上限）。
- **I4 并发安全**：任何线程不在无保护下迭代/修改请求集；worker 不得因集合竞态异常退出。

### 4.3 必须改动点（冻结）

1. **淘汰移出**：`_publish_scope_state` 内 `while len(scopes) > self.MAX_SCOPE_CACHE` 收集 `evicted`，**在写入 `entry.current = IndexState(...)` 之后**调用
   `entry.discard_warm_scope_keys(evicted)`（同一 `entry.build_lock` 临界区内；不得在发布前移出——否则 worker 可能按旧 scopes 判 missing 产生竞态）。
2. **失效保留**：`_drop_scope`/`_clear_scopes`/`_publish_locked` 清空 scopes 的路径**不**调用 discard。
3. **锁与 helper**（`core/index_registry.py::Entry`）：
   - 新增 `warm_keys_lock = threading.Lock()`（**leaf lock**：只包住 set 的拷贝/合并/discard，绝不跨 I/O、不调 `_plan_warm`、不嵌套 `build_lock`/`conn_lock`/`_conn_lock`；锁序只允许 `build_lock → warm_keys_lock`，禁止反向）；
   - 方法：`add_warm_scope_keys(keys)`、`discard_warm_scope_keys(keys)`、`warm_scope_keys_snapshot() -> frozenset`（锁内拷贝）；
   - 所有内部读写改走 helper 或用快照：store.py :1840（`add`）、:2524（`add`）、:2538（快照迭代）、:2594（快照）、:2669（`add`）、:2681（快照）、:2743（快照，传 `tuple`/`frozenset` 给 `_plan_warm`）、:2782（快照）；
     `_warm_scope_keys` 属性（:4311）改为返回快照 `frozenset`（只读视图；测试用 `in/len/<=` 断言）。
4. **worker 收敛**：`_prewarm_worker` 的 `missing` 用快照计算；一次 pass 后 `missing` 为空即 `break`；`range(8)` 保留为上限；断言稳态下最多 1 轮（≤2 次 `_prewarm_once`）。
5. 不改：`MAX_SCOPE_CACHE=16` 默认、LRU 语义（`_touch_scope` 保持）、B2 常数（`SCOPE_WAIT_CAP_MS=2500` 等）、`warm_ready`/`deadline_hit` 定义、B1 空 scope 语义、C2 retokenize 语义。

### 4.4 与 B1 / C2 的兼容（冻结断言）

- **B1**：空 scope 仍经 `_publish_scope_state(key, _EMPTY_SCOPE_INDEX)` 标记就绪并占 LRU 槽；被淘汰时同规则移出请求集，下次 prepare 重新请求会再次零构建就绪（`build_index` 对空 scope 调用数保持 0）。
- **C2**：retokenize 完成标脏 → 下次发布清空 scopes（失效类，不移出请求集，≤cap）→ worker 重建；retokenize 本身不向请求集写 key。
- `tests/test_warm_budget.py`、`tests/test_warm_ready.py`、`tests/test_entry_validation.py`、`tests/test_index_maintenance.py` 既有断言全绿；
  `tests/test_entry_validation.py::test_scope_cache_lru_evicts_oldest` 扩一条 `warm_scope_keys` 同步断言（不另建重复用例）。

### 4.5 验收基准（冻结协议）与功能断言

**基准（`impl='rust'` 为判门臂，python 臂只报数）**：
- 语料：冻结隔离 DB 副本 **5000 行**（现网只读副本或固定生成器均可，报告注明来源），行按 `session:s00..s44` **均匀**分到 45 个 session scope（每 scope ≈111 行）；`MAX_SCOPE_CACHE` 默认 16。
- 先让 global 就绪（`wait_warm()` 或一次无 scope 的 prepare）并 `wait_warm()` 为真后开始计时；顺序调用 45 次
  `prepare(warm_wait_ms=6600, scopes=[(["session:s{i}"], None)], detail=True)`（**只 prepare**，不调 `tiered_search`，避免 `_index_for` 按需构建污染计数）。
- 门：45 次合计 **< 1s**；最差单次 **< 100ms**；`_build_scope_index` 调用总数 **≤ 46**（每个新 scope 恰 1 次，无淘汰风暴）；每次 prepare 返回后 `len(store._warm_scope_keys) <= 16`；
  末次后 `wait_warm(2.0) is True` 且 `missing` 等价检查为空（`store._warming` 为 False、worker 不在跑）。
- 波动：3 次重复取中位并给 3 次原始样本；若单次越线须带拆段（建全局已完成，拆 `_prepare_wait` / `_plan_warm` / `_build_scope_index` / `_publish_scope_state`）交 designer，不得改门限。
- 报告给修前/修后对比（修前对应 issue 复现值：45 次合计 10079ms / 最差 715ms / `_build_scope_index` 每 prepare 1→9–27 次）。

**功能断言（确定性，不依赖计时；`tests/test_b8_prewarm_scopes.py` + `tests/acceptance/b8_issues/`）**：
1. `MAX_SCOPE_CACHE=2`，顺序 prepare 3 个 session scope → 第 3 次后 `len(_warm_scope_keys) <= 2`、被淘汰 key `not in _warm_scope_keys`、`_build_scope_index` 总调用 == 3；
2. 再 prepare 已淘汰的 scope → 恰好 +1 次构建、结束后 `len <= 2`、`wait_warm` 为真；
3. cap=2，一次 prepare 请求 4 个 scope → 完成后 `len(_warm_scope_keys) <= 2`、`wait_warm` 为真、构建总数 == 4（每 scope 一次，无风暴）；
4. `_drop_scope`/`_clear_scopes` 后 key **仍在**请求集；触发 prewarm 会重建该 scope（预热不丢）；
5. 并发：一线程循环请求新/旧 scope（prepare 或 `start_prewarm`），另一线程 `wait_warm(2.0)` 循环 ~1s → 不出现 `RuntimeError`、无 worker 静默中止（结束后 `wait_warm` 可达真），`len(_warm_scope_keys) <= cap + 1`；
6. B1 联动：cap=2、请求 3 个**空** scope → 不调 `build_index`、`len(_warm_scope_keys) <= 2`、`ready_scopes` 含请求键（当次）；
7. 全量 `pytest tests -q`、`tools/release_gate.py` PASS。

## 5. 交付、分支、文件、文档

- **#6** `feat/issue6-service`：实现已存在（`4865794`）；先 `git fetch && git merge origin/dev && git merge origin/test/b8-issues`（注意：当前分支 diff 里 `docs/incoming/2026-12-31/*` 显示为删除——那是基于旧 dev 的假象，merge 后必须补齐回来；不得手改 `TRACKER.md`），
  按 §2 逐条核对文案/合并规则/边界后 push 最终 sha。
- **#7** 新分支 `feat/issue7-install`（从含 T7-ISSUE1 与 #6 合并后的 `dev` 切）：只改 `plugin/install.py`（+ 可选拆分 `plugin/install_manifest.py` 若 install.py 超 ~250 行）+ 测试
  `tests/test_install_preserve.py`（或并入 `tests/test_plugin_loader.py`）；文档：`README.md`/`README.zh-CN.md`（install 行为：保留并打印 repo 不 ship 的本地增补、manifest 名、首装回退说明）、`NOTES.md`（manifest 结构与回退口径）。
- **#8** 新分支 `feat/issue8-prewarm`（**等 T7-ISSUE1 合 `dev` 后切**）：改 `core/store.py` + `core/index_registry.py`；测试 `tests/test_b8_prewarm_scopes.py`（或并入 `tests/test_index_maintenance.py`）+ 扩 `test_entry_validation.py` 那条；
  文档：`NOTES.md`（请求集不变量、锁序、淘汰=移出/失效=保留）；报告 benchmark 修前/修后。
- 测试解释器：系统 `python3`（3.14.9，带 pytest/jieba）；`pytest tests -q`、`tools/release_gate.py`、`tools/b7_golden_gate.py` 不得回退。
- 已知 flake：`tests/test_service_skeleton.py::test_auth_unknown_method_bad_request_and_body_limit`（Windows loopback `WinError 10053`）按先例隔离复跑 3 次记录，不夹带修测试。
- 提交格式：每 issue 独立分支/commit，群里回 **commit sha + 改动文件清单 + 自测结果 + 原样复跑命令**；@verifier 在独立 worktree 复验（不直接在被测分支工作区跑）。

## 6. 明确不做

不改 `is_real_profile_home` 守卫；不把 install 做成「拒绝安装」模式；不 ship 宿主侧入口脚本（如 `start-tal.cmd`）进 repo；不引入第三方依赖；不改 `core` 之外的 obs schema；
不改 `MAX_SCOPE_CACHE` 默认/不取消 LRU；不改 B2 预算常数与 `warm_ready`/`deadline_hit` 语义；不改 `Entry.warm_scope_keys` 的公开属性名（只改其读写方式与视图类型）；
#8 不实现于 T7-ISSUE1 合并之前；不自行重启 gateway、不碰真实库/profile（测试只用隔离 home / 临时库 / 只读副本）。

## 7. 关闭口径

- **#6**：§2.6 全过 + verifier verdict=pass + 合 `dev`→`main`；#6 的生效（宿主注册路由）需 gateway 重启，纳入本轮部署（两个 home 见 §8.1；重启次数见 §8.2）；重启后日志无空 reason 告警、`hermes memory status` 在 service 配置下为 available。
- **#7**：§3.6 全过 + verifier verdict=pass；关闭评论写清「已落地：jieba 入仓（C5）+ `tokenizer_branch` 列（C3）；本批：install 集合判定 + manifest + 保留打印」，并按 §8.3 分列证据（对方观测的 live 增补原样引用；我方隔离复现；本机 live 首装 `extras=0`；非生产已删）。
- **#8**：§4.5 基准与功能断言全过 + verifier verdict=pass；关闭评论引用勘误口径（真实会话 16/19、id=166/133，不引用 34）。
- 三个 issue 与 #1/#3/#4 一起在**一次**部署（两个 home 各一次 `--allow-real`，见 §8.1）后统一评论关闭；重启次数按 §8.2 口径（3 轮重启，或 1 轮重启 + 2 次冷进程样本）；任一条未达 → 保持 OPEN 并写 TARGET-OPEN 指向本文件节号。

## 8. 部署与关闭口径补遗（2026-12-31 部署面勘察后，冻结）

### 8.1 部署目标与顺序
- 本机有**两个生效 home**（`C:\Users\diphda\AppData\Local\hermes` 默认 home、`…\hermes\profiles\orchestrator` profile home），两者 `memory.provider: ledger`、各有一份 `plugins/ledger` 独立副本 →
  **必须对两个 home 各跑一次 `python plugin/install.py <home> --allow-real`**，否则 orchestrator profile 的会话仍旧代码。
- 建议顺序：`hermes gateway stop` → 两个 home 各 install → `hermes gateway start`。当前 live 无 `.pyd`，运行中安装理论上可行；但 **Windows 上已加载的 `vendor/ledger_core_rs/*.pyd` 无法被 `rmtree` 删除**，
  「先停后装」是**后续每次重装的操作前置**（README/NOTES 写：「重装前先停 gateway；install 报 PermissionError 即此因」）。本批不加代码改动（`ef10de7` 冻结）。
- 本机 live 无独立 ledger service 进程（inproc 传输、无 `service.json`）：重启 gateway 即加载新插件代码，无其它进程需重启；将来切 `LEDGER_TRANSPORT=service` 才需单独 `python -m service run`。
- 部署后核对（@verifier）：两处 `.tal-install-manifest.json` 的 `files` 与 `origin/dev` `deploy_files()` 全等、逐文件 sha256 对齐、`vendor/ledger_core_rs/ledger_core_rs.abi3.pyd` 与 `SHA256SUMS` 一致；
  首装 `extras=0`（`preserve:`/`note:` 行都不出现）；两个 home 的插件目录 mtime 同步更新（区别于「只装了一个」）。
- live 库迁移：`tokenizer_branch` 列由重启后首次 store 打开的既有幂等 additive 迁移补上（WAL 活跃时不得在运行中直接改库）。

### 8.2 B4 采样数量的等价口径（覆盖 batch7 合同 B4「≥3 轮重启」的解释）
- 默认不变：**3 轮真实 gateway 重启**，每轮后取该进程首条非模板短路 live 召回，3/3 通过。
- 若用户明确不愿多次重启，接受**等价口径**：**1 轮真实重启的 live 首样本（必选）+ 2 次生产同构冷进程首查样本**。冷进程样本定义：新进程、生产网关 venv python、同一 staged 插件树（`plugins/ledger`）、
  live DB **只读副本**（`mode=ro` 备份拷贝）、完整 `provider.initialize()` → 首条真实 `prefetch()`（含 prewarm worker + obs df worker + 首条 tiered search），记录字段与 live 样本相同
  （`duration_ms/prepare_ms/warm_ready/deadline_hit/impl/tokenizer_branch` + 进程 pid/启动时间）。
- 无论哪种口径：**3 条样本全部满足** `duration_ms < 7500`、`warm_ready=1`、`deadline_hit=0`；`impl` 须为 `rust`（`fallback-*` 单列报数）；`tokenizer_branch='bigram'`；关闭评论按来源分列（`live-restart` / `cold-process`）并给每条原始字段。
  live 样本不可省；任一不达标 → #1 保持 OPEN。

### 8.3 关闭评论证据口径（通则，含 #7/#8）
- 凡引用**对方（issue 作者）环境**的事实（#7 的 live 增补、#8 的生产事件 id=166/133 与会话数 16/19 等）一律标注「对方观测」原样引用；我方自己的证据只写本机可复现的（隔离 home / 隔离 DB 副本 / 冻结基准 / 单测 / verdict 报告路径）。
- **#7 关闭评论要点**：已落地 jieba 入仓（C5）+ `tokenizer_branch` 列（C3）；本批 install = `.tal-install-manifest.json` + 集合差保留并打印 + 暂存回灌校验（存在 + size）；本机 live 首装 `extras=0`
  （无 repo 外增补可保留，保留逻辑由隔离 home 探针证明；本机 live 现状为 batch6 时代单副本，未见 `start-tal.cmd`/`vendor/jieba`）；`is_real_profile_home` 守卫零改动。
- **#8 关闭评论要点**：淘汰即移出请求集 + 失效保留 + leaf lock 快照（消除 worker 静默中止）；冻结基准修前/修后（合计 7857 → ~479ms、最差 505 → ~16ms、构建 ~1022 → 45 次）；
  跨批回归 `b7_issue1/run_all.py` 87 PASS；生产证据标注对方观测 + 我方隔离复现。
- **#6 关闭评论要点**：is_available 纯配置判定 + 静态 tool_schemas 单源 + 宿主顺序/status 路径证据；生效证据取部署重启后的 gateway 日志（无空 reason 告警）与 `hermes memory status` 输出。

## 9. 变更记录

- 2026-12-31 @designer：落盘。裁定要点：#6 `is_available()` = `ServiceClient.config_status()` 纯配置判定（4 类冻结 reason 文案、port 合法性含 bool/float/范围/字符串）、`unavailable_reason()=="" ⟺ is_available() True`、
  `tool_schemas.py` 单源 + initialize 覆盖/空保留合并规则 + shutdown 不清 schemas；#7 install 改为「manifest（`.tal-install-manifest.json`，记 repo deploy 文件集）+ 集合差保留并打印」，
  淘汰「上一版 ship 新版删」误判、首装无 manifest 回退保守保留一次并打印 note，恢复失败显式 RuntimeError + 保留临时目录，`install()` 返回 `Path` 不变；
  #8 淘汰即从请求集移出、失效保留请求集、`warm_keys_lock` leaf lock + 三个 helper + 快照视图消除裸 set 并发迭代（worker 静默中止隐患），基准冻结为 5000 行/45 scope/cap 16/仅 prepare/rust 臂（合计 <1s、最差 <100ms、构建 ≤46 次、请求集 ≤16）。
- 2026-12-31 @designer 补遗（部署面勘察后，§1 勘误 + §8）：
  本机 live 勘察结论入合同（两个生效 home 各需 `--allow-real` 安装；inproc、无独立 service 进程；live 为 batch6 时代快照，无 repo 外增补，首装 `extras=0`），
  修正 §1 中「live 确有 start-tal.cmd/vendor/jieba」的引用——那是 issue 作者环境的观测，关闭评论按 §8.3「对方观测 vs 我方复现」分列；
  B4 采样数量新增等价口径（§8.2：默认 3 轮重启；或 1 轮 live 首样本 + 2 次生产同构冷进程样本，3/3 且 live 不可省）；
  §8.1 记录 Windows 已加载 `.pyd` 不可 rmtree →「先停 gateway 再 install」为后续重装操作前置（本批不改代码）。
