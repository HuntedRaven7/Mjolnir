#!/usr/bin/env python3
"""Test that CI release builds fail closed without real Secure Boot keys."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci-secureboot-keys.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
NAMES = ("MJOLNIR_DB_KEY", "MJOLNIR_DB_CRT", "MJOLNIR_VENDOR_KEY", "MJOLNIR_VENDOR_CRT")


def run(keydir: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {name: "" for name in NAMES}
    base.update(env)
    return subprocess.run(
        [str(SCRIPT), str(keydir)], env={**os.environ, **base},
        capture_output=True, text=True,
    )


def key_pair(tmp: Path) -> tuple[str, str]:
    key, crt = tmp / "key.pem", tmp / "crt.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(crt), "-days", "1",
         "-subj", "/CN=Test Real Key"],
        check=True, capture_output=True,
    )
    return key.read_text(), crt.read_text()


def main() -> int:
    errors: list[str] = []
    workflow = WORKFLOW.read_text()
    block = workflow.split("      - name: Install release Secure Boot keys\n", 1)
    if len(block) != 2:
        errors.append("build.yml has no release Secure Boot key step")
    else:
        step = block[1].split("      - name:", 1)[0]
        if "if: github.event_name != 'pull_request'" not in step:
            errors.append("release key step is not limited to non-PR builds")
        for name in NAMES:
            if f"${{{{ secrets.{name} }}}}" not in step:
                errors.append(f"release key step does not read {name}")

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        key, crt = key_pair(tmpdir)
        good = dict(zip(NAMES, (key, crt, key, crt)))
        keydir = tmpdir / "keys"
        result = run(keydir, **good)
        if result.returncode != 0:
            errors.append(f"valid release keys rejected: {result.stderr.strip()}")
        for name in ("DB.key", "DB.crt", "VENDOR.key", "VENDOR.crt"):
            path = keydir / name
            if not path.is_file() or path.stat().st_mode & 0o077:
                errors.append(f"{name} was not written with mode 0600")

        for name in NAMES:
            missing = dict(good)
            missing[name] = ""
            result = run(tmpdir / f"missing-{name}", **missing)
            if result.returncode == 0 or "missing CI secret" not in result.stderr:
                errors.append(f"missing {name} did not fail closed")

        bad = dict(good)
        bad["MJOLNIR_DB_CRT"] = "not a certificate"
        result = run(tmpdir / "bad-cert", **bad)
        if result.returncode == 0 or "not a valid certificate" not in result.stderr:
            errors.append("invalid certificate was accepted")

    if errors:
        print("CI Secure Boot key checks FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("CI Secure Boot key checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
