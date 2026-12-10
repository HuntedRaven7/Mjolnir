#!/usr/bin/env python3
"""Prove the BuildStream cache survives a chunked OCI push and pull."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bst-cache-oci.sh"

ORAS_STUB = r'''#!/usr/bin/env bash
set -eu
cmd="$1"; shift
case "$cmd" in
  login) exit 0 ;;
  push)
    shift
    for spec in "$@"; do
      cp "${spec%%:*}" "$REGISTRY_DIR/"
    done
    ;;
  pull)
    shift
    out=.
    while [ "$#" -gt 0 ]; do
      if [ "$1" = -o ]; then out="$2"; shift 2; else shift; fi
    done
    cp "$REGISTRY_DIR"/* "$out/"
    ;;
  *) exit 2 ;;
esac
'''


def run_script(action: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), action], cwd=ROOT, env=env,
                          text=True, capture_output=True)


def main() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        bindir = work / "bin"
        bindir.mkdir()
        registry = work / "registry"
        registry.mkdir()
        oras = bindir / "oras"
        oras.write_text(ORAS_STUB)
        oras.chmod(0o755)
        marker = os.urandom(60000)

        source = work / "cache-in"
        (source / "cas").mkdir(parents=True)
        (source / "cas" / "artifact").write_bytes(marker)

        env = {**os.environ,
               "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
               "BST_CACHE_REF": "ghcr.io/example/mjolnir-cache",
               "BST_CACHE_CHUNK_SIZE": "4K",
               "REGISTRY_DIR": str(registry)}
        pushed = run_script("push", {**env, "BST_CACHE_DIR": str(source)})
        if pushed.returncode != 0:
            errors.append(f"chunked push failed: {pushed.stderr.strip()}")
        parts = sorted(p.name for p in registry.glob("cache-part-*"))
        if len(parts) < 2:
            errors.append(f"cache was not split into multiple parts: {parts}")

        restored = work / "cache-out"
        pulled = run_script("pull", {**env, "BST_CACHE_DIR": str(restored)})
        if pulled.returncode != 0:
            errors.append(f"chunked pull failed: {pulled.stderr.strip()}")
        target = restored / "cas" / "artifact"
        if not target.is_file() or target.read_bytes() != marker:
            errors.append("cache contents did not survive the chunked round trip")

    if errors:
        print("Cache chunk check FAILED:", file=__import__("sys").stderr)
        for error in errors:
            print(f"  - {error}", file=__import__("sys").stderr)
        return 1
    print("Cache chunk check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
