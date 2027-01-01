"""Thin loopback HTTP client for the ledger service (stdlib only).

Architecture redline: this module must not import ``core``/``vendor`` — it is
the gateway-side thin adapter. It only reads ``service.json``, keeps a
thread-local HTTP/1.1 connection to 127.0.0.1 and speaks the v1 JSON envelope.
"""
from __future__ import annotations

import http.client
import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

ENV_TRANSPORT = "LEDGER_TRANSPORT"
ENV_SERVICE_JSON = "LEDGER_SERVICE_JSON"
ENV_SERVICE_PORT = "LEDGER_SERVICE_PORT"
PROTOCOL_VERSION = 1
DEFAULT_SERVICE_PORT = 18765


def _retryable_transport_reset(exc: BaseException) -> bool:
    """Contract 3 §5: retry once ONLY when the connection was reset before any
    response byte arrived. Timeouts are never retried (writes must not double
    and the budget must not double)."""
    if isinstance(exc, TimeoutError):
        return False
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                        BrokenPipeError, ConnectionRefusedError)):
        return True
    if isinstance(exc, http.client.RemoteDisconnected):
        return True
    return False


class ServiceError(RuntimeError):
    """Error envelope from the ledger service (``code`` matches protocol v0)."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        retryable: bool = False,
        http_status: int = 0,
    ) -> None:
        super().__init__(f"{code}: {message}" if message else str(code))
        self.code = code
        self.message = message or code
        self.retryable = retryable
        self.http_status = http_status


def service_state_dir() -> Path:
    override = os.environ.get(ENV_SERVICE_JSON)
    if override:
        return Path(override).expanduser().parent
    home = os.environ.get("HERMES_MEMORY_HOME")
    if home:
        return Path(home).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "hermes-memory"


def service_json_path() -> Path:
    override = os.environ.get(ENV_SERVICE_JSON)
    if override:
        return Path(override).expanduser()
    return service_state_dir() / "service.json"


def transport_mode() -> str:
    return (os.environ.get(ENV_TRANSPORT, "inproc") or "inproc").strip().lower()


class ServiceClient:
    """Loopback JSON client: thread-local keep-alive connection, one reconnect."""

    def __init__(
        self, json_path: Path | str | None = None, *, default_timeout: float = 5.0
    ) -> None:
        self._json_path = Path(json_path) if json_path else None
        self._default_timeout = float(default_timeout)
        self._lock = threading.Lock()
        self._tls = threading.local()
        self._info: dict[str, Any] | None = None
        self._info_mtime = 0

    def _path(self) -> Path:
        return self._json_path or service_json_path()

    def _load_info(self, force: bool = False) -> dict[str, Any]:
        path = self._path()
        with self._lock:
            mtime = path.stat().st_mtime_ns
            if force or self._info is None or mtime != self._info_mtime:
                self._info = json.loads(path.read_text(encoding="utf-8"))
                self._info_mtime = mtime
                self._tls.conn = None
            return self._info

    def config_status(self) -> tuple[dict[str, Any] | None, str]:
        """Config-only availability check (NO network, issue #6).

        The host gates activation with ``provider.is_available()`` BEFORE
        ``initialize()`` runs (and ``hermes memory status`` never initializes),
        so availability must be a pure "is this client configured?" question:
        ``service.json`` exists, parses as a JSON object and carries a usable
        loopback ``port``. The answer never touches the socket.

        Returns ``(info, "")`` when configured, else ``(None, reason)`` where
        ``reason`` is a non-empty human-readable string (never raises).
        Reads through ``_load_info()`` so an unchanged file is served from the
        mtime-keyed cache.
        """
        path = self._path()
        try:
            info = self._load_info()
        except FileNotFoundError:
            return None, (
                f"ledger service not configured: {path} does not exist "
                "(start it with `python -m service run`)"
            )
        except Exception as exc:  # bad json / unreadable / not a dict
            return None, (
                f"ledger service config unreadable: {path}: "
                f"{type(exc).__name__}: {exc}"
            )
        if not isinstance(info, dict):
            return None, f"ledger service config invalid: {path} is not a JSON object"
        port = info.get("port")
        port_ok = False
        if isinstance(port, bool):
            port_ok = False
        elif isinstance(port, int):
            port_ok = 1 <= port <= 65535
        elif isinstance(port, str) and port.strip().isdigit():
            port_ok = 1 <= int(port.strip()) <= 65535
        if not port_ok:
            return None, (
                f"ledger service config invalid: port={port!r} in {path} "
                "(expected an integer 1..65535)"
            )
        return info, ""

    def identity(self) -> tuple[int, int] | None:
        """(pid, port) from service.json, or None; a changed identity means the
        service restarted and every instance id is gone."""
        try:
            info = self._load_info()
            return int(info.get("pid") or 0), int(info.get("port") or 0)
        except Exception:
            return None

    def _conn(self, force_new: bool = False):
        info = self._load_info(force=force_new)
        conn = getattr(self._tls, "conn", None)
        port = getattr(self._tls, "port", None)
        if conn is None or port != info.get("port"):
            conn = http.client.HTTPConnection(
                "127.0.0.1",
                int(info["port"]),
                timeout=self._default_timeout,
            )
            self._tls.conn = conn
            self._tls.port = info.get("port")
        return conn, info

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        auth: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        info = self._load_info()
        raw = (
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if body is not None
            else None
        )
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {info.get('token', '')}"
        conn, _info = self._conn()
        old_timeout = conn.timeout
        timeout_s = float(timeout) if timeout is not None else float(self._default_timeout)
        conn.timeout = timeout_s
        # A reused HTTP/1.1 keep-alive connection already has a socket: http.client
        # only applies ``conn.timeout`` when it CONNECTS, so assigning the attribute
        # alone left the socket pinned to the timeout of the request that created
        # the connection (e.g. initialize's 3.0s) and cut later prefetch calls
        # (7.6s budget) short.  Sync the live socket timeout for every request.
        sock = conn.sock
        if sock is not None:
            sock.settimeout(timeout_s)
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            data = resp.read()
            close_hdr = (resp.getheader("Connection") or "").lower()
        finally:
            conn.timeout = old_timeout
        if close_hdr == "close":
            self._tls.conn = None
        try:
            payload = json.loads(data.decode("utf-8")) if data else {}
        except Exception:
            payload = {"ok": False, "error": {"code": "internal", "message": "bad json"}}
        return status, payload if isinstance(payload, dict) else {}

    def health(self, timeout: float = 2.0) -> dict[str, Any]:
        try:
            status, payload = self._request("GET", "/v1/health", timeout=timeout, auth=False)
        except Exception as exc:
            raise ServiceError("unavailable", str(exc), retryable=True) from exc
        if status != 200 or not payload.get("ok"):
            raise ServiceError("internal", str(payload), http_status=status)
        return payload.get("result") or {}

    def call(
        self,
        method: str,
        instance: str = "",
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = {
            "id": uuid.uuid4().hex,
            "instance": instance or "",
            "params": dict(params or {}),
        }
        last_exc: Exception | None = None
        for attempt in (0, 1):
            try:
                status, payload = self._request(
                    "POST", f"/v1/{method}", body, timeout=timeout
                )
            except (OSError, http.client.HTTPException, TimeoutError, ValueError) as exc:
                last_exc = exc
                retry = attempt == 0 and _retryable_transport_reset(exc)
                try:
                    self._load_info(force=True)
                except Exception:
                    pass
                self._tls.conn = None
                if retry:
                    continue
                raise ServiceError("unavailable", str(exc), retryable=True) from exc
            if status == 200 and payload.get("ok"):
                return payload.get("result") or {}
            err = payload.get("error") or {}
            raise ServiceError(
                str(err.get("code") or f"http_{status}"),
                str(err.get("message") or ""),
                retryable=bool(err.get("retryable")),
                http_status=status,
            )
        raise ServiceError("unavailable", str(last_exc))

    def call_degraded(
        self,
        method: str,
        instance: str = "",
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        default: Any = None,
    ) -> Any:
        try:
            return self.call(method, instance=instance, params=params, timeout=timeout)
        except Exception:
            return default
