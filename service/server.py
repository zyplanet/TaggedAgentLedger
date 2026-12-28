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
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
SERVER_VERSION = "0.1.0-skeleton"
# contract 3 §4 resource bounds (stdlib only, tested one each)
MAX_BODY_CHARS = 4 * 1024 * 1024  # Content-Length cap; 413 without reading the body
MAX_QUERY_CHARS = 200_000  # prefetch.query raw length checked BEFORE cleaning/tokenising
MAX_TOOL_ARGS_CHARS = 1_048_576  # tool.call args serialised JSON cap
MAX_INFLIGHT = 16  # in-flight requests (incl. those already abandoned by the client) -> 503
MAX_INSTANCES = 32  # LRU eviction calls the victim's shutdown() (releases its registry ref)
IDEM_TTL_S = 600.0
IDEM_MAX = 1024
WRITE_METHODS = frozenset(
    {"sync_turn", "tool.call", "anchor.carrier", "memory.write", "session.end"}
)
DRAIN_TIMEOUT_S = 5.0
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
        "maintenance.archive",
        "service.stop",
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
        self.instance_order: list[str] = []  # LRU: oldest first (MAX_INSTANCES eviction)
        self.inflight = threading.BoundedSemaphore(MAX_INFLIGHT)
        self._idem: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._idem_order: list[tuple[str, str]] = []
        self.service_json = self.state_dir / "service.json"
        # service-owned DB path (same source as every instance's LedgerStore);
        # maintenance.archive defaults to it and rejects any realpath mismatch
        self.db_path = _service_db_path()
        self.tokenizer_branch = _service_tokenizer_branch()
        self.httpd: Any = None
        self.stop_event = threading.Event()
        self._active = 0
        self._active_cond = threading.Condition(self.lock)

    def enter_request(self) -> None:
        with self._active_cond:
            self._active += 1

    def leave_request(self) -> None:
        with self._active_cond:
            self._active = max(0, self._active - 1)
            if self._active == 0:
                self._active_cond.notify_all()

    def wait_idle(self, timeout: float = DRAIN_TIMEOUT_S) -> bool:
        """Drain in-flight requests (bounded); True when idle."""
        end = time.monotonic() + max(0.0, timeout)
        with self._active_cond:
            while self._active > 0:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                self._active_cond.wait(remaining)
            return True

    def request_stop(self) -> None:
        """Ask the serve loop to stop (drain in-flight, flush, unlink json)."""
        if self.stop_event.is_set():
            return
        self.stop_event.set()
        httpd = self.httpd

        def _shutdown():
            # give the service.stop response a moment to flush before closing
            time.sleep(0.05)
            if httpd is not None:
                try:
                    httpd.shutdown()
                except Exception:
                    pass

        threading.Thread(target=_shutdown, name="ledger-service-stop", daemon=True).start()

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
            # static config (LEDGER_TOKENIZER_BRANCH=bigram|jieba, or the
            # interpreter probe when unset); NOT index state, additive only
            "tokenizer_branch": self.tokenizer_branch,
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
            if provider is not None and instance in self.instance_order:
                self.instance_order.remove(instance)
                self.instance_order.append(instance)  # LRU touch
        if provider is None:
            raise ProtocolError(400, "bad_request", f"unknown instance {instance!r}")
        return provider

    def _drop_instance_locked(self, instance_id: str):
        self.instance_order = [i for i in self.instance_order if i != instance_id]
        return self.instances.pop(instance_id, None)

    def close_all(self) -> None:
        with self.lock:
            providers = list(self.instances.values())
            self.instances.clear()
        for provider in providers:
            try:
                provider.shutdown()
            except Exception:
                pass


def _service_tokenizer_branch() -> str:
    """Effective tokenizer branch of this service process: explicit
    LEDGER_TOKENIZER_BRANCH (bigram|jieba) wins, else interpreter probe."""
    try:
        from core.retrieval import tokenizer_branch

        return tokenizer_branch()
    except Exception:
        return "unknown"


def _service_db_path() -> str:
    """Service DB path (same source as every instance's LedgerStore). On any
    resolution error it logs a WARNING and returns "" = UNKNOWN; callers must
    fail closed (maintenance.archive refuses to run) rather than fall back to
    a default path - the single-writer guarantee depends on it."""
    try:
        from core.paths import resolve_db_path

        return str(resolve_db_path())
    except Exception as exc:  # noqa: BLE001
        log.warning("ledger service: cannot resolve its DB path (%s: %s); maintenance.archive will fail closed",
                    type(exc).__name__, exc)
        return ""


def _make_provider():
    from adapter.provider import LedgerProvider  # service process only

    return LedgerProvider()


def _maintenance_archive(params: dict[str, Any], service_db_path: str = "") -> dict[str, Any]:
    """Contract 3 §3.1 single writer: the SERVICE process runs the archiver.

    The cron script becomes a thin HTTP client (no DB write connection of its
    own). The store opened here lives in the service process, same as every
    other writer; obs rollup/retention run right after (own try/except).
    Default target = the service's own DB path; an explicit ``db_path`` must
    realpath-match it (400 otherwise).
    """
    import os

    from adapter.archiver import archive, render_markdown
    from core.store import LedgerStore

    want = service_db_path
    asked = str(params.get("db_path") or "")
    if not want:
        # fail closed (contract 3 §3.1): never archive through a None/default path
        if asked:
            raise ProtocolError(400, "bad_request", "maintenance.archive db_path given but service db path is unknown")
        raise ProtocolError(500, "internal", "service db path is unknown; refusing to archive")
    if asked and os.path.realpath(asked) != os.path.realpath(want):
        raise ProtocolError(400, "bad_request", "maintenance.archive db_path does not match the service db")
    store = LedgerStore(want)  # service process = the single DB writer, same path as instances
    try:
        report = archive(
            store,
            str(params.get("hermes_root") or ""),
            since=float(params.get("since") or 0.0),
            until=float(params.get("until") or 0.0),
            dry_run=bool(params.get("dry_run") or False),
            profiles=list(params.get("profiles") or []) or None,
            window_mode=str(params.get("window_mode") or "date"),
            lookback_hours=params.get("lookback_hours"),
            warning=params.get("warning"),
        )
        db_path = str(store.path)
        markdown = render_markdown(report)
    finally:
        store.close()
    obs_note = "obs skipped (dry_run)" if bool(params.get("dry_run") or False) else _server_obs_maintenance()
    return {"report": report, "markdown": markdown, "db_path": db_path, "obs_note": obs_note}


def _server_obs_maintenance() -> str:
    try:
        from core.obs.rollup import maintenance as obs_maintenance
        from core.obs.store import ObsStore

        obs = ObsStore()
        try:
            out = obs_maintenance(obs)
        finally:
            obs.close()
        return f"obs maintenance ok (rolled={len(out.get('rolled_days') or [])})"
    except Exception as exc:  # noqa: BLE001 - never affects the archive result
        return f"obs maintenance failed: {type(exc).__name__}: {exc}"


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
        evicted: list[Any] = []
        with state.lock:
            while len(state.instances) >= MAX_INSTANCES and state.instance_order:
                victim = state.instance_order[0]
                gone = state._drop_instance_locked(victim)
                if gone is not None:
                    evicted.append(gone)
            state.instances[instance_id] = provider
            state.instance_order.append(instance_id)
        for gone in evicted:  # outside the lock: shutdown closes the store / releases ref
            try:
                gone.shutdown()
            except Exception:
                pass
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
            provider = state._drop_instance_locked(instance or str(params.get("instance_id") or ""))
        if provider is not None:
            try:
                provider.shutdown()
            except Exception:
                pass
        return {}
    if method == "tools.list":
        schemas = state.provider(instance).get_tool_schemas() if instance else []
        return {"schemas": schemas}
    if method == "maintenance.archive":
        return _maintenance_archive(params, state.db_path)
    if method == "service.stop":
        state.request_stop()
        return {"ok": True, "stopping": True, "pid": state.pid}

    provider = state.provider(instance)
    if method == "prefetch":
        query = params.get("query")
        query = "" if query is None else str(query)
        if len(query) > MAX_QUERY_CHARS:
            raise ProtocolError(400, "bad_request", f"prefetch.query over {MAX_QUERY_CHARS} chars")
        budget_raw = params.get("budget_ms")
        budget_ms: int | None = None
        if budget_raw is not None:
            if isinstance(budget_raw, bool) or not isinstance(budget_raw, (int, float)):
                raise ProtocolError(400, "bad_request", "prefetch.budget_ms must be a number")
            budget_ms = int(budget_raw)
        sid = str(params.get("session_id") or "")
        text = provider.prefetch(query, session_id=sid, budget_ms=budget_ms, service_budget=True)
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
        if len(json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False)) > MAX_TOOL_ARGS_CHARS:
            raise ProtocolError(400, "bad_request", f"tool.call args over {MAX_TOOL_ARGS_CHARS} chars")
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
        state.enter_request()
        try:
            if self.path.split("?", 1)[0].startswith("/v2"):
                self._error(400, "unsupported_version", "server speaks protocol v1; /v2 is not supported")
                return
            if self.path.split("?", 1)[0].rstrip("/") == "/v1/health":
                self._send(200, {"id": "", "ok": True, "result": state.health_payload()})
                return
            self._error(404, "unknown_method", f"unknown path {self.path!r}")
        finally:
            state.leave_request()

    def do_POST(self) -> None:  # noqa: N802
        state: ServiceState = self.server.state  # type: ignore[attr-defined]
        state.enter_request()
        try:
            self._do_post()
        finally:
            state.leave_request()

    def _do_post(self) -> None:
        if not self._check_loopback():
            return
        state: ServiceState = self.server.state  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if path.startswith("/v2"):
            self._error(400, "unsupported_version", "server speaks protocol v1; /v2 is not supported")
            return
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
        # lifecycle control bypasses the in-flight cap: --stop / restart must
        # work even when MAX_INFLIGHT requests are all busy (like GET /health)
        exempt = method == "service.stop"
        if not exempt and not state.inflight.acquire(blocking=False):
            self._error(503, "overloaded", f"more than {MAX_INFLIGHT} requests in flight",
                        retryable=True, req_id=req_id)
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
        finally:
            if not exempt:
                state.inflight.release()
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
    state.httpd = httpd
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
        drained = state.wait_idle(DRAIN_TIMEOUT_S)
        if not drained:
            log.warning("ledger service drain timed out after %.1fs", DRAIN_TIMEOUT_S)
        httpd.server_close()
        state.close_all()
        try:
            current = json.loads(state.service_json.read_text(encoding="utf-8"))
            if int(current.get("pid") or 0) == state.pid:
                state.service_json.unlink()
        except Exception:
            pass


def _pid_alive(pid: int) -> bool:
    """True when a process with ``pid`` exists (Windows + POSIX, stdlib/ctypes)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return int(code.value) == 259  # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _read_service_json(path: Path) -> dict[str, Any] | None:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        return info if isinstance(info, dict) else None
    except Exception:
        return None


def stop_service(state_dir: str | Path | None = None, *, timeout: float = 15.0) -> int:
    """``python -m service --stop``: deterministic stop via POST /v1/service.stop.

    A refused connection is resolved by checking the pid in ``service.json``:
    only a dead pid lets us delete the stale file; a live pid with a refused
    port is reported (never silently delete a live instance's file).
    """
    import http.client

    root = _state_dir(state_dir)
    sj = root / "service.json"
    info = _read_service_json(sj)
    if info is None:
        print(f"ledger-service: no service.json at {sj}")
        return 0
    port = int(info.get("port") or 0)
    token = str(info.get("token") or "")
    pid = int(info.get("pid") or 0)
    stopped = False
    if port:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            body = json.dumps({"id": uuid.uuid4().hex, "instance": "", "params": {}}).encode("utf-8")
            conn.request(
                "POST",
                "/v1/service.stop",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            resp = conn.getresponse()
            payload = json.loads(resp.read().decode("utf-8") or "{}")
            conn.close()
            stopped = resp.status == 200 and bool(payload.get("ok"))
            if not stopped:
                print(f"ledger-service: stop rejected ({resp.status}): {payload}")
                return 2
        except Exception as exc:
            log.debug("stop request failed: %s", exc)
    if not stopped:
        if _pid_alive(pid):
            print(
                f"ledger-service: pid {pid} is alive but port {port} refused the stop request; "
                f"keeping {sj}"
            )
            return 2
        try:
            sj.unlink()
            print(f"ledger-service: removed stale service.json (pid {pid} not running)")
        except OSError:
            pass
        return 0
    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        if not sj.exists() and not _pid_alive(pid):
            print(f"ledger-service: stopped pid {pid}")
            return 0
        time.sleep(0.05)
    if sj.exists():
        current = _read_service_json(sj)
        if current and int(current.get("pid") or 0) == pid and not _pid_alive(pid):
            try:
                sj.unlink()
            except OSError:
                pass
    if _pid_alive(pid):
        print(f"ledger-service: pid {pid} still running after {timeout:.0f}s")
        return 3
    print(f"ledger-service: stopped pid {pid}")
    return 0


def _spawn_service(port: int, state_dir: Path) -> subprocess.Popen:
    import subprocess

    cmd = [sys.executable, "-m", "service", "run", "--port", str(port), "--state-dir", str(state_dir)]
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "cwd": os.getcwd(),
        "env": os.environ.copy(),
    }
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)  # noqa: S603


def restart_service(state_dir: str | Path | None = None, *, port: int | None = None, timeout: float = 20.0) -> int:
    """``python -m service restart``: stop (drain) -> spawn new process -> wait health."""
    root = _state_dir(state_dir)
    sj = root / "service.json"
    old = _read_service_json(sj) or {}
    old_pid = int(old.get("pid") or 0)
    want_port = int(port if port is not None else old.get("port") or 0)
    rc = stop_service(state_dir)
    if rc != 0:
        return rc
    if old_pid and _pid_alive(old_pid):
        deadline = time.time() + timeout
        while time.time() < deadline and _pid_alive(old_pid):
            time.sleep(0.1)
        if _pid_alive(old_pid):
            print(f"ledger-service: old pid {old_pid} did not exit in time")
            return 3
    proc = _spawn_service(want_port or 0, root)
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = _read_service_json(sj)
        if info and int(info.get("pid") or 0) == proc.pid and info.get("port"):
            print(f"ledger-service: restarted pid {proc.pid} on 127.0.0.1:{info['port']}")
            return 0
        if proc.poll() is not None:
            print(f"ledger-service: new process exited early with code {proc.returncode}")
            return 4
        time.sleep(0.05)
    print("ledger-service: new process did not publish service.json in time")
    return 4


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ledger-service", description="ledger loopback service (skeleton)")
    parser.add_argument("action", nargs="?", default="run", choices=["run", "stop", "restart", "status"])
    parser.add_argument("--stop", action="store_true", help="stop the running service (same as action=stop)")
    parser.add_argument("--port", type=int, default=None, help="loopback port (default 18765 / LEDGER_SERVICE_PORT; 0 = ephemeral)")
    parser.add_argument("--state-dir", default=None, help="directory for service.json (default HERMES_MEMORY_HOME / LOCALAPPDATA\\hermes-memory)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LEDGER_SERVICE_LOG_LEVEL", "INFO"))
    action = "stop" if args.stop else args.action
    if action == "stop":
        return stop_service(args.state_dir)
    if action == "restart":
        return restart_service(args.state_dir, port=args.port)
    if action == "status":
        info = _read_service_json(_state_dir(args.state_dir) / "service.json")
        if not info:
            print("ledger-service: not running (no service.json)")
            return 1
        alive = _pid_alive(int(info.get("pid") or 0))
        print(json.dumps({**info, "pid_alive": alive}, ensure_ascii=False))
        return 0 if alive else 1
    httpd, state = create_server(port=args.port, state_dir=args.state_dir)
    print(
        f"ledger-service listening on 127.0.0.1:{state.port} pid={state.pid} service_json={state.service_json} "
        f"tokenizer_branch={state.tokenizer_branch} python={sys.executable}",
        flush=True,
    )
    serve(httpd, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
