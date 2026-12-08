#!/usr/bin/env python3
"""Guard first-boot state provisioning and the static-test lists."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import test_image_contents as content
import test_static_list as static_list


def test_disk_recipe_runs_repart() -> None:
    disk = static_list._recipe((ROOT / "Justfile").read_text(), "disk")
    assert "--run-repart" in disk, "Justfile disk recipe must pass --run-repart"



def test_every_present_test_file_is_wired() -> None:
    justfile = (ROOT / "Justfile").read_text()
    workflow = (ROOT / ".github/workflows/build.yml").read_text()
    static = static_list._tests(static_list._recipe(justfile, "test-static"))
    image = static_list._tests(static_list._recipe(justfile, "test")) | \
        static_list.IMAGE_TESTS
    ci = static_list._tests(workflow)
    present = {f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py")}

    missing = sorted(present - static - image - ci)
    assert not missing, f"unwired test files: {missing}"
    assert "tests/test_tpm_quote.py" in static
    assert "tests/test_boot_state_contract.py" in static


def test_ssh_gate_catches_clients_and_libdir() -> None:
    for path in ("usr/bin/ssh-agent", "usr/bin/ssh-add",
                 "usr/bin/ssh-keyscan", "usr/bin/sftp-server",
                 "usr/lib/openssh/ssh-keysign"):
        assert content.check_paths([path]), f"image gate misses /{path}"


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok {test.__name__}")
    print(f"{len(tests)} boot state contract checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
