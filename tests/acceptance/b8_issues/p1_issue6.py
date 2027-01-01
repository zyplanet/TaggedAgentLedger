"""Probe #6 — service transport availability / routing (contract §2).

Checks:
  G6-0   prerequisites (adapter/tool_schemas.py, ServiceClient.config_status)
  G6-1   is_available()/unavailable_reason() BEFORE initialize(): valid configs
         (int port / str port / padded str port) -> True + ""; every invalid
         config (missing / bad JSON / non-object / missing port / 12 bad port
         values) -> False + non-empty reason carrying the frozen prefix + path
  G6-2   no network: is_available() with valid config while HTTPConnection and
         ServiceClient.call raise -> still True, stubs never hit
  G6-3   tool schemas: tool_schemas single source (8 names), deep copies,
         LedgerProvider == ServiceLedgerProvider == tool_schemas() before
         initialize; initialize merge rules (server empty -> keep 8; server
         custom -> override; _reinitialize empty -> keep; shutdown -> keep)
  G6-4   host order: is_available() -> add_provider() builds routes for 8
         tools -> initialize() -> routes kept -> handle_tool_call returns
         service content; after the service stops -> {"error": ...} string,
         never raises
  G6-5   status path (only is_available + unavailable_reason, no initialize)
  G6-6   module boundary: adapter/tool_schemas.py imports no core/vendor/host+
         net; service_provider has no core/vendor imports; architecture test
         mentions tool_schemas

Run:  python3 tests/acceptance/b8_issues/p1_issue6.py [--json OUT]
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from common import ROOT, Recorder, emit_json, prepare_sys_path  # noqa: E402

prepare_sys_path()

TOOL_NAMES = {
    "memory_search", "memory_add", "memory_supersede", "memory_delete",
    "memory_restore", "memory_duplicates", "memory_decay", "memory_stats",
}
ENV_JSON = "LEDGER_SERVICE_JSON"


def _set_json(path: Path | None, content: str | None = None) -> None:
    if path is None:
        os.environ.pop(ENV_JSON, None)
        return
    os.environ[ENV_JSON] = str(path)
    if content is not None:
        path.write_text(content, encoding="utf-8")


def _provider():
    from adapter.service_provider import ServiceLedgerProvider

    return ServiceLedgerProvider()


def _names(schemas) -> set[str]:
    out = set()
    for s in schemas or []:
        if isinstance(s, dict):
            n = s.get("name") or (s.get("function") or {}).get("name")
            if n:
                out.add(str(n))
    return out


class _HostShim:
    """Replicates host registration order (agent/memory_manager.py:291-344):
    add_provider snapshots provider.get_tool_schemas() into _tool_to_provider
    at registration time; initialize_all never rebuilds routes."""

    def __init__(self) -> None:
        self._providers = []
        self._tool_to_provider: dict[str, object] = {}
        self.rejected_unavailable: list[str] = []

    def add_provider(self, provider) -> None:
        if not provider.is_available():
            self.rejected_unavailable.append(provider.name)
        schemas = list(provider.get_tool_schemas())
        self._providers.append(provider)
        for s in schemas:
            if isinstance(s, dict):
                name = s.get("name") or (s.get("function") or {}).get("name")
                if name:
                    self._tool_to_provider[str(name)] = provider

    def handle_tool_call(self, tool_name: str, args: dict, **kwargs) -> str:
        provider = self._tool_to_provider.get(tool_name)
        if provider is None:
            return json.dumps({"error": f"unknown tool: {tool_name}"}, ensure_ascii=False)
        return provider.handle_tool_call(tool_name, args, **kwargs)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = argv[argv.index("--json") + 1] if "--json" in argv else None
    rec = Recorder("p1_issue6")
    tmp = Path(tempfile.mkdtemp(prefix="b8_i6_"))
    saved_env = os.environ.get(ENV_JSON)

    try:
        import adapter.service_client as sc
        from adapter.service_provider import ServiceLedgerProvider

        # ---- G6-0 prerequisites ---------------------------------------------
        tool_schemas_path = ROOT / "adapter" / "tool_schemas.py"
        has_single_source = tool_schemas_path.is_file()
        has_config_status = hasattr(sc.ServiceClient, "config_status")
        if not has_single_source:
            rec.red("G6-0a", "adapter/tool_schemas.py missing (#6 single source not delivered)")
        else:
            rec.ok("G6-0a", "adapter/tool_schemas.py present")
        if not has_config_status:
            rec.red("G6-0b", "ServiceClient.config_status() missing (#6 config-only availability not delivered)")
        else:
            rec.ok("G6-0b", "ServiceClient.config_status() present")

        # ---- G6-1 availability before initialize -----------------------------
        valid_cases = [
            ("int", json.dumps({"port": 18765})),
            ("str", json.dumps({"port": "18765"})),
            ("padded-str", json.dumps({"port": " 18765 "})),
        ]
        failures = []
        for tag, content in valid_cases:
            p = tmp / f"valid_{tag}.json"
            _set_json(p, content)
            prov = _provider()
            av = prov.is_available()
            reason = prov.unavailable_reason()
            if not (av is True and reason == ""):
                failures.append((tag, av, reason))
        rec.check(
            "G6-1a",
            not failures,
            f"valid configs before initialize -> is_available True + reason '': "
            f"{failures or 'all 3 ok'}",
        )

        invalid_cases: list[tuple[str, str | None, str]] = [
            ("missing", None, "not configured"),
            ("bad-json", "{bad json", "unreadable"),
            ("non-object", "[]", "not a JSON object"),
            ("no-port", json.dumps({"token": "x"}), "port="),
            ("port-null", json.dumps({"port": None}), "port="),
            ("port-zero", json.dumps({"port": 0}), "port="),
            ("port-65536", json.dumps({"port": 65536}), "port="),
            ("port-neg", json.dumps({"port": -1}), "port="),
            ("port-true", json.dumps({"port": True}), "port="),
            ("port-false", json.dumps({"port": False}), "port="),
            ("port-float", json.dumps({"port": 1.5}), "port="),
            ("port-abc", json.dumps({"port": "abc"}), "port="),
            ("port-str0", json.dumps({"port": "0"}), "port="),
            ("port-emptystr", json.dumps({"port": ""}), "port="),
            ("port-str65536", json.dumps({"port": "65536"}), "port="),
        ]
        bad = []
        for tag, content, kind in invalid_cases:
            path = tmp / f"invalid_{tag}.json"
            if content is None:
                if path.exists():
                    path.unlink()
                _set_json(path, None)
            else:
                _set_json(path, content)
            prov = _provider()
            av = prov.is_available()
            reason = prov.unavailable_reason()
            ok = (
                av is False
                and isinstance(reason, str) and reason.strip() != ""
                and str(path) in reason
            )
            # category prefix: "port=" appears for port/no-port cases; missing
            # has no path because there is none on disk yet (only the path in
            # the message is required for the other categories)
            if tag == "missing":
                ok = ok and "not configured" in reason and str(path) in reason
            else:
                ok = ok and kind in reason
            if not ok:
                bad.append((tag, av, reason[:100]))
        rec.check(
            "G6-1b",
            not bad,
            f"invalid configs -> False + non-empty frozen reason: {bad or f'all {len(invalid_cases)} ok'}",
        )
        # invariant: unavailable_reason()=="" <=> is_available() True (both ways)
        inv_bad = []
        for tag, content in valid_cases + [("bad-json", "{bad")]:
            p = tmp / f"inv_{tag}.json"
            _set_json(p, content)
            prov = _provider()
            av, rs = prov.is_available(), prov.unavailable_reason()
            if (rs == "") != bool(av):
                inv_bad.append((tag, av, rs))
        _set_json(None)
        rec.check("G6-1c", not inv_bad, f"invariant unavailable_reason()=='' <=> is_available(): {inv_bad or 'ok'}")

        # ---- G6-2 no network ------------------------------------------------
        p_valid = tmp / "net_valid.json"
        _set_json(p_valid, json.dumps({"port": 18765}))
        orig_http = http.client.HTTPConnection
        orig_call = sc.ServiceClient.call
        hits = {"n": 0}

        class _Boom(http.client.HTTPConnection):
            def __init__(self, *a, **k):
                hits["n"] += 1
                raise AssertionError("is_available() must not open a socket")

        def _boom_call(self, *a, **k):
            hits["n"] += 1
            raise AssertionError("is_available() must not call the service")

        http.client.HTTPConnection = _Boom
        sc.ServiceClient.call = _boom_call
        try:
            prov = _provider()
            av = prov.is_available()
            rs = prov.unavailable_reason()
        finally:
            http.client.HTTPConnection = orig_http
            sc.ServiceClient.call = orig_call
        rec.check(
            "G6-2",
            av is True and rs == "" and hits["n"] == 0,
            f"no network for is_available(): available={av} reason={rs!r} banned_calls={hits['n']}",
        )

        # ---- G6-3 tool schemas single source + merge rules -------------------
        if has_single_source:
            spec = importlib.util.spec_from_file_location("b8_tool_schemas", tool_schemas_path)
            tsm = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(tsm)
            names_ts = _names(getattr(tsm, "TOOL_SCHEMAS", []))
            rec.check(
                "G6-3a",
                names_ts == TOOL_NAMES and len(getattr(tsm, "TOOL_SCHEMAS", [])) == 8
                and callable(getattr(tsm, "tool_schemas", None)),
                f"TOOL_SCHEMAS names={sorted(names_ts)} len={len(getattr(tsm, 'TOOL_SCHEMAS', []))}",
            )
            if callable(getattr(tsm, "tool_schemas", None)):
                a = tsm.tool_schemas()
                if a and isinstance(a[0], dict):
                    a[0]["name"] = "MUTATED"
                    a[0]["__probe__"] = 1
                b = tsm.tool_schemas()
                rec.check(
                    "G6-3b",
                    _names(b) == TOOL_NAMES and all("__probe__" not in s for s in b),
                    f"tool_schemas() returns deep copies (after mutation names={sorted(_names(b))})",
                )
            from adapter.provider import LedgerProvider

            try:
                lp_schemas = LedgerProvider().get_tool_schemas()
            except Exception as exc:  # noqa: BLE001
                lp_schemas = []
                rec.info("G6-3c", f"LedgerProvider() construct failed: {type(exc).__name__}: {exc}")
            sp_schemas = _provider().get_tool_schemas()
            rec.check(
                "G6-3c",
                _names(lp_schemas) == TOOL_NAMES and _names(sp_schemas) == TOOL_NAMES
                and lp_schemas == sp_schemas == tsm.tool_schemas(),
                f"LedgerProvider()==ServiceLedgerProvider()==tool_schemas() before initialize: "
                f"ledger={sorted(_names(lp_schemas))} service={sorted(_names(sp_schemas))}",
            )
        else:
            sp_schemas = _provider().get_tool_schemas()
            rec.check(
                "G6-3c",
                _names(sp_schemas) == TOOL_NAMES,
                f"ServiceLedgerProvider().get_tool_schemas() before initialize: names={sorted(_names(sp_schemas))}",
            )

        # merge rules with a fake client.call
        prov = _provider()
        calls_seen = []

        def _fake_call_factory(result):
            def _call(method, *a, **k):
                calls_seen.append(method)
                return result
            return _call

        prov._client.call = _fake_call_factory({"instance_id": "i1", "tool_schemas": []})
        prov.initialize("s1")
        rec.check(
            "G6-3d",
            _names(prov.get_tool_schemas()) == TOOL_NAMES and prov.unavailable_reason() == "",
            f"initialize with empty server tool_schemas keeps 8 static: {sorted(_names(prov.get_tool_schemas()))}",
        )
        custom = [{"name": "custom_tool", "description": "d", "input_schema": {"type": "object"}}]
        prov._client.call = _fake_call_factory({"instance_id": "i2", "tool_schemas": custom})
        prov.initialize("s1")
        rec.check(
            "G6-3e",
            _names(prov.get_tool_schemas()) == {"custom_tool"},
            f"initialize with non-empty server tool_schemas overrides: {sorted(_names(prov.get_tool_schemas()))}",
        )
        prov._client.call = _fake_call_factory({"instance_id": "i3", "tool_schemas": []})
        ok_re = prov._reinitialize()
        rec.check(
            "G6-3f",
            bool(ok_re) and _names(prov.get_tool_schemas()) == {"custom_tool"},
            f"_reinitialize with empty server schemas keeps current: ok={ok_re} names={sorted(_names(prov.get_tool_schemas()))}",
        )
        prov._client.call = _fake_call_factory({"ok": True})
        prov.shutdown()
        rec.check(
            "G6-3g",
            len(list(prov.get_tool_schemas())) == 1 and _names(prov.get_tool_schemas()) == {"custom_tool"},
            f"shutdown() keeps schemas: names={sorted(_names(prov.get_tool_schemas()))}",
        )
        out_after_shutdown = prov.handle_tool_call("memory_search", {"query": "x"})
        rec.check(
            "G6-3h",
            isinstance(out_after_shutdown, str)
            and "error" in json.loads(out_after_shutdown)
            and "not initialized" in json.loads(out_after_shutdown).get("error", ""),
            f"handle_tool_call after shutdown -> error string: {out_after_shutdown[:90]}",
        )

        # ---- G6-4 host order with a real loopback service --------------------
        from service.server import create_server, serve

        svc_dir = tmp / "svc"
        svc_dir.mkdir(parents=True)
        old_env = {k: os.environ.get(k) for k in ("HERMES_MEMORY_DB", "HERMES_MEMORY_HOME")}
        os.environ["HERMES_MEMORY_DB"] = str(svc_dir / "ledger.db")
        os.environ["HERMES_MEMORY_HOME"] = str(svc_dir)
        httpd, state = create_server(port=0, state_dir=svc_dir)
        thread = threading.Thread(target=serve, args=(httpd, state), daemon=True)
        thread.start()
        try:
            _set_json(svc_dir / "service.json")
            prov = _provider()
            avail = prov.is_available()
            host = _HostShim()
            host.add_provider(prov)
            routes_before = set(host._tool_to_provider)
            rec.check(
                "G6-4a",
                avail is True and routes_before == TOOL_NAMES,
                f"host order: is_available={avail} rejected={host.rejected_unavailable} "
                f"routes_after_add={len(routes_before)}/8",
            )
            prov.initialize("b8host", hermes_home=str(svc_dir), platform="cli",
                            agent_context="primary", agent_workspace="hermes",
                            cwd=str(svc_dir), resumed=False, message_count=0)
            routes_after = set(host._tool_to_provider)
            rec.check(
                "G6-4b",
                routes_after == TOOL_NAMES and {"memory_search", "memory_add"} <= routes_after,
                f"routes after initialize: {len(routes_after)}/8",
            )
            call_before_init = _provider().handle_tool_call("memory_search", {"query": "x"})
            parsed_pre = json.loads(call_before_init)
            rec.check(
                "G6-4c",
                isinstance(call_before_init, str) and "error" in parsed_pre,
                f"handle_tool_call before initialize -> error string: {call_before_init[:90]}",
            )
            out = host.handle_tool_call("memory_search", {"query": "部署 脚本 日志"})
            try:
                parsed = json.loads(out) if isinstance(out, str) else {}
            except Exception:
                parsed = {}
            routed_ok = (
                isinstance(out, str)
                and isinstance(parsed, dict)
                and "error" not in parsed
                and "count" in parsed and "build_ms" in parsed
            )
            rec.check(
                "G6-4d",
                routed_ok,
                f"memory_search via host route returned service content: {str(out)[:110]}",
            )
            # cross-check the service tool.call content directly
            cl = sc.ServiceClient(svc_dir / "service.json")
            direct = cl.call("tool.call", prov._instance, {"tool": "memory_search", "args": {"query": "部署"}})
            rec.check(
                "G6-4e",
                isinstance(direct, dict) and isinstance(direct.get("content"), str),
                f"direct tool.call works through the same instance: keys={sorted(direct)}",
            )
            prov.shutdown()
        finally:
            try:
                httpd.shutdown()
                thread.join(timeout=5)
            except Exception:
                pass
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # service is gone: call must degrade to an {"error": ...} string
        _set_json(svc_dir / "service.json", json.dumps({"port": 1}))
        prov2 = _provider()
        pre_err = prov2.handle_tool_call("memory_search", {"query": "x"})
        prov2._shared = None
        try:
            dead = json.loads(pre_err) if isinstance(pre_err, str) else {}
        except Exception:
            dead = {}
        rec.check(
            "G6-4f",
            isinstance(pre_err, str) and "error" in dead,
            f"provider with unreachable service -> error JSON string, no raise: {str(pre_err)[:100]}",
        )
        # host call with dead service via an initialized-then-dead provider
        prov_dead = _provider()
        prov_dead._client = sc.ServiceClient(tmp / "definitely_missing.json")
        out_dead = prov_dead.handle_tool_call("memory_search", {"query": "x"})
        rec.check(
            "G6-4g",
            isinstance(out_dead, str) and "error" in json.loads(out_dead),
            f"handle_tool_call with missing service config degrades: {out_dead[:100]}",
        )

        # ---- G6-5 status path ------------------------------------------------
        p_ok = tmp / "status_ok.json"
        _set_json(p_ok, json.dumps({"port": 18765}))
        prov = _provider()
        st_ok = (prov.is_available(), prov.unavailable_reason())
        p_bad = tmp / "status_bad.json"
        _set_json(p_bad, "{oops")
        prov = _provider()
        st_bad = (prov.is_available(), prov.unavailable_reason())
        _set_json(None)
        rec.check(
            "G6-5",
            st_ok == (True, "") and st_bad[0] is False
            and isinstance(st_bad[1], str) and st_bad[1].strip() != "",
            f"status path (no initialize): valid={st_ok} invalid=({st_bad[0]}, {st_bad[1][:70]!r})",
        )

        # ---- G6-6 module boundary --------------------------------------------
        prov_src = (ROOT / "adapter" / "service_provider.py").read_text(encoding="utf-8", errors="ignore")
        bad_imports = [
            ln.strip() for ln in prov_src.splitlines()
            if ln.strip().startswith(("import core", "from core", "import vendor", "from vendor"))
        ]
        if has_single_source:
            tsrc = tool_schemas_path.read_text(encoding="utf-8", errors="ignore")
            tbad = [
                ln.strip() for ln in tsrc.splitlines()
                if ln.strip().startswith(("import ", "from "))
                and any(tok in ln for tok in ("core", "vendor", "agent", "service", "http", "socket"))
            ]
        else:
            tbad = []
        arch_path = ROOT / "tests" / "test_architecture.py"
        arch_txt = arch_path.read_text(encoding="utf-8", errors="ignore") if arch_path.exists() else ""
        rec.check(
            "G6-6",
            not bad_imports and not tbad and "tool_schemas" in arch_txt,
            f"module boundary: service_provider core/vendor imports={bad_imports} "
            f"tool_schemas forbidden imports={tbad} arch_test_mentions_tool_schemas={'tool_schemas' in arch_txt}",
        )
    finally:
        if saved_env is None:
            os.environ.pop(ENV_JSON, None)
        else:
            os.environ[ENV_JSON] = saved_env

    payload = {"probe": "p1_issue6", "rows": rec.rows}
    _p, fails, _red, _info = rec.summary()
    emit_json(json_out, payload)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
