#!/usr/bin/env python3
"""Test that a transient :stable lookup error blocks release promotion."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "compare-stable-digest.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "execute-release.yml"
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


def main() -> int:
    errors: list[str] = []
    check_workflow(errors)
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
