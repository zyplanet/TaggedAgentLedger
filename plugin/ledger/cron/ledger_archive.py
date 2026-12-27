"""Zero-model cron job body: archive one day of Hermes messages into the ledger.

Contract 3 §3.1 (single writer): this script is a THIN CLIENT. It never opens
``ledger.db`` and never imports the store — it POSTs ``maintenance.archive`` to
the running ledger service (``python -m service run``), which performs the
archive + obs maintenance inside the service process and returns the report.
If the service is not running the script fails loudly (exit 1) instead of
writing the DB behind the service's back.

Environment (all optional except the store path, which uses the usual
``HERMES_MEMORY_DB`` / ``HERMES_MEMORY_HOME`` rules for the service process):

    LEDGER_SERVICE_JSON             path to the service's service.json
    LEDGER_ARCHIVE_ROOT             Hermes root holding state.db + profiles/ (default: derived from HERMES_HOME)
    LEDGER_ARCHIVE_LOOKBACK_HOURS   rolling window [now-Nh, now) in hours (default: 72; bad values fall back)
    LEDGER_ARCHIVE_DATE             fixed UTC day YYYY-MM-DD for drills (overrides the rolling window)
    LEDGER_ARCHIVE_REPORT_DIR       where the markdown report goes (default: <root>/hermes-memory-reports)
    LEDGER_ARCHIVE_DRY_RUN=1        report only
    LEDGER_ARCHIVE_PROFILES         comma separated profile filter
    LEDGER_SERVICE_TIMEOUT_S        HTTP timeout for the maintenance call (default 300)

Exit codes: 0 ok, 2 reconciliation mismatch, 1 unexpected error / service down.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_ROOT = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "hermes"
DEFAULT_LOOKBACK_HOURS = 72.0


def hermes_root() -> Path:
    override = os.environ.get("LEDGER_ARCHIVE_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    raw = os.environ.get("HERMES_HOME", "").strip()
    home = Path(raw or DEFAULT_ROOT).expanduser()
    if home.parent.name == "profiles":
        return home.parent.parent  # HERMES_HOME = <root>/profiles/<name>
    if (home / "state.db").is_file() or (home / "profiles").is_dir():
        return home
    if raw:
        return home
    return DEFAULT_ROOT


def service_json_path() -> Path:
    override = os.environ.get("LEDGER_SERVICE_JSON", "").strip()
    if override:
        return Path(override).expanduser()
    home = os.environ.get("HERMES_MEMORY_HOME", "").strip()
    base = Path(home).expanduser() if home else (
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "hermes-memory"
    )
    return base / "service.json"


def day_window(day: str) -> tuple[float, float]:
    """UTC day [00:00, next 00:00) as epoch seconds."""
    y, m, d = (int(x) for x in str(day)[:10].split("-"))
    start = datetime(y, m, d, tzinfo=timezone.utc).timestamp()
    return start, start + 86400.0


def env_lookback_hours() -> tuple[float, str | None]:
    raw = os.environ.get("LEDGER_ARCHIVE_LOOKBACK_HOURS", "").strip()
    if not raw:
        return DEFAULT_LOOKBACK_HOURS, None
    try:
        value = float(raw)
        if value != value or value <= 0:
            raise ValueError(raw)
        return value, None
    except ValueError:
        return DEFAULT_LOOKBACK_HOURS, (
            f"invalid lookback hours {raw!r}; using {DEFAULT_LOOKBACK_HOURS:g}h"
        )


def lookback_window(hours: float) -> tuple[float, float]:
    until = time.time()
    return until - hours * 3600.0, until


def _call_maintenance(params: dict) -> dict:
    sj = service_json_path()
    try:
        info = json.loads(sj.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"ledger service not reachable (no service.json at {sj}: {type(exc).__name__}); "
            "refusing to open ledger.db from the cron script"
        ) from exc
    port = int(info.get("port") or 0)
    token = str(info.get("token") or "")
    if not port:
        raise RuntimeError(f"service.json at {sj} has no port")
    body = json.dumps(
        {"id": uuid.uuid4().hex, "instance": "", "params": params},
        ensure_ascii=False,
    ).encode("utf-8")
    timeout = float(os.environ.get("LEDGER_SERVICE_TIMEOUT_S") or 300)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(
            "POST",
            "/v1/maintenance.archive",
            body=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8") or "{}")
    finally:
        conn.close()
    if resp.status != 200 or not payload.get("ok"):
        raise RuntimeError(f"maintenance.archive rejected ({resp.status}): {payload.get('error')}")
    return payload.get("result") or {}


def main() -> int:
    root = hermes_root()
    day = os.environ.get("LEDGER_ARCHIVE_DATE", "").strip() or None
    dry_run = os.environ.get("LEDGER_ARCHIVE_DRY_RUN", "").strip() in ("1", "true", "yes")
    profiles = [p.strip() for p in os.environ.get("LEDGER_ARCHIVE_PROFILES", "").split(",") if p.strip()]
    report_dir = Path(
        os.environ.get("LEDGER_ARCHIVE_REPORT_DIR", "").strip()
        or (root / "hermes-memory-reports")
    )
    warning: str | None = None
    if day:
        since, until = day_window(day)
        window_mode, lookback_hours = "date", None
        label = str(day)[:10]
    else:
        lookback_hours, warning = env_lookback_hours()
        since, until = lookback_window(lookback_hours)
        window_mode = "lookback"
        label = f"lookback-{lookback_hours:g}h"
    result = _call_maintenance(
        {
            "hermes_root": str(root),
            "since": since,
            "until": until,
            "dry_run": dry_run,
            "profiles": profiles or [],
            "window_mode": window_mode,
            "lookback_hours": lookback_hours,
            "warning": warning,
        }
    )
    report = result["report"]
    db_path = result.get("db_path") or "?"
    obs_note = result.get("obs_note") or ""
    out_path = report_dir / f"archive-{label}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(str(result.get("markdown") or ""), encoding="utf-8")
    totals = report["totals"]
    note = f" warning={warning}" if warning else ""
    print(
        f"ledger archive {label} (window {window_mode} {report['window']['since']} → {report['window']['until']}): "
        f"sessions={report['sessions_in_window']} inserted={totals['inserted']} "
        f"skipped_live_written={totals['skipped_live_written']} "
        f"skipped_compressed={totals['skipped_compressed']} skipped_empty={totals['skipped_empty']} "
        f"reconciled={report['reconciled']} dry_run={report['dry_run']} "
        f"store={db_path} report={out_path}{note} {obs_note}"
    )
    return 0 if report["reconciled"] else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - cron job: one readable line, non-zero exit
        print(f"ledger archive failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
