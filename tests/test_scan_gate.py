#!/usr/bin/env python3
"""Guard the CRITICAL CVE scan gate in the image build workflow.

The pinned scan action reports findings without failing the job: its
``exit-code`` input is a deprecated compatibility no-op. The workflow must
remove ``continue-on-error``, request a non-zero exit code, and add its own
step that fails when the action's findings file lists CRITICAL entries.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "build.yml"
SCAN_MARKER = "      - name: Scan image\n"
GATE_MARKER = "      - name: Fail on CRITICAL scan findings\n"


def step_block(text: str, marker: str) -> str:
    """Return one step's text, from its name to the next step or job key."""
    if marker not in text:
        return ""
    lines = text.split(marker, 1)[1].splitlines(keepends=True)
    block = [marker]
    for line in lines:
        if line.startswith("      - ") or (line.strip() and not line[0].isspace()):
            break
        block.append(line)
    return "".join(block)


def run_body(block: str) -> str:
    """Return the Python source inside a step's ``python3 - <<'PY'`` block."""
    lines = block.splitlines()
    for i, line in enumerate(lines):
        if "<<'PY'" in line:
            break
    else:
        return ""
    body = []
    for raw in lines[i + 1 :]:
        if raw.strip() == "PY":
            break
        body.append(raw[10:] if raw.startswith("          ") else raw.strip())
    return "\n".join(body) + "\n"


def check_scan(errors: list[str], block: str) -> None:
    if not block:
        errors.append("build.yml has no 'Scan image' step")
        return
    if re.search(r"^\s*continue-on-error\s*:", block, re.MULTILINE):
        errors.append("Scan image step must not set continue-on-error")
    codes = re.findall(r"^\s*exit-code:\s*['\"]?(\d+)['\"]?\s*$", block, re.MULTILINE)
    if not codes or any(code == "0" for code in codes):
        errors.append("Scan image step exit-code must be non-zero")
    if "severity-threshold: CRITICAL" not in block:
        errors.append("Scan image step must keep severity-threshold: CRITICAL")
    if "github-token:" not in block:
        errors.append("Scan image step must keep github-token for SARIF upload")


def check_gate(errors: list[str], script: str) -> None:
    if not script:
        errors.append("build.yml has no runnable CRITICAL findings gate step")
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "gate.py").write_text(script)
        findings = work / "scan-image-critical-findings.json"

        def run() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "gate.py"], cwd=work, text=True, capture_output=True
            )

        findings.write_text(
            json.dumps(
                {
                    "critical_entries": [
                        {"cve": "CVE-2030-0001", "package": "pkg", "installed": "1"}
                    ]
                }
            )
        )
        if run().returncode == 0:
            errors.append("gate passes when a CRITICAL finding is present")

        findings.write_text(json.dumps({"critical_entries": []}))
        clean = run()
        if clean.returncode != 0:
            errors.append(f"gate fails on a clean scan: {clean.stderr.strip()}")

        findings.unlink()
        if run().returncode == 0:
            errors.append("gate passes when scan findings are missing")


def main() -> int:
    errors: list[str] = []
    text = WORKFLOW.read_text()
    check_scan(errors, step_block(text, SCAN_MARKER))
    check_gate(errors, run_body(step_block(text, GATE_MARKER)))
    if errors:
        print("CRITICAL scan gate check FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("CRITICAL scan gate check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
