#!/usr/bin/env python3
"""Guard first-boot state provisioning and the static-test lists."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import test_image_contents as content
import test_static_list as static_list


def test_disk_recipe_runs_repart() -> None:
    disk = static_list._recipe((ROOT / "Justfile").read_text(), "disk")
    assert "--run-repart" in disk, "Justfile disk recipe must pass --run-repart"


def test_initramfs_stages_repart_before_cryptsetup() -> None:
    bst = (ROOT / "elements/kernel/initramfs.bst").read_text()
    dracut = (ROOT / "files/config/dracut/50-mjolnir-tpm2.conf").read_text()
    assert "freedesktop-sdk.bst:components/btrfs-progs.bst" in bst, \
        "initramfs element cannot stage mkfs.btrfs without btrfs-progs"

    assert re.search(r"install\s+-Dm755\s+\S+\s+/usr/bin/systemd-repart", bst), \
        "initramfs does not stage the systemd-repart binary"
    for path in ("/usr/lib/repart.d/10-mjolnir-esp.conf",
                 "/usr/lib/repart.d/20-mjolnir-state.conf"):
        assert path in bst, f"initramfs does not stage {path}"
    disk_conf = (ROOT / "files/config/systemd/systemd-repart.service.d/"
                 "10-mjolnir-disk.conf").read_text()
    assert "/dev/disk/by-partlabel/EFI-SYSTEM" in disk_conf
    assert "SuccessExitStatus=" in disk_conf

    dropin = re.search(
        r"cryptsetup\.target\.d/10-mjolnir-repart\.conf <<'EOF'\n(.*?)\n\s*EOF",
        bst, re.S)
    assert dropin, "initramfs does not write the cryptsetup.target repart drop-in"
    assert "Requires=systemd-repart.service" in dropin.group(1)
    assert "After=systemd-repart.service" in dropin.group(1)

    for item in ("/usr/bin/systemd-repart",
                 "/usr/lib/systemd/system/systemd-repart.service",
                 "/usr/lib/repart.d/20-mjolnir-state.conf",
                 "/usr/lib/systemd/system/cryptsetup.target.d/10-mjolnir-repart.conf",
                 "/usr/lib/systemd/system/systemd-repart.service.d/10-mjolnir-disk.conf"):
        assert re.search(
            rf'install_items\+=\s*"[^"]*{re.escape(item)}[^"]*"', dracut), \
            f"dracut does not install {item}"
    for lib in ("libfdisk.so.1", "libuuid.so.1", "libblkid.so.1", "libeconf.so.0",
                "libudev.so.1", "libz.so.1", "liblzo2.so.2", "libzstd.so.1"):
        assert lib in dracut, f"dracut does not stage {lib} for first-boot repart"
    assert "mkfs.btrfs" in dracut, "dracut does not stage the btrfs formatter"

    enroll = (ROOT / "files/config/systemd/mjolnir-state-enroll.service").read_text()
    assert re.search(r"(?m)^After=.*\bsystemd-repart\.service\b", enroll)
    assert re.search(r"(?m)^Before=.*\bcryptsetup\.target\b", enroll)
    assert "/dev/disk/by-partlabel/MjolnirState" in enroll


def test_every_present_test_file_is_wired() -> None:
    justfile = (ROOT / "Justfile").read_text()
    workflow = (ROOT / ".github/workflows/build.yml").read_text()
    static = static_list._tests(static_list._recipe(justfile, "test-static"))
    image = static_list._tests(static_list._recipe(justfile, "test"))
    ci = static_list._tests(workflow)
    present = {f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py")}

    missing = sorted(present - static - image - ci)
    assert not missing, f"unwired test files: {missing}"
    assert not static_list.IMAGE_TESTS - image, \
        f"unwired image tests: {sorted(static_list.IMAGE_TESTS - image)}"
    assert "tests/test_tpm_quote.py" in static
    assert "tests/test_boot_state_contract.py" in static


def test_path_gate_catches_shells_interpreters_and_libdir() -> None:
    for path in ("usr/bin/ssh-agent", "usr/bin/ssh-add",
                 "usr/bin/ssh-keyscan", "usr/bin/sftp-server",
                 "usr/lib/openssh/ssh-keysign",
                 "bin/sh", "usr/bin/bash",
                 "usr/lib/python3/lib/python3.12/x"):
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
