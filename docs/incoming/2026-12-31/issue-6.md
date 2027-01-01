# GitHub Issue #6: 缺陷：`LEDGER_TRANSPORT=service` 下 provider 永久不可用——`is_available()` 依赖 `initialize()`，而宿主在 `initialize()` 之前用它做准入

URL: https://github.com/zyplanet/TaggedAgentLedger/issues/6
State: OPEN

---

# 给 TaggedAgentLedger 的贡献 issue：`LEDGER_TRANSPORT=service` 下 provider 永久不可用——`is_available()` 依赖 `initialize()`，而宿主在 `initialize()` 之前就用它做准入

> 版本：v2（2026-12-31）。本单为可复刻级描述，不贴内网代码；行号已对贵方 GitHub main 的 `adapter/service_provider.py`（blob sha `806ecab3aa5294c3ad7a3219a5dd1c74e9dde15d`）、`adapter/provider.py`、`tests/test_service_skeleton.py` 逐行核实，宿主侧行号对 NousResearch/hermes-agent 的 `agent/memory_provider.py`、`agent/agent_init_memory_provider.py`、`agent/agent_init.py`、`agent/memory_manager.py` 核实。**这是上游缺陷，不是我们的部署环境问题。**
> 严重度：开启 `service` transport 后外部记忆**静默全关**，宿主只给一条 reason 为空的告警，用户侧表现为"记忆插件坏了"。**且修法必须两处一起改**——只改准入会让 provider 显示"已激活"但 memory 工具整组消失，见第 4 节。

---

## 0. 现象

1. 设 `LEDGER_TRANSPORT=service`（用户级环境变量）后重启宿主，日志出现：
   ```
   WARNING run_agent: ⚠ Memory provider 'ledger' is selected but reports unavailable —
   external memory is disabled for this session (built-in memory still works).
   ```
   告警里**没有 reason**（`unavailable_reason()` 返回空串）。
2. 同一时刻服务本身完全健康，手工 RPC 正常：
   ```
   GET  /v1/health                    -> {"ok":true,"pid":16700,"uptime_s":298,"tokenizer_branch":"jieba"}
   POST /v1/instance.initialize       -> {"instance_id":"4a69cfee34f64c67", ...}
   ```
   数据库完好，`injection_ledger` 可正常读写。
3. 该会话全程 `ledger' activated` 日志为 **0 次**，`initialize()` 从未被调用。

---

## 1. 根因链

### 第一层：`is_available()` 只是回读一个由 `initialize()` 赋值的字段

`adapter/service_provider.py`：

```python
L31  self._available = False            # __init__
L32  self._reason = ""
L44  def is_available(self) -> bool:
L45      return self._available
L47  def unavailable_reason(self) -> str:
L48      return self._reason
L56  def initialize(self, session_id, **kwargs):
L73          self._init_params = dict(params)
L74      try:
L75          res = self._client.call("instance.initialize", params=params, timeout=3.0)
L76      except Exception as exc:
L77          self._available = False
L78          self._reason = f"ledger service unavailable: {type(exc).__name__}: {exc}"
L79          return
L86          self._available = bool(instance)     # ← 唯一置 True 的地方
L87          self._reason = "" if self._available else "ledger service returned no instance_id"
```

`_available` 只有 `initialize()` 成功（L86）或 `_reinitialize()` 成功（L108）才会变 True，构造函数里是 False。

### 第二层：宿主拿 `is_available()` 当准入门，在 `initialize()` 之前问

宿主契约（`agent/memory_provider.py:159-161`）：

```python
@abstractmethod
def is_available(self) -> bool:
    """Configured, credentialed and ready? Gates activation; check config/deps only, no network."""
```

宿主准入门（`agent/agent_init_memory_provider.py:83`）：

```python
if provider is None or provider.is_available():
    return provider
...
return None          # L93 ← 不可用就直接丢弃，绝不 initialize
```

宿主建 agent（`agent/agent_init.py:1173-1179`）：

```python
_mp = resolve_memory_provider(_mem_provider_name, say=agent._emit_startup_warning, agent=agent)   # L1173
if _mp is not None:
    agent._memory_manager.add_provider(_mp)                                                        # L1175
if agent._memory_manager.providers and agent._memory_manager.initialize_for_agent(...):             # L1176-1177
    _ra().logger.info("Memory provider '%s' activated", _mem_provider_name)                        # L1178
```

`_mp is None` → 不进 providers → `initialize_for_agent` 不会调 `initialize()`。

### 第三层：闭环成立，且没有绕过路径

`is_available()` 要 True 才 `initialize()`；`_available` 要 `initialize()` 才 True。
→ **provider 永久不可用，`_reason` 永远保持 `__init__` 里的空串**——这就是现象 1 里告警没有 reason 的指纹，也是本单最省事的判别方法：**看到 reason 为空的 unavailable 告警，就是这条链**。

我们核实过没有绕过路径：外部 provider 的 `initialize()` 唯一调用点是 `agent/memory_manager.py:994`（`initialize_all` 内），`initialize_all` 只被 `initialize_for_agent` 调用，后者在 `agent_init.py:1176` 要求 `agent._memory_manager.providers` 非空——而 `_mp is None` 时 `add_provider` 从未执行。全库不存在第二个 `add_provider(` 调用点。

### 对照：inproc provider 没有这个问题

`adapter/provider.py:481`（上游 main）的 `is_available()` 是自足的——自己探一次 db 目录可写性再返回，不依赖任何后续生命周期调用。契约要求 "check config/deps only" 正是这个形态，service provider 没照做。

---

## 2. 复现（最小、可脚本化）

同一份插件、同一份 config、只改 transport。**运行前提**：需在插件目录下执行（或设 `PYTHONPATH` 指向插件目录），否则 `from adapter...` 加载不到。

```bash
# 1) service transport
HERMES_HOME=<home> LEDGER_TRANSPORT=service python -c "
from agent.agent_init_memory_provider import resolve_memory_provider
print(resolve_memory_provider('ledger'))"
# -> ⚠ ... reports unavailable ...   (reason 为空)
# -> None

# 2) inproc transport
HERMES_HOME=<home> LEDGER_TRANSPORT=inproc python -c "
from agent.agent_init_memory_provider import resolve_memory_provider
print(resolve_memory_provider('ledger'))"
# -> <LedgerProvider object>
```

证明"只差 `initialize()`"：

```python
p = ServiceLedgerProvider()
p.is_available()                 # False   ← 宿主在这里就放弃了
p.initialize('probe')
p.is_available()                 # True    ← 一旦被调用就正常
```

复现前提只需：`service.json` 存在、服务 `/v1/health` 返回 ok（即环境完全正常）。也就是说**服务越健康，这个 bug 越稳定复现**。

---

## 3. 为什么上游测试没抓到

`tests/test_service_skeleton.py` 对 `ServiceLedgerProvider` 有两处断言，都是**先 `initialize()` 再问 `is_available()`**：

- `L206-217` `_contract()`：L207 先 `provider.initialize(...)`，L217 才 `assert provider.is_available() is True`
- `L560-563` `_FakeClient` 用例：L562 先 `prov.initialize("s1", ...)`，L563 才 `assert prov.is_available() is True`

全文件 `is_available` 仅此两处断言（`grep -n is_available` → 217 / 563）。**没有任何用例断言"未经 `initialize()` 时 `is_available()` 的取值"**，也没有用例模拟宿主的调用顺序（先问可用性、再决定是否 initialize）。这个空档正好覆盖了真实故障路径。

---

## 4. 建议修法（**必须两处一起改**，否则只修一半）

### 4a. 让 `is_available()` 回到契约语义：只查配置/依赖，不查运行期状态

```python
def is_available(self) -> bool:
    try:
        info = self._client._load_info()          # 等价于读 service.json（无网络）
    except Exception as exc:
        self._reason = f"ledger service not configured: {exc}"
        return False
    self._reason = ""
    return bool(info.get("port"))
```

安全性论证：`initialize()` 失败时 `_available=False` 并不会让 provider 抛错——本模块的设计就是全程降级（文件头原文："prefetch -> `\"\"`, tools -> `{\"error\": ...}` string, hooks/sync no-op, never raise into the host event loop"）。所以 `is_available()` 返回 True 之后即使服务挂了，也只是安静降级，不会污染宿主。真正的健康判断留在 `initialize()` 里，`_reinitialize()` 已经处理了服务重启后的重放。

### 4b. `get_tool_schemas()` 必须在未 `initialize()` 时也返回静态 schema（**否则只修一半**）

只做 4a 会出现**更糟的半失效状态**：provider 被激活了（日志有 `activated`），但 memory 工具整组不可路由。

原因：宿主 `MemoryManager.add_provider`（`agent/memory_manager.py:303`）在**注册时**就 `schemas = list(provider.get_tool_schemas())` 快照并建 `_tool_to_provider` 路由表（L321-344）；而 `initialize_all` 没有任何重建路由的逻辑。service provider 的 `get_tool_schemas()`（L294-295）是 `return list(self._schemas)`，注册那一刻 `_schemas` 还是 `[]`。

我们实测（只打 4a 的猴子补丁，其余不动）：

```
1) add_provider 之前 get_tool_schemas()      = []
2) 修法A后 is_available()                     = True
3) add_provider 后 has_tool(memory_search)   = False
4) _tool_to_provider                         = {}
5) initialize 后 is_available()               = True
6) initialize 后 has_tool(memory_search)      = False   ← 仍是 False
7) initialize 后 get_tool_schemas() 长度      = 8        ← schema 有了，但路由表没重建
8) handle_tool_call('memory_search')         = {"error": "No memory provider handles tool 'memory_search'"}
```

对照 inproc 版：`adapter/provider.py:1580`（上游）的 `get_tool_schemas()` 是**硬编码返回静态列表**，不依赖任何初始化状态，所以注册时快照就是完整的。service 版应照这个形态——把同一份静态 schema 列表放进 service provider（服务返回的 `tool_schemas` 仍可在 initialize 后覆盖/校准）。

### 4c. 附带建议：`unavailable_reason()` 未 initialize 时别返回空串

至少给一句 "not initialized"。现在这条空 reason 直接让用户失去线索，本次排查就是从"告警没有原因"开始的。

---

## 5. 影响边界

- **只影响 `LEDGER_TRANSPORT=service`**；默认 `inproc` 不受影响（`adapter/provider.py:481` 自足探针）。
- 数据不丢、库不坏、服务不崩——纯准入/路由逻辑，但后果是外部记忆整会话静默关闭。
- **`hermes memory status` 也会给出误导性结果**：`hermes_cli/memory_setup.py:446` 同样调 `is_available()`，于是它打印 `Status: not available ✗`。而宿主那条告警恰恰建议用户"run `hermes memory status` 查原因"——用户按提示查，只会得到同一个错误的否定答案。这会让排查彻底走死路，值得一并修。
- 我们当前规避方式：删掉 `LEDGER_TRANSPORT` 用户级环境变量回退 inproc。**不修的话 service transport 等于不可用**，README 里 "Optional service transport" 那条特性实际处于失效状态。

