#!/usr/bin/env python3
"""Guard the single source of truth for the static-check list (issue #84)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE_TESTS = {"tests/test_image_contents.py", "tests/test_boot_assets.py"}


def _tests(body: str) -> set[str]:
    return set(re.findall(r"python3\s+(tests/test_[\w.]+\.py)", body))


def _recipe(text: str, name: str) -> str:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(rf"^{re.escape(name)}(?:\s[^:]*)?:", line):
            body: list[str] = []
            for following in lines[i + 1:]:
                if following and not following[0].isspace():
                    break
                body.append(following)
            return "\n".join(body)
    return ""


def _ci_step(text: str, name: str) -> str:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() != f"- name: {name}":
            continue
        for following in lines[i + 1:]:
            stripped = following.strip()
            if stripped.startswith("run:"):
                return stripped[len("run:"):].strip()
    return ""


def main() -> int:
    errors: list[str] = []
    justfile = (ROOT / "Justfile").read_text()
    workflow = (ROOT / ".github/workflows/build.yml").read_text()

    static = _tests(_recipe(justfile, "test-static"))
    if not static:
        errors.append("Justfile: test-static has no test commands")
    test = _tests(_recipe(justfile, "test"))
    for path in static | test:
        count = justfile.count(path)
        if count != 1:
            errors.append(f"Justfile: {path} appears {count} times (expected once)")

    if test & static:
        errors.append(f"Justfile: test still carries static commands: {sorted(test & static)}")
    missing_image = sorted(IMAGE_TESTS - test)
    if missing_image:
        errors.append(f"Justfile: test is missing image tests: {missing_image}")
    if not re.search(r"^test:\s*test-static\s*$", justfile, re.MULTILINE):
        errors.append("Justfile: test must depend on test-static")

    ci = _ci_step(workflow, "Static checks")
    if ci != "just test-static" or _tests(ci):
        errors.append(f"CI: Static checks must be exactly 'just test-static', got {ci!r}")
    present = {f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py")}
    wired = static | test | _tests(workflow)
    for path in sorted(present - wired):
        errors.append(f"test file is not wired: {path} (test-static, test or CI)")

    if errors:
        print("Static list guard FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Static list guard passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
