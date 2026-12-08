#!/usr/bin/env python3
"""Test release image verification through stubbed cosign and skopeo binaries."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify-image.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
IMAGE = "ghcr.io/huntedraven7/mjolnir"
OWNER = "HuntedRaven7"
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
ISSUER = "https://token.actions.githubusercontent.com"
SPDX_TYPE = "https://spdx.dev/Document/v2.3"
IDENTITY = (
    rf"^https://github\.com/{OWNER}/Mjolnir/\.github/workflows/build\.yml"
    r"@refs/heads/(testing|gh-readonly-queue/testing/.+)$"
)

COSIGN_STUB = r"""#!/usr/bin/env bash
printf '%s\t' "$@" >> "$COSIGN_LOG"
printf '\n' >> "$COSIGN_LOG"
[ "$1" = verify-attestation ] && [ "${FAIL_ATTESTATION:-0}" = 1 ] && exit 1
exit 0
"""

SKOPEO_STUB = r"""#!/usr/bin/env bash
printf '%s\t' "$@" >> "$SKOPEO_LOG"
printf '\n' >> "$SKOPEO_LOG"
printf '%s\n' "${SKOPEO_DIGEST}"
"""


def calls(path: Path) -> list[list[str]]:
    if not path.exists():
        return []
    return [line.rstrip("\t").split("\t") for line in path.read_text().splitlines() if line]


def invoke(
    bin_dir: Path,
    cosign_log: Path,
    skopeo_log: Path,
    image: str = IMAGE,
    digest: str = DIGEST,
    skopeo_digest: str | None = None,
    fail_attestation: bool = False,
    check_tag: bool = True,
) -> subprocess.CompletedProcess[str]:
    cosign_log.unlink(missing_ok=True)
    skopeo_log.unlink(missing_ok=True)
    env = os.environ.copy()
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        COSIGN_LOG=str(cosign_log),
        SKOPEO_LOG=str(skopeo_log),
        SKOPEO_DIGEST=skopeo_digest if skopeo_digest is not None else digest,
        FAIL_ATTESTATION="1" if fail_attestation else "0",
        GITHUB_REPOSITORY_OWNER=OWNER,
    )
    return subprocess.run(
        ["bash", str(SCRIPT), image, digest, "true" if check_tag else "false"],
        env=env,
        cwd=ROOT,
        text=True,
        capture_output=True,
    )


def check_calls(errors: list[str], cosign: list[list[str]], skopeo: list[list[str]]) -> None:
    if [call[0] for call in cosign] != ["verify", "download", "verify-attestation"]:
        errors.append(f"unexpected cosign commands: {[call[0] for call in cosign]}")
        return
    ref = f"{IMAGE}@{DIGEST}"
    for call in cosign:
        if call[-1] != ref:
            errors.append(f"cosign {call[0]} used {call[-1]} instead of {ref}")
        if ":testing" in call[-1] or ":latest" in call[-1]:
            errors.append(f"cosign {call[0]} used mutable tag {call[-1]}")
        if call[0] == "download":
            continue
        expected = [
            "--certificate-identity-regexp",
            IDENTITY,
            "--certificate-oidc-issuer",
            ISSUER,
        ]
        if any(arg not in call for arg in expected):
            errors.append(f"cosign {call[0]} lost the identity or issuer binding: {call}")
    attestation = cosign[2]
    if ("--type", SPDX_TYPE) not in set(zip(attestation, attestation[1:])):
        errors.append(f"cosign verify-attestation lost the SPDX predicate type: {attestation}")

    if len(skopeo) != 1:
        errors.append(f"expected one skopeo inspect call, got {len(skopeo)}")
        return
    args = skopeo[0]
    if f"docker://{IMAGE}:testing" not in args:
        errors.append(f"skopeo inspected the wrong ref: {args}")
    if f"docker://{IMAGE}:latest" in args or f"docker://{IMAGE}:testing:testing" in args:
        errors.append(f"skopeo inspected an implicit or doubled tag: {args}")


def check_build_tools(errors: list[str]) -> None:
    text = WORKFLOW.read_text()
    match = re.search(r"^\s*install-tools:\s*'([^']*)'", text, re.MULTILINE)
    if not match:
        errors.append("build.yml has no setup-runner install-tools JSON")
        return
    try:
        tools = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        errors.append(f"setup-runner install-tools is not JSON: {exc}")
        return
    if "skopeo" in tools:
        errors.append(f"setup-runner cannot install skopeo from install-tools: {tools}")
    apt = re.search(r"^\s*apt-packages:\s*([^\s#]+)", text, re.MULTILINE)
    if not apt or "skopeo" not in apt.group(1):
        errors.append("setup-runner apt-packages does not install skopeo")


def main() -> int:
    errors: list[str] = []
    check_build_tools(errors)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        bin_dir = work / "bin"
        bin_dir.mkdir()
        for name, source in (("cosign", COSIGN_STUB), ("skopeo", SKOPEO_STUB)):
            stub = bin_dir / name
            stub.write_text(source)
            stub.chmod(0o755)
        cosign_log = work / "cosign.log"
        skopeo_log = work / "skopeo.log"

        good = invoke(bin_dir, cosign_log, skopeo_log)
        if good.returncode != 0:
            errors.append(f"verifier failed on matching digest: {good.stderr.strip()}")
        check_calls(errors, calls(cosign_log), calls(skopeo_log))

        tagged = invoke(bin_dir, cosign_log, skopeo_log, image=f"{IMAGE}:testing")
        if tagged.returncode != 0:
            errors.append(f"verifier failed on an explicit :testing image: {tagged.stderr.strip()}")
        tagged_skopeo = calls(skopeo_log)
        if not tagged_skopeo or f"docker://{IMAGE}:testing" not in tagged_skopeo[0]:
            errors.append(f"tagged input did not inspect :testing explicitly: {tagged_skopeo}")

        mismatch = invoke(bin_dir, cosign_log, skopeo_log, skopeo_digest=OTHER_DIGEST)
        if mismatch.returncode == 0:
            errors.append("verifier accepted a :testing digest that differs from the candidate")
        if calls(cosign_log):
            errors.append("verifier called cosign despite the digest mismatch")

        recovery = invoke(bin_dir, cosign_log, skopeo_log, check_tag=False)
        if recovery.returncode != 0:
            errors.append(f"verifier blocked SHA recovery: {recovery.stderr.strip()}")
        if calls(skopeo_log):
            errors.append("SHA recovery still inspected the mutable :testing tag")
        if [call[0] for call in calls(cosign_log)] != ["verify", "download", "verify-attestation"]:
            errors.append(f"SHA recovery skipped cosign verification: {calls(cosign_log)}")
        no_attestation = invoke(bin_dir, cosign_log, skopeo_log, fail_attestation=True)
        if no_attestation.returncode == 0:
            errors.append("verifier passed when cosign verify-attestation failed")
        if "refusing to promote" not in no_attestation.stderr:
            errors.append("failed attestation did not fail closed with a refusal")

        malformed = invoke(bin_dir, cosign_log, skopeo_log, digest="sha256:short")
        if malformed.returncode == 0:
            errors.append("verifier accepted a malformed digest")
        if calls(cosign_log) or calls(skopeo_log):
            errors.append("verifier used tools before validating the digest format")

    if errors:
        print("Image verification check FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Image verification check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
