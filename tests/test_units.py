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


PERSISTENT_MOUNTS = [
    "var-lib-mjolnir",
    "var-lib-etcd",
    "etc-machine-id",
    "etc-NetworkManager-system-connections",
    "var-lib-containerd",
    "var-lib-kubelet",
    "var-log-journal",
    "var-lib-cni",
    "etc-kubernetes",
]

BIND_SOURCES = ROOT / "files/config/tmpfiles.d/mjolnir-bind-sources.conf"
EARLY_SERVICE = "mjolnir-bind-sources.service"


def check_persistent_mounts() -> list[str]:
    """Every state mount must be enabled at local-fs.target with its source."""
    errors: list[str] = []
    bst = (ROOT / "elements/config/files.bst").read_text()

    loop = re.search(r"for m in (.+?); do", bst, re.DOTALL)
    names = set(loop.group(1).split()) if loop else set()
    if not loop or "/local-fs.target.wants/${m}.mount" not in bst:
        errors.append("files.bst: no factory local-fs.target.wants staging")
    for name in PERSISTENT_MOUNTS:
        if name not in names:
            errors.append(f"files.bst: {name}.mount missing from factory wants loop")

    service = ROOT / "files/config/systemd" / EARLY_SERVICE
    svc = service.read_text() if service.is_file() else ""
    if not svc:
        errors.append(f"{EARLY_SERVICE}: missing")
    for line in (
        "Requires=var-lib-mjolnir.mount",
        "After=var-lib-mjolnir.mount",
        "Before=local-fs.target",
        "ExecStart=/usr/bin/systemd-tmpfiles --create /usr/lib/tmpfiles.d/mjolnir-bind-sources.conf",
    ):
        if line not in svc:
            errors.append(f"{EARLY_SERVICE}: missing {line}")
    if f"install -Dm644 /config/systemd/{EARLY_SERVICE}" not in bst:
        errors.append(f"files.bst: {EARLY_SERVICE} is not installed")
    if "mjolnir-bind-sources.conf" not in bst:
        errors.append("files.bst: mjolnir-bind-sources.conf is not installed")

    rules = BIND_SOURCES.read_text() if BIND_SOURCES.is_file() else ""
    for name in PERSISTENT_MOUNTS:
        unit = ROOT / "files/config/systemd" / f"{name}.mount"
        text = unit.read_text() if unit.is_file() else ""
        if not text:
            errors.append(f"{name}.mount: missing")
            continue
        if not re.search(r"^WantedBy=local-fs\.target\s*$", text, re.MULTILINE):
            errors.append(f"{name}.mount: missing WantedBy=local-fs.target")
        what = re.search(r"^What=(\S+)$", text, re.MULTILINE)
        if not what:
            errors.append(f"{name}.mount: missing What=")
        elif name == "var-lib-mjolnir":
            if not what.group(1).startswith("/dev/disk/by-"):
                errors.append(f"{name}.mount: source is not a discoverable device path")
        elif not re.search(rf"^[df]\s+{re.escape(what.group(1))}\s", rules, re.MULTILINE):
            errors.append(f"{name}.mount: no bind-source rule for {what.group(1)}")
        if name != "var-lib-mjolnir":
            for line in (f"Requires={EARLY_SERVICE}", f"After={EARLY_SERVICE}"):
                if line not in text:
                    errors.append(f"{name}.mount: missing {line}")
    return errors


def check_lifecycle() -> list[str]:
    """Opt-in upgrades and credential-driven network and journal setup."""
    errors: list[str] = []

    def require(relative: str, *needles: str) -> str:
        path = ROOT / relative
        text = path.read_text() if path.is_file() else ""
        if not text:
            errors.append(f"{relative}: missing")
        for needle in needles:
            if needle not in text:
                errors.append(f"{relative}: missing {needle!r}")
        return text

    require("files/config/systemd/mjolnir-upgrade.service",
            "Type=oneshot", "ExecStart=/usr/bin/bootc upgrade --download-only")
    timer = require("files/config/systemd/mjolnir-upgrade.timer",
                    "OnCalendar=weekly", "Persistent=true",
                    "Unit=mjolnir-upgrade.service", "[Install]",
                    "WantedBy=timers.target")
    if "mjolnir-upgrade" not in timer:
        errors.append("mjolnir-upgrade.timer: wrong Unit= target")
    preset = require("files/config/presets/80-mjolnir.preset",
                     "enable mjolnir-journal-forward.service",
                     "enable mjolnir-auto-upgrade.service",
                     "enable mjolnir-wifi.service")
    if "mjolnir-upgrade.timer" in preset:
        errors.append("80-mjolnir.preset: the opt-in upgrade timer must not be enabled")
    require("files/config/systemd/mjolnir-journal-forward.service",
            "Before=systemd-journald.service",
            "ConditionPathExists=/run/credentials/@system/journal.forward_to_socket",
            "LoadCredential=journal.forward_to_socket:/run/credentials/@system/journal.forward_to_socket",
            "ExecStart=/usr/bin/mjolnir-helper journal-forward",
            "WantedBy=sysinit.target")
    if "After=systemd-tmpfiles-setup.service" in (ROOT /
            "files/config/systemd/mjolnir-journal-forward.service").read_text():
        errors.append("journal-forward must not wait on tmpfiles after journald")
    require("files/config/systemd/mjolnir-auto-upgrade.service",
            "DefaultDependencies=no",
            "Before=timers.target",
            "After=systemd-tmpfiles-setup.service",
            "ExecStart=/usr/bin/mjolnir-helper auto-upgrade",
            "WantedBy=sysinit.target")
    helper = (ROOT / "src/mjolnir.c").read_text()
    if 'read_credential("mjolnir.auto-upgrade"' not in helper:
        errors.append("mjolnir.c: no longer reads mjolnir.auto-upgrade")
    wifi = require("files/config/systemd/mjolnir-wifi.service",
                   "Before=systemd-networkd.service",
                   "ExecStart=/usr/bin/mjolnir-helper network-config",
                   "ExecStart=/usr/bin/mjolnir-helper wifi")
    if wifi.index("network-config") > wifi.index("mjolnir-helper wifi"):
        errors.append("mjolnir-wifi.service: network-config must run before WiFi")
    # Gram stages these as system credentials on the ESP; without imports the
    # helper sees no CREDENTIALS_DIRECTORY entries and skips provisioning.
    for unit, credentials in (
        ("mjolnir-join.service",
         ("role", "join-token", "ca-cert-hash", "control-plane-endpoint")),
        ("mjolnir-init.service", ("role",)),
        ("mjolnir-wifi.service", ("wifi-ssid", "wifi-psk")),
    ):
        require(f"files/config/systemd/{unit}",
                *(f"ImportCredential={credential}" for credential in credentials))
    updates = require("docs/UPDATES.md", "mjolnir.auto-upgrade",
                      "mjolnir-auto-upgrade.service")
    if "systemctl enable --now mjolnir-upgrade.timer" in updates:
        errors.append("UPDATES.md still requires a manual re-enable after reboot")
    return errors


def main() -> int:
    errors: list[str] = []
    errors.extend(check_lifecycle())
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
    require(unlocked, "ExecStart=/usr/bin/echo MJOLNIR-UNLOCKED-NEEDLE",
            "corruption-resistant unlock needle")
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
    for needle in ("MJOLNIR-UNLOCKED-NEEDLE", "MjolnirState: enrollment starting",
                   "MjolnirState: PCR policy enrolled", "MjolnirState: PCR policy miss",
                   "MjolnirState: PCR unseal failed"):
        require(boot, needle, "boot assertion needle")
    # The enroll VM must be kept alive until cryptenroll has bound the slot.
    require(boot, 'boot_case "$label-enroll" "$cd/enroll.log" "$cd" "$NEEDLE_ENROLL"',
            "enrollment-gated enroll boot")
    # The guest creates the state partition on first boot. A host-side
    # workaround would hide a regression in the initramfs repart path.
    if "provision_state_partition" in boot:
        errors.append("boot test still provisions MjolnirState on the host")
    disk_conf = "files/config/systemd/systemd-repart.service.d/10-mjolnir-disk.conf"
    require(disk_conf, "/dev/disk/by-partlabel/EFI-SYSTEM", "repart disk anchor")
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
    errors.extend(check_persistent_mounts())
    if errors:
        print("Static configuration checks FAILED:", file=__import__("sys").stderr)
        for e in errors:
            print(f"  - {e}", file=__import__("sys").stderr)
        return 1
    print("Static configuration checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
