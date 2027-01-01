"""Service-backed MemoryProvider (thin adapter, ``LEDGER_TRANSPORT=service``).

No ``core``/``vendor`` imports: every call is one loopback RPC with the
protocol v0 timeout/degrade contract (prefetch -> "", tools -> {"error": ...}
string, hooks/sync no-op, never raise into the host event loop).
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional

from agent.memory_provider import MemoryProvider, RecallStatus

from adapter.service_client import ServiceClient, ServiceError
from adapter.tool_schemas import tool_schemas

PROVIDER_LABEL = "ledger"
# contract 3 §3.2 budget chain: host join 8000 > adapter client timeout 7600
# (= server nominal entry ceiling 7400 + 200ms RPC/scheduling) > server
# effective entry <= 7000. Timeouts are NOT retried; only a connection reset
# before any response byte is retried once (in ServiceClient.call).
PREFETCH_TIMEOUT_S = 7.6


class ServiceLedgerProvider(MemoryProvider):
    def __init__(self) -> None:
        self._client = ServiceClient()
        self._lock = threading.RLock()
        self._instance = ""
        self._available = False
        self._reason = ""
        # Issue #6: static schemas are available BEFORE initialize(). The host
        # snapshots get_tool_schemas() at add_provider() time (before
        # initialize) to build its tool routing table, so an empty list here
        # silently removes the whole memory tool group.
        self._schemas: list[dict[str, Any]] = tool_schemas()
        self._server_schemas: list[dict[str, Any]] = []
        self._prompt = ""
        self._backup_paths: list[str] = []
        self._last_count: int | None = None
        self._init_params: dict[str, Any] = {}
        self._service_identity: tuple[int, int] | None = None

    @property
    def name(self) -> str:
        return PROVIDER_LABEL

    def is_available(self) -> bool:
        """Host contract: configured/ready check only — NO network, no init.

        The host asks this BEFORE ``initialize()`` (activation gate) and
        ``hermes memory status`` asks it without ever initializing, so it must
        not depend on ``initialize()`` having run: a readable ``service.json``
        with a valid loopback port is enough. RPC health is strictly
        initialize()/call time (a dead service degrades there, never here).
        """
        info, reason = self._client.config_status()
        if info is None:
            with self._lock:
                self._reason = reason or "ledger service unavailable"
            return False
        with self._lock:
            self._reason = ""  # available -> keep internal state clean (contract 2.1)
        return True

    def unavailable_reason(self) -> str:
        """Non-empty whenever :meth:`is_available` is False (issue #6).

        The host logs this verbatim; an empty string produced the misleading
        "reports unavailable" warning with no cause. Only returns "" when the
        provider IS available.
        """
        if self.is_available():
            return ""
        with self._lock:
            reason = self._reason
        return reason or "ledger service unavailable"

    def backup_paths(self) -> list[str]:
        return list(self._backup_paths)

    def system_prompt_block(self) -> str:
        return self._prompt

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        params: dict[str, Any] = {"session_id": session_id or ""}
        for key in (
            "hermes_home",
            "cwd",
            "profile",
            "project",
            "agent_context",
            "agent_workspace",
            "platform",
            "parent_session_id",
            "user_id",
            "resumed",
            "message_count",
        ):
            if kwargs.get(key) is not None:
                params[key] = kwargs.get(key)
        self._init_params = dict(params)
        try:
            res = self._client.call("instance.initialize", params=params, timeout=3.0)
        except Exception as exc:
            self._available = False
            self._reason = f"ledger service unavailable: {type(exc).__name__}: {exc}"
            return
        instance = str(res.get("instance_id") or "")
        server_schemas = list(res.get("tool_schemas") or [])
        with self._lock:
            self._instance = instance
            # merge rule (issue #6): the service's own tool_schemas replace the
            # static list when non-empty; an empty/missing list (older service)
            # keeps the static list so the routing snapshot stays complete.
            self._server_schemas = server_schemas
            self._schemas = server_schemas or tool_schemas()
            self._prompt = str(res.get("system_prompt_block") or "")
            self._backup_paths = list(res.get("backup_paths") or [])
            self._available = bool(instance)
            self._reason = "" if self._available else "ledger service returned no instance_id"
            self._last_count = None
            self._service_identity = self._client.identity()

    def _reinitialize(self) -> bool:
        """Replay the saved initialize after a service restart (§6.5(c))."""
        params = self._init_params
        if not params:
            return False
        try:
            res = self._client.call("instance.initialize", params=dict(params), timeout=5.0)
        except Exception:
            return False
        instance = str(res.get("instance_id") or "")
        if not instance:
            return False
        with self._lock:
            self._instance = instance
            server_schemas = list(res.get("tool_schemas") or [])
            self._server_schemas = server_schemas
            self._schemas = server_schemas or self._schemas
            self._prompt = str(res.get("system_prompt_block") or self._prompt)
            self._backup_paths = list(res.get("backup_paths") or self._backup_paths)
            self._available = True
            self._reason = ""
            self._service_identity = self._client.identity()
        return True

    def _call_recovering(self, method: str, params: dict[str, Any], *, timeout: float | None = None,
                         default: Any = None) -> Any:
        """Call with restart recovery: when service.json's (pid, port) changed or
        the service answers `unknown instance`, replay initialize once, retry
        the request, and keep degrading quietly if the retry still fails."""
        client = self._client
        ident = client.identity()
        if (ident is not None and self._service_identity is not None
                and ident != self._service_identity):
            self._reinitialize()
        try:
            res = client.call(method, self._instance, params, timeout=timeout)
        except ServiceError as exc:
            unknown = exc.code == "unknown instance" or "unknown instance" in (exc.message or "")
            if not unknown or not self._reinitialize():
                return default
            try:
                res = client.call(method, self._instance, params, timeout=timeout)
            except Exception:
                return default
        except Exception:
            return default
        cur = client.identity()
        if cur is not None:
            self._service_identity = cur
        return res

    def shutdown(self) -> None:
        with self._lock:
            instance = self._instance
            self._instance = ""
            self._available = False
            self._last_count = None
        if instance:
            self._client.call_degraded("instance.shutdown", instance, {}, timeout=1.0)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        instance = self._instance
        if not instance:
            return ""
        deadline = time.monotonic() + PREFETCH_TIMEOUT_S
        budget_ms = max(1, round((deadline - time.monotonic()) * 1000.0))  # ~7600: client remaining wall clock
        res = self._call_recovering(
            "prefetch",
            {"query": query or "", "session_id": session_id or "", "budget_ms": budget_ms},
            timeout=PREFETCH_TIMEOUT_S,
            default=None,
        )
        if not isinstance(res, dict):
            with self._lock:
                self._last_count = None
            return ""
        with self._lock:
            self._last_count = int(res.get("count") or 0)
        return str(res.get("text") or "")

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        instance = self._instance
        if not instance:
            return
        self._client.call_degraded(
            "queue_prefetch",
            instance,
            {"query": query or "", "session_id": session_id or ""},
            timeout=0.5,
        )

    def recall_status(self) -> Optional[RecallStatus]:
        with self._lock:
            count = self._last_count
        if count is None:
            return None
        return RecallStatus(provider_label=PROVIDER_LABEL, count=int(count))

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: Optional[list[dict[str, Any]]] = None,
        turn_author: Optional[dict[str, Any]] = None,
    ) -> None:
        instance = self._instance
        if not instance:
            return
        self._client.call_degraded(
            "sync_turn",
            instance,
            {
                "user_content": user_content or "",
                "assistant_content": assistant_content or "",
                "session_id": session_id or "",
                "messages": messages,
                "turn_author": turn_author,
            },
            timeout=30.0,
        )

    def on_session_switch(
        self,
        new_session_id: str,
        *,
        parent_session_id: str = "",
        reset: bool = False,
        rewound: bool = False,
        reason: str = "",
        **kwargs: Any,
    ) -> None:
        instance = self._instance
        if not instance:
            return
        self._client.call_degraded(
            "session.switch",
            instance,
            {
                "new_session_id": new_session_id or "",
                "parent_session_id": parent_session_id or "",
                "reset": bool(reset),
                "rewound": bool(rewound),
                "reason": reason or "",
            },
            timeout=5.0,
        )

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        instance = self._instance
        if not instance:
            return
        self._client.call_degraded(
            "session.end", instance, {"messages": messages or []}, timeout=30.0
        )

    def on_pre_compress(self, messages: list[dict[str, Any]]) -> str:
        instance = self._instance
        if not instance:
            return ""
        res = self._client.call_degraded(
            "session.pre_compress",
            instance,
            {"messages": messages or []},
            timeout=5.0,
            default=None,
        )
        return str((res or {}).get("text") or "") if isinstance(res, dict) else ""

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        instance = self._instance
        if not instance:
            return
        self._client.call_degraded(
            "memory.write",
            instance,
            {
                "action": action or "",
                "target": target or "",
                "content": content or "",
                "metadata": metadata or {},
            },
            timeout=5.0,
        )

    def anchor_carrier(self, memory_ids: list[str], carrier_message_id: str) -> int:
        instance = self._instance
        if not instance:
            return 0
        res = self._client.call_degraded(
            "anchor.carrier",
            instance,
            {"memory_ids": list(memory_ids or []), "carrier_message_id": carrier_message_id or ""},
            timeout=5.0,
            default=None,
        )
        return int((res or {}).get("anchored") or 0) if isinstance(res, dict) else 0

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return list(self._schemas)

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        instance = self._instance
        if not instance:
            return json.dumps(
                {"error": "ledger service unavailable: not initialized"}, ensure_ascii=False
            )
        timeout = 24.0 if tool_name == "memory_search" else 30.0
        try:
            res = self._client.call(
                "tool.call",
                instance,
                {"tool": str(tool_name), "args": args if isinstance(args, dict) else {}},
                timeout=timeout,
            )
        except ServiceError as exc:
            if exc.code == "bad_request":
                return json.dumps({"error": exc.message}, ensure_ascii=False)
            return json.dumps(
                {"error": f"ledger service unavailable: {exc}"}, ensure_ascii=False
            )
        except Exception as exc:
            return json.dumps(
                {"error": f"ledger service unavailable: {exc}"}, ensure_ascii=False
            )
        return str(res.get("content") or "")
