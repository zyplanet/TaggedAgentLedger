"""Zero-model cron job body: archive one day of Hermes messages into the ledger.

Hermes cron supports a pure-script job (``no_agent=True`` + ``script=``): the
scheduler runs this file directly and delivers stdout verbatim — no agent, no
model, no tokens. Register it in an isolated home with::

    create_job(prompt=None, schedule="0 3 * * *", name="ledger-archive",
               script=<abs path to this file>, no_agent=True,
               workdir=<install root>, deliver="local")

Environment (all optional except the store path, which uses the usual
``HERMES_MEMORY_DB`` / ``HERMES_MEMORY_HOME`` rules):

    LEDGER_ARCHIVE_ROOT         Hermes root holding state.db + profiles/ (default: derived from HERMES_HOME)
    LEDGER_ARCHIVE_LOOKBACK_HOURS  rolling window [now-Nh, now) in hours (default: 72; bad values fall back)
    LEDGER_ARCHIVE_DATE         fixed UTC day YYYY-MM-DD for drills (overrides the rolling window)
    LEDGER_ARCHIVE_REPORT_DIR   where the markdown report goes (default: <root>/hermes-memory-reports)
    LEDGER_ARCHIVE_DRY_RUN=1    report only
    LEDGER_ARCHIVE_PROFILES     comma separated profile filter

Exit codes: 0 ok, 2 reconciliation mismatch, 1 unexpected error.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _find_root() -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "core" / "store.py").is_file() and (
            candidate / "adapter" / "archiver.py"
        ).is_file():
            return candidate
    raise RuntimeError(f"ledger core/adapter not found next to {here}")


_ROOT = _find_root()
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapter.archiver import (  # noqa: E402
    archive,
    day_window,
    env_lookback_hours,
    lookback_window,
    render_markdown,
)
from core.paths import resolve_db_path  # noqa: E402
from core.store import LedgerStore  # noqa: E402

DEFAULT_ROOT = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "hermes"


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
        # An explicit HERMES_HOME with no state.db yet is a (new / isolated) root:
        # never fall back to the real machine root (A04).
        return home
    return DEFAULT_ROOT


def _obs_maintenance(dry_run: bool) -> str:
    """obs rollup + retention after the archive (own try/except: never affects it)."""
    if dry_run:
        return "obs skipped (dry_run)"
    try:
        from core.obs.store import ObsStore, resolve_obs_path

        path = resolve_obs_path()
        if not path.exists():
            return "obs skipped (no sidecar)"
        from core.obs.rollup import maintenance

        store = ObsStore(path)
        try:
            out = maintenance(store)
        finally:
            store.close()
        note = (
            f"obs rolled={len(out.get('rolled', []))} errors={len(out.get('errors', []))} "
            f"size={out.get('size_bytes', 0)}"
        )
        if out.get("errors"):
            note += " err=" + "; ".join(str(e) for e in out["errors"])[:200]
        return note
    except Exception as exc:  # E9: cron exit code and output never depend on obs
        return f"obs maintenance failed: {type(exc).__name__}: {exc}"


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
    store = LedgerStore()
    try:
        report = archive(
            store,
            root,
            since=since,
            until=until,
            dry_run=dry_run,
            profiles=profiles or None,
            window_mode=window_mode,
            lookback_hours=lookback_hours,
            warning=warning,
        )
        db_path = store.path
    finally:
        store.close()
    obs_note = _obs_maintenance(dry_run)
    out_path = report_dir / f"archive-{label}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_markdown(report), encoding="utf-8")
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
