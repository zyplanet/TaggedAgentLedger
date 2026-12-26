"""Ledger service skeleton (loopback HTTP, protocol v0, stdlib only).

The service process owns the engine (``adapter.provider.LedgerProvider``):
SQLite connection, BM25 caches, prewarm, obs, tool implementations. Gateway
adapters reach it over loopback HTTP and degrade on any failure.

Skeleton scope: protocol envelope, auth, ``service.json``, single-instance
port lock, idempotency for write methods, health endpoint and the v1 method
table from ``issues/2026-12-27_ledger-service-protocol-v0.md``.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import signal
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
SERVER_VERSION = "0.1.0-skeleton"
MAX_BODY_CHARS = 1_048_576
IDEM_TTL_S = 600.0
IDEM_MAX = 1024
WRITE_METHODS = frozenset(
    {"sync_turn", "tool.call", "anchor.carrier", "memory.write", "session.end"}
)
METHODS = frozenset(
    {
        "instance.initialize",
        "instance.shutdown",
        "prefetch",
        "queue_prefetch",
        "sync_turn",
        "session.switch",
        "session.end",
        "session.pre_compress",
        "memory.write",
        "anchor.carrier",
        "turn.start",
        "tool.call",
        "tools.list",
    }
)
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
log = logging.getLogger("ledger.service")


class ProtocolError(Exception):
    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable


def _state_dir(state_dir: str | Path | None = None) -> Path:
    if state_dir:
        return Path(state_dir).expanduser()
    home = os.environ.get("HERMES_MEMORY_HOME")
    if home:
        return Path(home).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "hermes-memory"


class ServiceState:
    def __init__(self, state_dir: str | Path | None = None, token: str | None = None):
        self.state_dir = _state_dir(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.token = token or secrets.token_hex(32)
        self.pid = os.getpid()
        self.protocol = PROTOCOL_VERSION
        self.server_version = SERVER_VERSION
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.started_mono = time.monotonic()
        self.port: int = 0
        self.lock = threading.RLock()
        self.instances: dict[str, Any] = {}
        self._idem: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._idem_order: list[tuple[str, str]] = []
        self.service_json = self.state_dir / "service.json"

    def uptime(self) -> float:
        return round(time.monotonic() - self.started_mono, 3)

    def health_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "pid": self.pid,
            "started_at": self.started_at,
            "protocol": self.protocol,
            "server_version": self.server_version,
            "uptime_s": self.uptime(),
        }

    def idem_lookup(self, instance: str, req_id: str) -> dict[str, Any] | None:
        if not req_id:
            return None
        key = (instance, req_id)
        with self.lock:
            ent = self._idem.get(key)
            if ent is None:
                return None
            ts, result = ent
            if time.monotonic() - ts > IDEM_TTL_S:
                self._idem.pop(key, None)
                return None
            return result

    def idem_store(self, instance: str, req_id: str, result: dict[str, Any]) -> None:
        if not req_id:
            return
        key = (instance, req_id)
        with self.lock:
            self._idem[key] = (time.monotonic(), result)
            if key in self._idem_order:
                self._idem_order.remove(key)
            self._idem_order.append(key)
            while len(self._idem_order) > IDEM_MAX:
                old = self._idem_order.pop(0)
                self._idem.pop(old, None)

    def provider(self, instance: str):
        with self.lock:
            provider = self.instances.get(instance)
        if provider is None:
            raise ProtocolError(400, "bad_request", f"unknown instance {instance!r}")
        return provider

    def close_all(self) -> None:
        with self.lock:
            providers = list(self.instances.values())
            self.instances.clear()
        for provider in providers:
            try:
                provider.shutdown()
            except Exception:
                pass


def _make_provider():
    from adapter.provider import LedgerProvider  # service process only

    return LedgerProvider()


def _dispatch(state: ServiceState, method: str, instance: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "instance.initialize":
        session_id = str(params.get("session_id") or "")
        kwargs = {
            k: params[k]
            for k in (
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
            )
            if k in params
        }
        provider = _make_provider()
        provider.initialize(session_id, **kwargs)
        instance_id = uuid.uuid4().hex[:16]
        with state.lock:
            state.instances[instance_id] = provider
        return {
            "instance_id": instance_id,
            "tool_schemas": provider.get_tool_schemas(),
            "system_prompt_block": provider.system_prompt_block(),
            "backup_paths": provider.backup_paths(),
            "protocol": PROTOCOL_VERSION,
            "capabilities": [
                "prefetch",
                "queue_prefetch",
                "sync_turn",
                "tools",
                "anchor",
                "sessions",
            ],
        }
    if method == "instance.shutdown":
        with state.lock:
            provider = state.instances.pop(instance or str(params.get("instance_id") or ""), None)
        if provider is not None:
            try:
                provider.shutdown()
            except Exception:
                pass
        return {}
    if method == "tools.list":
        schemas = state.provider(instance).get_tool_schemas() if instance else []
        return {"schemas": schemas}

    provider = state.provider(instance)
    if method == "prefetch":
        query = str(params.get("query") or "")
        sid = str(params.get("session_id") or "")
        text = provider.prefetch(query, session_id=sid)
        lr = dict(getattr(provider, "_last_recall", None) or {})
        from core.query_clean import clean_prefetch_query

        cleaned = clean_prefetch_query(query)
        return {
            "text": text or "",
            "count": int(lr.get("count") or 0),
            "ids": list(lr.get("injected_ids") or []),
            "tiers": list(lr.get("tiers") or []),
            "query_used_len": cleaned.used_len,
            "truncated": "truncated" in cleaned.flags,
            "deadline_hit": bool(lr.get("deadline_hit") or False),
            "cached": False,
        }
    if method == "queue_prefetch":
        provider.queue_prefetch(str(params.get("query") or ""), session_id=str(params.get("session_id") or ""))
        return {}
    if method == "sync_turn":
        provider.sync_turn(
            str(params.get("user_content") or ""),
            str(params.get("assistant_content") or ""),
            session_id=str(params.get("session_id") or ""),
            messages=params.get("messages"),
            turn_author=params.get("turn_author"),
        )
        return {
            "ok": True,
            "wrote": getattr(provider, "_sync_calls", 0) >= 0,
            "warning": str(getattr(provider, "_memory_write_warning", "") or ""),
        }
    if method == "session.switch":
        provider.on_session_switch(
            str(params.get("new_session_id") or params.get("session_id") or ""),
            parent_session_id=str(params.get("parent_session_id") or ""),
            reset=bool(params.get("reset") or False),
            rewound=bool(params.get("rewound") or False),
            reason=str(params.get("reason") or ""),
        )
        return {"ok": True}
    if method == "session.end":
        provider.on_session_end(params.get("messages") or [])
        return {"ok": True}
    if method == "session.pre_compress":
        return {"text": provider.on_pre_compress(params.get("messages") or []) or ""}
    if method == "memory.write":
        provider.on_memory_write(
            str(params.get("action") or ""),
            str(params.get("target") or ""),
            str(params.get("content") or ""),
            params.get("metadata") if isinstance(params.get("metadata"), dict) else None,
        )
        return {"ok": True}
    if method == "anchor.carrier":
        n = provider.anchor_carrier(
            list(params.get("memory_ids") or []),
            str(params.get("carrier_message_id") or ""),
        )
        return {"anchored": int(n or 0)}
    if method == "turn.start":
        hook = getattr(provider, "on_turn_start", None)
        if callable(hook):
            hook(params.get("message") or "", turn_number=params.get("turn_number"))
        return {"ok": True}
    if method == "tool.call":
        tool = str(params.get("tool") or "")
        args = params.get("args")
        out = provider.handle_tool_call(tool, args if isinstance(args, dict) else {})
        return {"content": out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)}
    raise ProtocolError(404, "unknown_method", f"unknown method {method!r}")


class LedgerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], state: ServiceState):
        self.state = state
        super().__init__(addr, LedgerRequestHandler)


class LedgerRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"ledger-service/{SERVER_VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, status: int, payload: dict[str, Any], *, close: bool = False) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(raw)

    def _error(
        self, status: int, code: str, message: str, *, retryable: bool = False,
        req_id: str = "", close: bool = False,
    ) -> None:
        self._send(
            status,
            {"id": req_id, "ok": False, "error": {"code": code, "message": message, "retryable": retryable}},
            close=close,
        )

    def _check_loopback(self) -> bool:
        if self.client_address and self.client_address[0] in _LOOPBACK:
            return True
        self._error(403, "unauthorized", "loopback only")
        return False

    def do_GET(self) -> None:  # noqa: N802
        if not self._check_loopback():
            return
        state: ServiceState = self.server.state  # type: ignore[attr-defined]
        if self.path.split("?", 1)[0].rstrip("/") == "/v1/health":
            self._send(200, {"id": "", "ok": True, "result": state.health_payload()})
            return
        self._error(404, "unknown_method", f"unknown path {self.path!r}")

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_loopback():
            return
        state: ServiceState = self.server.state  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if not path.startswith("/v1/"):
            self._error(404, "unknown_method", f"unknown path {path!r}")
            return
        method = path[4:].strip("/")
        auth = self.headers.get("Authorization") or ""
        if auth != f"Bearer {state.token}":
            self._error(401, "unauthorized", "missing or invalid bearer token", close=True)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._error(400, "bad_request", "invalid Content-Length")
            return
        if length < 0 or length > MAX_BODY_CHARS:
            self._error(413, "bad_request", f"body over {MAX_BODY_CHARS} chars", close=True)
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._error(400, "bad_request", "body is not valid JSON")
            return
        if not isinstance(body, dict):
            self._error(400, "bad_request", "body must be a JSON object")
            return
        req_id = str(body.get("id") or "")
        instance = str(body.get("instance") or "")
        params = body.get("params")
        params = params if isinstance(params, dict) else {}
        if method not in METHODS:
            self._error(404, "unknown_method", f"unknown method {method!r}", req_id=req_id)
            return
        if method in WRITE_METHODS:
            cached = state.idem_lookup(instance or str(params.get("instance_id") or ""), req_id)
            if cached is not None:
                self._send(200, {"id": req_id, "ok": True, "result": cached})
                return
        try:
            result = _dispatch(state, method, instance, params)
        except ProtocolError as exc:
            self._error(exc.status, exc.code, exc.message, retryable=exc.retryable, req_id=req_id)
            return
        except Exception as exc:  # ValueError / TaxonomyError -> 400; others -> 500
            name = type(exc).__name__
            if name in ("ValueError", "TaxonomyError") or "taxonomy" in name.lower():
                self._error(400, "bad_request", f"{name}: {exc}", req_id=req_id)
            else:
                log.exception("method %s failed", method)
                self._error(500, "internal", f"{name}: {exc}", req_id=req_id)
            return
        if method in WRITE_METHODS:
            state.idem_store(instance or str(params.get("instance_id") or ""), req_id, result)
        self._send(200, {"id": req_id, "ok": True, "result": result})


def write_service_json(state: ServiceState) -> Path:
    payload = {
        "protocol": state.protocol,
        "pid": state.pid,
        "port": state.port,
        "token": state.token,
        "started_at": state.started_at,
        "server_version": state.server_version,
    }
    tmp = state.service_json.with_suffix(f".json.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, state.service_json)
    return state.service_json


def create_server(
    *,
    port: int | None = None,
    state_dir: str | Path | None = None,
    token: str | None = None,
) -> tuple[LedgerHTTPServer, ServiceState]:
    """Bind loopback, write service.json; exits on a duplicate instance."""
    state = ServiceState(state_dir=state_dir, token=token)
    want = int(port if port is not None else os.environ.get("LEDGER_SERVICE_PORT", "18765"))
    try:
        httpd = LedgerHTTPServer(("127.0.0.1", want), state)
    except OSError as exc:
        raise SystemExit(
            f"ledger service already running or port {want} unavailable: {exc}"
        ) from exc
    state.port = int(httpd.server_address[1])
    write_service_json(state)
    return httpd, state


def serve(httpd: LedgerHTTPServer, state: ServiceState) -> None:
    def _stop(signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _stop)
        except Exception:
            pass
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        httpd.server_close()
        state.close_all()
        try:
            current = json.loads(state.service_json.read_text(encoding="utf-8"))
            if int(current.get("pid") or 0) == state.pid:
                state.service_json.unlink()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ledger-service", description="ledger loopback service (skeleton)")
    parser.add_argument("action", nargs="?", default="run", choices=["run"])
    parser.add_argument("--port", type=int, default=None, help="loopback port (default 18765 / LEDGER_SERVICE_PORT; 0 = ephemeral)")
    parser.add_argument("--state-dir", default=None, help="directory for service.json (default HERMES_MEMORY_HOME / LOCALAPPDATA\\hermes-memory)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LEDGER_SERVICE_LOG_LEVEL", "INFO"))
    httpd, state = create_server(port=args.port, state_dir=args.state_dir)
    print(f"ledger-service listening on 127.0.0.1:{state.port} pid={state.pid} service_json={state.service_json}", flush=True)
    serve(httpd, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
