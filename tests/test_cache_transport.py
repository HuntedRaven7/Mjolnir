#!/usr/bin/env python3
"""Prove the BuildStream cache puller avoids HTTP/2 and CI fits the job cap."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bst-cache-oci.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"


def main() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        bindir = work / "bin"
        bindir.mkdir()
        log = work / "oras.log"
        stub = bindir / "oras"
        stub.write_text(
            '#!/usr/bin/env bash\n'
            f'printf "GODEBUG=%s ARGS=%s\\n" "${{GODEBUG:-}}" "$*" >> "{log}"\n'
            'echo "not found" >&2\n'
            'exit 1\n'
        )
        stub.chmod(0o755)
        env = {**os.environ,
               "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
               "BST_CACHE_REF": "ghcr.io/example/mjolnir-cache"}
        proc = subprocess.run(["bash", str(SCRIPT), "pull"], env=env, cwd=ROOT,
                              text=True, capture_output=True)
        if proc.returncode != 0:
            errors.append(f"cache pull failed unexpectedly: {proc.stderr.strip()}")
        calls = log.read_text().splitlines() if log.exists() else []
        if not calls:
            errors.append("cache puller never invoked oras")
        for call in calls:
            if "GODEBUG=http2client=0" not in call:
                errors.append(f"ORAS ran with HTTP/2 enabled: {call}")

    text = WORKFLOW.read_text()
    image = re.search(r"^  image:\n(.*?)(?=^  \w)", text, re.MULTILINE | re.DOTALL)
    if not image:
        errors.append("build.yml has no image job")
    else:
        timeout = re.search(r"timeout-minutes:\s*(\d+)", image.group(1))
        if not timeout:
            errors.append("image job has no timeout-minutes")
        elif int(timeout.group(1)) > 360:
            errors.append(f"image timeout {timeout.group(1)} exceeds the 360-minute public job cap")

    if errors:
        print("Cache transport check FAILED:", file=__import__("sys").stderr)
        for error in errors:
            print(f"  - {error}", file=__import__("sys").stderr)
        return 1
    print("Cache transport check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
