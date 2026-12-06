#!/usr/bin/env python3
"""Static checks on shipped systemd units and configuration."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNIT_DIRS = [
    ROOT / "files/config/systemd",
    ROOT / "files/varlink/units",
    ROOT / "plugins/console/files/systemd",
    ROOT / "installer/systemd",
]

FORBIDDEN = [
    re.compile(r"/bin/sh\b"),
    re.compile(r"\bsh\s+-c\b"),
    re.compile(r"/usr/bin/python"),
    re.compile(r"/usr/bin/perl"),
    re.compile(r"\bExecStart=.*\bsshd\b"),
]

PIN = re.compile(r"image:\s*\"?[^\s\"]*[/:][^\s\"]*\"")


def main() -> int:
    errors: list[str] = []
    for d in UNIT_DIRS:
        for unit in d.glob("*"):
            if not unit.is_file():
                continue
            text = unit.read_text()
            for pattern in FORBIDDEN:
                if pattern.search(text):
                    errors.append(f"{unit.relative_to(ROOT)}: matches {pattern.pattern}")
    import interpreter_policy as policy

    allow = policy.load_allowlist()
    units: list[tuple[str, str]] = []
    for d in UNIT_DIRS:
        for unit in d.glob("*"):
            if unit.is_file():
                units.append((str(unit.relative_to(ROOT)), unit.read_text()))
    errors.extend(policy.check_units(units, allow))

    # A shell in any Exec* directive must fail, not just ExecStart*.
    synthetic = "[Service]\nExecStop=/bin/sh -c 'rm -rf /data'\n"
    if not policy.check_units([("synthetic.service", synthetic)], policy.Allowlist()):
        errors.append("check_units missed a shell in ExecStop")

    sysusers = ROOT / "files/config/sysusers.d/mjolnir.conf"
    errors.extend(policy.check_login_shells(
        sysusers.read_text() if sysusers.is_file() else "", allow
    ))

    for manifest in (ROOT / "files/manifests").rglob("*.yaml"):
        for lineno, line in enumerate(manifest.read_text().splitlines(), 1):
            if "image:" in line and "@sha256:" not in line:
                errors.append(f"{manifest.relative_to(ROOT)}:{lineno}: unpinned image")

    # The opt-in boot-report unit is gated on a system credential with a
    # dotted name. A rename silently disables the diagnostic, so check the
    # static contract here instead of relying on console text in the VM.
    report = ROOT / "files/config/systemd/mjolnir-boot-report.service"
    report_text = report.read_text() if report.is_file() else ""
    if "/run/credentials/@system/mjolnir.boot-report" not in report_text:
        errors.append("mjolnir-boot-report.service: missing dotted boot-report credential gate")

    # mjolnir-wifi.service is enabled by 80-mjolnir.preset. A unit with no
    # [Install] section is "static": systemctl preset cannot enable it, so the
    # WiFi credential provisioning never runs. Guard the enablement contract.
    wifi = ROOT / "files/config/systemd/mjolnir-wifi.service"
    wifi_text = wifi.read_text() if wifi.is_file() else ""
    if not re.search(r"^\[Install\]\s*$", wifi_text, re.MULTILINE):
        errors.append("mjolnir-wifi.service: missing [Install] section (preset cannot enable it)")
    elif not re.search(r"^WantedBy=\S+", wifi_text, re.MULTILINE):
        errors.append("mjolnir-wifi.service: [Install] has no WantedBy= target")
    # Secure Boot serial needles are an external contract: Gram greps for the
    # exact strings. Check the units, the drop-in that fires on a cryptsetup
    # failure, and the boot assertions that consume them.
    def text_at(relative: str) -> str:
        path = ROOT / relative
        return path.read_text() if path.is_file() else ""

    def require(relative: str, needle: str, label: str) -> None:
        if needle not in text_at(relative):
            errors.append(f"{relative}: missing {label}: {needle!r}")

    unlocked = "files/config/systemd/mjolnir-state-unlocked.service"
    failed = "files/config/systemd/mjolnir-state-unseal-failed.service"
    dropin = ("files/config/systemd/systemd-cryptsetup@mjolnir\\x2dstate.service.d/"
              "10-mjolnir-failure.conf")
    dracut = "files/config/dracut/50-mjolnir-tpm2.conf"
    boot = "testsuite/boot/test-boot.sh"

    require(unlocked, "ExecStart=/usr/bin/echo MjolnirState: unlocked", "unlock needle")
    require(unlocked, "ConditionPathExists=/dev/disk/by-label/MjolnirState", "unlock condition")
    require(unlocked, "WantedBy=multi-user.target", "unlock target")
    require("files/config/presets/80-mjolnir.preset",
            "enable mjolnir-state-unlocked.service", "unlock preset")
    require(failed, "ExecStart=/usr/bin/echo PCR policy", "PCR needle")
    require(failed, "ExecStart=/usr/bin/echo Failed to unseal", "unseal failure needle")
    require(failed, "ExecStart=/usr/bin/echo MjolnirState: PCR policy miss",
            "distinctive PCR needle")
    require(failed, "ExecStart=/usr/bin/echo MjolnirState: PCR unseal failed",
            "distinctive unseal failure needle")
    # A bare `console` is not a valid StandardOutput= specifier: systemd drops
    # it and the needle never reaches the serial log. Both units must forward
    # through journald *and* the console (enabled by the signed cmdline).
    for unit in (unlocked, failed):
        require(unit, "StandardOutput=journal+console", "journal+console output")
        require(unit, "StandardError=journal+console", "journal+console error output")
        for key in ("StandardOutput", "StandardError"):
            if re.search(rf"^{key}=console\s*$", text_at(unit), re.MULTILINE):
                errors.append(f"{unit}: invalid bare '{key}=console' specifier")
    require(dropin, "OnFailure=mjolnir-state-unseal-failed.service", "failure wiring")
    require(dracut, "mjolnir-state-unseal-failed.service", "initramfs failure unit")
    require(dracut, "10-mjolnir-failure.conf", "initramfs drop-in")
    require(dracut, "/usr/bin/echo", "initramfs echo binary")
    for needle in ("MjolnirState: unlocked", "MjolnirState: enrollment starting",
                   "MjolnirState: PCR policy enrolled", "MjolnirState: PCR policy miss",
                   "MjolnirState: PCR unseal failed"):
        require(boot, needle, "boot assertion needle")
    # The enroll VM must be kept alive until cryptenroll has bound the slot.
    require(boot, 'boot_case "$label-enroll" "$cd/enroll.log" "$cd" "$NEEDLE_ENROLL"',
            "enrollment-gated enroll boot")
    # The cases start from a disk whose encrypted state partition already
    # exists; otherwise repart creates it after cryptsetup has timed out.
    require(boot, "provision_state_partition", "state partition provisioning")
    # volatile /etc is seeded from factory /etc: the mount and the unlock
    # needle must be in their target wants before transactions are computed.
    files_bst = "elements/config/files.bst"
    require(files_bst, "local-fs.target.wants/var-lib-mjolnir.mount",
            "factory local-fs wants for the state mount")
    require(files_bst, "multi-user.target.wants/mjolnir-state-unlocked.service",
            "factory multi-user wants for the unlock needle")

    # Enrollment runs in the initrd, before cryptsetup holds the LUKS lock.
    initramfs_bst = "elements/kernel/initramfs.bst"
    require(initramfs_bst, "/config/systemd/mjolnir-state-enroll.service",
            "initramfs enrollment unit")
    require(initramfs_bst, "cryptsetup.target.wants/mjolnir-state-enroll.service",
            "initramfs enrollment wants")
    dracut = "files/config/dracut/50-mjolnir-tpm2.conf"
    require(dracut, "cryptsetup.target.wants/mjolnir-state-enroll.service",
            "dracut installs enrollment wants")
    enroll = "files/config/systemd/mjolnir-state-enroll.service"
    require(enroll, "Before=initrd-root-device.target cryptsetup.target",
            "enrollment before cryptsetup")
    require(enroll, "systemd-pcrphase-initrd.service",
            "enrollment after initrd PCR phase extensions")
    require(enroll, "systemd-cryptsetup@mjolnir\\x2dstate.service",
            "enrollment before the state cryptsetup instance")
    require(enroll, "dev-disk-by\\x2dpartlabel-MjolnirState.device",
            "enrollment waits for the state partition")
    require(enroll, "ConditionPathExists=/run/credentials/@system/mjolnir.enroll",
            "enrollment credential gate")
    require(enroll, "ExecStartPre=/usr/bin/echo MjolnirState: enrollment starting",
            "enrollment start needle")
    require(enroll, "ExecStart=/usr/bin/echo MjolnirState: PCR policy enrolled",
            "enrollment completion needle")
    require(enroll, "StandardOutput=journal+console", "journal+console output")
    require(enroll, "StandardError=journal+console", "journal+console error output")

    # Lid switches must never suspend an unattended node.
    logind = ROOT / "files/config/logind/50-ignore-lid.conf"
    logind_text = logind.read_text() if logind.is_file() else ""
    for key in ("HandleLidSwitch", "HandleLidSwitchExternalPower", "HandleLidSwitchDocked"):
        if not re.search(rf"^{key}\s*=\s*ignore\s*$", logind_text, re.MULTILINE):
            errors.append(f"{logind.relative_to(ROOT)}: {key} is not set to ignore")
    if errors:
        print("Static configuration checks FAILED:", file=__import__("sys").stderr)
        for e in errors:
            print(f"  - {e}", file=__import__("sys").stderr)
        return 1
    print("Static configuration checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
