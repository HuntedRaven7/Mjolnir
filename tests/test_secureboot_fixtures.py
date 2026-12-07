#!/usr/bin/env python3
"""Static checks for the published Secure Boot unlock fixtures.

Only checks the contract downstream consumers rely on: stable URL, asset
names, sha256 pinning, CI gating, and absence of private keys in the repo.
The fixtures themselves are generated and verified in CI.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = ("https://github.com/HuntedRaven7/Mjolnir/releases/download/"
            "secureboot-fixtures-v1")
ASSETS = ("OVMF_VARS.enrolled.fd", "uki-signed.efi", "uki-unknown.efi")


def _missing_fixture_gate_errors() -> list[str]:
    """Run the harness's real missing-fixture branch with empty fixtures."""
    lines = read("testsuite/boot/test-boot.sh").splitlines()
    start = next(i for i, line in enumerate(lines)
                 if line.startswith("secureboot_cases() {"))
    end = next(i for i, line in enumerate(lines) if i > start and line == "}")
    config = next(i for i, line in enumerate(lines)
                  if line.startswith("FIXTURE_DIR="))
    need_line = next(i for i, line in enumerate(lines)
                     if line.startswith("need()"))
    snippet = "\n".join(
        lines[:need_line + 1] + lines[config:config + 6] + lines[start:end + 1]
        + ["secureboot_cases"]
    )
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            **os.environ,
            "RUNNER_TEMP": tmp,
            "FIXTURE_DIR": f"{tmp}/fixtures",
            "SIGNED_LOG": f"{tmp}/signed.log",
            "UNKNOWN_LOG": f"{tmp}/unknown.log",
        }
        env.pop("MJOLNIR_ALLOW_MISSING_FIXTURES", None)
        strict = subprocess.run(
            ["bash", "-c", snippet], env=env, capture_output=True, text=True
        )
        if strict.returncode == 0:
            errors.append("missing fixtures did not fail the harness by default")
        if "missing Secure Boot fixtures" not in strict.stderr:
            errors.append("strict failure did not name the missing fixtures")
        if Path(env["SIGNED_LOG"]).exists():
            errors.append("strict failure still wrote a SKIP log")
        env["MJOLNIR_ALLOW_MISSING_FIXTURES"] = "1"
        skipped = subprocess.run(
            ["bash", "-c", snippet], env=env, capture_output=True, text=True
        )
        if skipped.returncode != 0:
            errors.append(f"opt-out exit {skipped.returncode}: {skipped.stderr}")
        signed_log = Path(env["SIGNED_LOG"])
        if not signed_log.exists() or "SKIP:" not in signed_log.read_text():
            errors.append("opt-out did not write SKIP logs")
    return errors


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def main() -> int:
    errors: list[str] = []
    errors.extend(_missing_fixture_gate_errors())

    versions = read("include/versions.yml")
    if not re.search(r'virt-firmware-version:\s*"[0-9.]+"', versions):
        errors.append("virt-firmware version is not pinned in include/versions.yml")
    if not re.search(r'virt-firmware-wheel-sha256:\s*"[0-9a-f]{64}"', versions):
        errors.append("virt-firmware wheel sha256 is not pinned in include/versions.yml")

    gen = read("scripts/gen-secureboot-fixtures.sh")
    if "sha256sum -c" not in gen:
        errors.append("fixture generator does not verify the tool sha256")
    if 'compgen -G "$OUT/*.key"' not in gen:
        errors.append("fixture generator does not reject private keys in its output")
    if not all(f in gen for f in ("VENDOR.crt", "DEBUG.crt", "UNKNOWN_PCR.pub")):
        errors.append("fixture generator is missing a required public key or cert")

    pub = read("scripts/publish-secureboot-fixtures.sh")
    if 'TAG="secureboot-fixtures-v1"' not in pub or "releases/download/${TAG}" not in pub:
        errors.append("publish script does not use the stable release URL base")
    if "--clobber" not in pub:
        errors.append("publish script does not replace assets in place")
    if not all(f in pub for f in ASSETS):
        errors.append("publish script does not upload all three fixtures")

    workflow = read(".github/workflows/build.yml")
    if "publish-fixtures:" not in workflow or "needs: image" not in workflow:
        errors.append("build.yml has no publish-fixtures job after the image build")
    publish_block = workflow.split("publish-fixtures:", 1)[1].split("\n  validate-arm64:", 1)[0]
    if "if: github.event_name != 'pull_request'" not in publish_block:
        errors.append("fixtures would be published from a pull request run")
    if "contents: write" not in publish_block:
        errors.append("publish job cannot write the release")
    generate_block = workflow.split("      - name: Generate Secure Boot fixtures", 1)[1]
    generate_block = generate_block.split("      - name: Upload Secure Boot fixtures", 1)[0]
    if "if:" in generate_block:
        errors.append("fixture generation must run on PRs so the image gate exercises it")
    provision_block = workflow.split("      - name: Provision Secure Boot fixtures", 1)[1]
    provision_block = provision_block.split("      # The install checks", 1)[0]
    if "fixtures-out" not in provision_block:
        errors.append("the image gate does not use this build's generated fixtures")
    if "FIXTURE_BASE_URL" in provision_block:
        errors.append("the image gate must not consume stale release fixtures")
    if "SHA256SUMS" not in provision_block or "sha256sum -c" not in provision_block:
        errors.append("generated fixtures are not verified against SHA256SUMS")

    docs = read("docs/SECUREBOOT-FIXTURES.md")
    if BASE_URL not in docs or not all(f in docs for f in ASSETS):
        errors.append("fixture docs do not document the stable URLs")

    boot = read("testsuite/boot/test-boot.sh")
    if "mjolnir.enroll=$enroll" in boot:
        errors.append("enrollment credential must be absent, not '=0', on later boots")
    if "enroll_arg" not in boot:
        errors.append("enrollment credential is not optional in the boot harness")
    if 'sudo find "$WORK/esp/EFI/Linux" -type f -name \'*.efi\'' not in boot:
        errors.append("case UKI install must overwrite Linux UKIs recursively")
    if "efi %s" not in boot:
        errors.append("case loader entry must point at the overwritten UKI")
    readme = read("testsuite/README.md")
    if "MJOLNIR_ALLOW_MISSING_FIXTURES=1" not in readme:
        errors.append("testsuite README does not document the missing-fixture opt-out")
    if "MJOLNIR_ALLOW_MISSING_FIXTURES" in read(
        ".github/workflows/build.yml"
    ):
        errors.append("CI must not opt out of the strict fixture gate")

    # ci-secureboot-keys.sh writes real keys into files/boot-keys/ on release
    # runners, so a directory glob flags untracked CI workspace files. Only
    # git-tracked key material is a repository leak.
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "files/boot-keys"],
        check=True, capture_output=True, text=True).stdout.splitlines()
    if any(path.endswith(".key") for path in tracked):
        errors.append("private keys are tracked under files/boot-keys")

    if errors:
        for error in errors:
            print(f"  - {error}")
        raise SystemExit(1)
    print("Secure Boot fixture contract OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
