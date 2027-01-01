"""OPS-FIX ②: ServiceClient must sync the per-request timeout onto a reused
keep-alive socket (bug: conn.timeout only applies when the socket is created,
so the first request's timeout — e.g. initialize's 3.0s — sticks to the
connection and a later prefetch with a 7.6s budget is cut at 3.0s).

Real loopback HTTP server with per-request delays; no mocks.
"""
from __future__ import annotations

import http.server
import json
import threading
import time

import pytest


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003 - silence test output
        pass

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
        params = body.get("params") if isinstance(body, dict) else {}
        delay = float((params or {}).get("delay_s") or 0.0)
        if delay > 0:
            time.sleep(delay)
        payload = json.dumps(
            {"id": str((body or {}).get("id") or ""), "ok": True,
             "result": {"delay_s": delay, "instance": str((body or {}).get("instance") or "")}}
        ).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            self.close_connection = True


def _server(tmp_path):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    sj = tmp_path / "service.json"
    sj.write_text(
        json.dumps({"protocol": 1, "pid": 1, "port": srv.server_address[1], "token": "test-token"}),
        encoding="utf-8",
    )
    return srv, sj


def test_keepalive_second_slow_request_gets_its_own_longer_timeout(tmp_path):
    """First request sets a short timeout on a new connection; a second, slower
    request on the same keep-alive connection must succeed within its own
    (longer) timeout. RED before the fix: the socket keeps the first timeout."""
    srv, sj = _server(tmp_path)
    try:
        from adapter.service_client import ServiceClient

        client = ServiceClient(sj, default_timeout=5.0)
        first = client.call("ping", "", {"delay_s": 0.0}, timeout=0.3)
        assert first["delay_s"] == 0.0
        conn = getattr(client._tls, "conn", None)
        assert conn is not None and conn.sock is not None
        assert conn.sock.gettimeout() == pytest.approx(0.3, abs=1e-3)

        t0 = time.perf_counter()
        second = client.call("ping", "", {"delay_s": 0.8}, timeout=3.0)
        elapsed = time.perf_counter() - t0
        assert second["delay_s"] == 0.8
        assert elapsed >= 0.7, f"second request returned too early: {elapsed:.3f}s"
        # same keep-alive connection, socket timeout now the second request's value
        assert client._tls.conn is conn
        assert conn.sock.gettimeout() == pytest.approx(3.0, abs=1e-3)
    finally:
        srv.shutdown()
        srv.server_close()


def test_keepalive_timeout_shrinks_again_for_a_later_request(tmp_path):
    """The timeout must be set per request in both directions, not only raised."""
    srv, sj = _server(tmp_path)
    try:
        from adapter.service_client import ServiceClient, ServiceError

        client = ServiceClient(sj, default_timeout=5.0)
        client.call("ping", "", {"delay_s": 0.0}, timeout=0.3)
        client.call("ping", "", {"delay_s": 0.6}, timeout=3.0)
        t0 = time.perf_counter()
        with pytest.raises(ServiceError):
            client.call("ping", "", {"delay_s": 1.5}, timeout=0.25)
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.2, f"a 0.25s request hung for {elapsed:.3f}s"
        assert elapsed >= 0.2, f"a 0.25s timeout returned in {elapsed:.3f}s"
    finally:
        srv.shutdown()
        srv.server_close()


def test_silent_server_fails_open_within_deadline_on_reused_connection(tmp_path):
    """Reverse guard: when the server never answers in time the client still
    fails open at the requested deadline (it must not block the host thread),
    even on a keep-alive connection whose first request used another timeout."""
    srv, sj = _server(tmp_path)
    try:
        from adapter.service_client import ServiceClient

        client = ServiceClient(sj, default_timeout=5.0)
        client.call("ping", "", {"delay_s": 0.0}, timeout=0.3)

        t0 = time.perf_counter()
        out = client.call_degraded("ping", "", {"delay_s": 4.0}, timeout=0.4, default="DEGRADED")
        elapsed = time.perf_counter() - t0
        assert out == "DEGRADED"
        assert 0.3 <= elapsed < 1.5, f"fail-open took {elapsed:.3f}s for a 0.4s timeout"
    finally:
        srv.shutdown()
        srv.server_close()
