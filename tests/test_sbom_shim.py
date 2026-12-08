#!/usr/bin/env python3
"""Prove the SBOM bst shim handles a multi-word PODMAN command."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHIM = ROOT / "scripts" / "sbom-bin" / "bst"

errors: list[str] = []
text = SHIM.read_text()
if 'read -r -a podman_cmd' not in text:
    errors.append("shim does not split PODMAN into words")

with tempfile.TemporaryDirectory() as home:
    bindir = Path(home) / "bin"
    bindir.mkdir()
    (bindir / "sudo").write_text('#!/bin/sh\ncmd="$1"; shift; exec "$cmd" "$@"\n')
    (bindir / "podman").write_text('#!/bin/sh\nprintf "%s\n" "$*"\n')
    for fake in bindir.iterdir():
        fake.chmod(0o755)
    env = {**os.environ, "PODMAN": "sudo podman", "BST2_IMAGE": "test-image",
           "HOME": home, "PATH": f"{bindir}:{os.environ['PATH']}"}
    result = subprocess.run(["bash", str(SHIM), "show", "oci/mjolnir.bst"],
                            capture_output=True, text=True, env=env, cwd=ROOT)
    if result.returncode != 0:
        errors.append(f"shim failed: {result.stderr.strip()}")
    elif not result.stdout.startswith("run --rm "):
        errors.append(f"PODMAN was not word-split: {result.stdout[:120]!r}")

if errors:
    print("SBOM shim check FAILED:", file=__import__("sys").stderr)
    for error in errors:
        print(f"  - {error}", file=__import__("sys").stderr)
    raise SystemExit(1)
print("SBOM shim check OK")
