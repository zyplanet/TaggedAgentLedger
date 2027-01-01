"""Build the Rust scoring kernel into ``vendor/ledger_core_rs/``.

The crate lives in ``native/ledger-core-rs`` (Cargo.toml + src/) and is built
with maturin as a single abi3-py311 artifact, so one ``.pyd``/``.so`` covers
every CPython >= 3.11 interpreter and the installed plugin needs neither a
Rust toolchain nor cargo at runtime (contract batch6 §7.1).

Usage:
    python3 tools/build_rust.py [--maturin PATH] [--keep-wheel]

Requires ``maturin`` (``uv tool install maturin`` or ``pip install maturin``)
and a Rust toolchain; ``pyo3`` is pulled from the local cargo cache when it is
already there.  Output:

    vendor/ledger_core_rs/ledger_core_rs.abi3.pyd   (Windows)
    vendor/ledger_core_rs/ledger_core_rs.abi3.so    (POSIX)

``target/``, wheels and any build scratch stay out of git; only the artifact
is committed (see NOTES.md "Rust kernel").
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NATIVE = ROOT / "native" / "ledger-core-rs"
OUT_DIR = ROOT / "vendor" / "ledger_core_rs"
ARTIFACT_STEM = "ledger_core_rs.abi3"
SUFFIX = ".pyd" if os.name == "nt" else ".so"


def find_maturin(explicit: str | None) -> str:
    for cand in (explicit, os.environ.get("MATURIN"), "maturin"):
        if not cand:
            continue
        resolved = shutil.which(str(cand))
        if resolved:
            return resolved
    raise SystemExit(
        "build_rust: maturin not found. Install it (e.g. `uv tool install maturin`) "
        "or pass --maturin PATH / set MATURIN."
    )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def extract_module(wheel: Path) -> Path:
    """Return the extension module file inside a built wheel."""
    with zipfile.ZipFile(wheel) as zf:
        for name in zf.namelist():
            base = name.rsplit("/", 1)[-1]
            if base.startswith("ledger_core_rs") and base.endswith((".pyd", ".so")):
                out = Path(tempfile.mkdtemp(prefix="ledger_core_rs_wheel_")) / base
                with zf.open(name) as src, out.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                return out
    raise SystemExit(f"build_rust: no extension module in wheel {wheel.name}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--maturin", default=None)
    ap.add_argument("--keep-wheel", action="store_true")
    args = ap.parse_args(argv)

    maturin = find_maturin(args.maturin)
    manifest = NATIVE / "Cargo.toml"
    if not manifest.exists():
        raise SystemExit(f"build_rust: missing {manifest}")
    wheels = Path(tempfile.mkdtemp(prefix="ledger_core_rs_wheels_"))
    cmd = [
        maturin,
        "build",
        "--release",
        "--manifest-path",
        str(manifest),
        "--out",
        str(wheels),
    ]
    print("build_rust:", " ".join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(ROOT))
    if proc.returncode != 0:
        return proc.returncode
    built = sorted(wheels.glob("*.whl"))
    if not built:
        raise SystemExit("build_rust: maturin produced no wheel")
    module = extract_module(built[-1])
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # One artifact per platform: drop a stale module of the other suffix so the
    # vendor directory never ships two ABI candidates.
    for old in OUT_DIR.glob("ledger_core_rs*"):
        if old.suffix in (".pyd", ".so") and old.name != ARTIFACT_STEM + SUFFIX:
            old.unlink()
    target = OUT_DIR / (ARTIFACT_STEM + SUFFIX)
    shutil.copyfile(module, target)
    shutil.rmtree(module.parent, ignore_errors=True)
    if not args.keep_wheel:
        shutil.rmtree(wheels, ignore_errors=True)
    size = target.stat().st_size
    digest = sha256_file(target)
    # Contract A8: the artifact hash is pinned next to it and travels with
    # vendor/** (tests verify the file against this line).
    sums = OUT_DIR / "SHA256SUMS"
    # M1: always LF bytes (never text mode with platform newlines) so
    # `sha256sum -c` works on MSYS/Linux; no CR in the committed file.
    payload = f"{digest}  {target.name}\n".encode("utf-8")
    assert b"\r" not in payload
    sums.write_bytes(payload)
    print(f"build_rust: wrote {target.relative_to(ROOT)} ({size} bytes)")
    print(f"build_rust: wrote {sums.relative_to(ROOT)}")
    print(f"build_rust: sha256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
