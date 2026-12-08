#!/usr/bin/env python3
"""Behaviour proof for the release image verifier."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify-image.sh"
IMAGE = "ghcr.io/huntedraven7/mjolnir:testing"
DIGEST = "sha256:" + "a" * 64

errors: list[str] = []

with tempfile.TemporaryDirectory() as tmp:
    bindir = Path(tmp) / "bin"
    bindir.mkdir()
    log = Path(tmp) / "cosign.args"
    (bindir / "cosign").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    (bindir / "skopeo").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "{DIGEST}"\n')
    for fake in bindir.iterdir():
        fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "GITHUB_REPOSITORY_OWNER": "HuntedRaven7"}
    result = subprocess.run(["bash", str(SCRIPT), IMAGE, DIGEST],
                            capture_output=True, text=True, env=env)
    if result.returncode != 0:
        errors.append(f"verifier failed on a good image: {result.stderr.strip()}")
    args = log.read_text() if log.exists() else ""
    if f"@sha256:" in args:
        errors.append("verifier still uses a digest ref for cosign")
    if IMAGE not in args:
        errors.append(f"verifier did not use the image tag: {args[:200]!r}")
    for needle in ("PASS: image signature", "PASS: legacy .sig tag present",
                   "PASS: SPDX SBOM attestation"):
        if needle not in result.stdout:
            errors.append(f"missing {needle}")

    (bindir / "skopeo").write_text('#!/bin/sh\nprintf "%s\\n" "sha256:' + 'b' * 64 + '"\n')
    (bindir / "skopeo").chmod(0o755)
    bad = subprocess.run(["bash", str(SCRIPT), IMAGE, DIGEST],
                         capture_output=True, text=True, env=env)
    if bad.returncode == 0 or "expected" not in bad.stderr:
        errors.append("verifier accepted a mismatched digest")

text = SCRIPT.read_text()
if 'install-tools' not in (ROOT / ".github/workflows/build.yml").read_text():
    errors.append("workflow does not install skopeo")

if errors:
    print("Image verifier check FAILED:", file=__import__("sys").stderr)
    for error in errors:
        print(f"  - {error}", file=__import__("sys").stderr)
    raise SystemExit(1)
print("Image verifier check OK")
