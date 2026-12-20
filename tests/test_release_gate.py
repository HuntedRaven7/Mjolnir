#!/usr/bin/env python3
"""Guard the release gate: stable lookups, candidate scoping and build gate order."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "compare-stable-digest.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "execute-release.yml"
BUILD_WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
IMAGE = "ghcr.io/huntedraven7/mjolnir"
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64

SKOPEO_STUB = r"""#!/usr/bin/env bash
printf '%s\t' "$@" >> "$SKOPEO_LOG"
printf '\n' >> "$SKOPEO_LOG"
if [ -n "${SKOPEO_ERROR:-}" ]; then
  printf '%s\n' "$SKOPEO_ERROR" >&2
  exit 1
fi
printf '%s\n' "${SKOPEO_DIGEST}"
"""


def invoke(
    bin_dir: Path,
    skopeo_log: Path,
    output: Path,
    error: str = "",
    stable_digest: str = DIGEST,
    candidate_digest: str = DIGEST,
) -> subprocess.CompletedProcess[str]:
    skopeo_log.unlink(missing_ok=True)
    output.write_text("")
    env = os.environ.copy()
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
        SKOPEO_LOG=str(skopeo_log),
        SKOPEO_ERROR=error,
        SKOPEO_DIGEST=stable_digest,
        GITHUB_ACTOR="release-bot",
        GH_TOKEN="test-token",
    )
    return subprocess.run(
        ["bash", str(SCRIPT), IMAGE, candidate_digest, str(output)],
        env=env,
        cwd=ROOT,
        text=True,
        capture_output=True,
    )


def check_workflow(errors: list[str]) -> None:
    text = WORKFLOW.read_text()
    if "scripts/compare-stable-digest.sh" not in text:
        errors.append("execute-release.yml does not call the stable comparison helper")
        return
    promote = text.split("      - name: Promote digest to :stable\n", 1)
    if len(promote) != 2:
        errors.append("execute-release.yml has no promotion step")
        return
    step = promote[1].split("      - name:", 1)[0]
    if "steps.compare.outputs.should_release == 'true'" not in step:
        errors.append("promotion is not gated on the comparison result")


def _step_blocks(text: str) -> dict[str, str]:
    blocks: dict[str, str] = {}
    name = ""
    lines: list[str] = []
    for line in text.splitlines():
        found = re.match(r"^      - name: (.+)$", line)
        if found:
            if name:
                blocks[name] = "\n".join(lines)
            name = found.group(1).strip()
            lines = []
        elif name:
            lines.append(line)
    if name:
        blocks[name] = "\n".join(lines)
    return blocks


def check_candidate_scoping(errors: list[str]) -> None:
    step = _step_blocks(WORKFLOW.read_text()).get("Resolve candidate")
    if step is None:
        errors.append("execute-release.yml has no Resolve candidate step")
        return
    successful = "status=success" in step or '.conclusion == "success"' in step
    if not successful:
        errors.append("candidate lookup does not require a successful build")
    testing = 'head_branch == "testing"' in step or "head_branch=testing" in step
    push = '.event == "push"' in step or "event=push" in step
    if not testing:
        errors.append("candidate lookup is not scoped to the testing branch")
    if not push:
        errors.append("candidate lookup is not scoped to a push build")
    blocked = re.search(r'if \[ -z "\$\{?RUN\}?" \].*?\n(.*?)\n\s*fi', step, re.DOTALL)
    if blocked is None:
        errors.append("candidate lookup has no missing-run failure branch")
        return
    branch = blocked.group(1)
    if "exit 1" not in branch:
        errors.append("a missing candidate run does not fail the release")
    if "testing" not in branch.lower() or "push" not in branch.lower():
        errors.append("a missing candidate run has no clear testing/push message")


def check_gate_order(errors: list[str]) -> None:
    text = BUILD_WORKFLOW.read_text()
    blocks = _step_blocks(text)
    order = [
        "Rechunk image with chunkah",
        "Image content checks",
        "bootc lint",
        "Image size/layer budget",
        "Push image",
    ]
    missing = [name for name in order if name not in blocks]
    if missing:
        errors.append(f"build.yml is missing a gate step: {missing}")
        return
    names = list(blocks)
    for name in ("Image content checks", "bootc lint"):
        if names.index("Rechunk image with chunkah") > names.index(name):
            errors.append(f"'{name}' must inspect the rechunked image")
    if names.index("Image size/layer budget") > names.index("Push image"):
        errors.append("image size/layer budget must run before Push image")
    for name, command in (
        ("Image content checks", "just test"),
        ("bootc lint", "just lint"),
        ("Image size/layer budget", "python3 tests/test_image_budget.py"),
    ):
        if command not in blocks[name]:
            errors.append(f"'{name}' no longer runs {command}")
    image = re.search(r"^  image:\n(.*?)(?=^  \w)", text, re.MULTILINE | re.DOTALL)
    if image is None:
        errors.append("build.yml has no image job")
    elif not re.search(r'^    env:\n(?:.*\n)*?      PODMAN: "sudo podman"', image.group(1), re.MULTILINE):
        errors.append("image job no longer exposes PODMAN to the gates")


def main() -> int:
    errors: list[str] = []
    check_workflow(errors)
    check_candidate_scoping(errors)
    check_gate_order(errors)

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        bin_dir = work / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "skopeo"
        stub.write_text(SKOPEO_STUB)
        stub.chmod(0o755)
        skopeo_log = work / "skopeo.log"
        output = work / "github-output"

        transient = invoke(
            bin_dir,
            skopeo_log,
            output,
            error="FATA[0000] reading manifest: unexpected EOF",
        )
        if transient.returncode == 0:
            errors.append("transient skopeo error was treated as a missing :stable image")
        if "should_release=true" in output.read_text():
            errors.append("transient skopeo error allowed promotion")
        inspected = skopeo_log.read_text() if skopeo_log.exists() else ""
        if f"docker://{IMAGE}:stable" not in inspected:
            errors.append(f"comparison did not inspect docker://{IMAGE}:stable: {inspected!r}")

        for message in ("404 Not Found", "manifest unknown"):
            missing = invoke(bin_dir, skopeo_log, output, error=f"FATA[0000] {message}")
            if missing.returncode != 0:
                errors.append(f"explicit not-found ({message}) aborted the release")
            result = output.read_text()
            if "should_release=true" not in result:
                errors.append(f"missing :stable did not plan promotion ({message}): {result!r}")

        current = invoke(bin_dir, skopeo_log, output)
        if "should_release=false" not in output.read_text():
            errors.append("an already-current stable digest still plans promotion")

        newer = invoke(bin_dir, skopeo_log, output, stable_digest=OTHER_DIGEST)
        result = output.read_text()
        if "should_release=true" not in result or f"stable_digest={OTHER_DIGEST}" not in result:
            errors.append(f"a changed stable digest was not detected: {result!r}")

    if errors:
        print("Release gate check FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Release gate check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
