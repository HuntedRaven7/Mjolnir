#!/usr/bin/env python3
"""Verify committed binaries and the vendored kured manifest against versions.yml."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSIONS = ROOT / "include/versions.yml"
PINS = (
    ("amd64", ROOT / "files/varlink/varlink-httpd-amd64"),
    ("arm64", ROOT / "files/varlink/varlink-httpd-arm64"),
)


def pin(text: str, name: str) -> str | None:
    m = re.search(rf'^\s*{re.escape(name)}:\s*"([^"]*)"', text, re.MULTILINE)
    return m.group(1) if m else None


def check_kured_pins(versions: str) -> list[str]:
    """The vendored manifest header and image must match the recorded pins."""
    errors: list[str] = []
    manifest = (ROOT / "plugins/console/manifests/kured.yaml").read_text()
    header = "\n".join(line for line in manifest.splitlines() if line.startswith("#"))
    image = next((line.strip() for line in manifest.splitlines()
                  if line.strip().startswith("image: ghcr.io/kubereboot/kured@")), "")
    version = pin(versions, "kured-version")
    upstream = pin(versions, "kured-manifest-sha256")
    digest = pin(versions, "kured-image-digest")
    if not version or f"/{version}/kured-{version}-combined.yaml" not in header:
        errors.append(f"kured.yaml header does not match kured-version {version!r}")
    if not upstream or f"upstream sha256: {upstream}" not in header:
        errors.append(f"kured.yaml sha256 does not match kured-manifest-sha256 {upstream!r}")
    if not digest or image != f"image: ghcr.io/kubereboot/kured@{digest}":
        errors.append(f"kured.yaml image does not match kured-image-digest {digest!r}")
    return errors


def main() -> int:
    text = VERSIONS.read_text()
    errors: list[str] = []
    for arch, binary in PINS:
        m = re.search(rf'varlink-httpd-{arch}-sha256:\s*"([0-9a-f]{{64}})"', text)
        if not m:
            errors.append(f"no varlink-httpd {arch} sha256 in include/versions.yml")
            continue
        actual = hashlib.sha256(binary.read_bytes()).hexdigest()
        if actual != m.group(1):
            errors.append(
                f"varlink-httpd {arch} checksum mismatch: expected {m.group(1)}, got {actual}"
            )
    errors.extend(check_kured_pins(text))
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("Pins OK (binaries, kured)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
