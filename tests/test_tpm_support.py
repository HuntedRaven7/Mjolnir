#!/usr/bin/env python3
"""Assert the TPM2 userspace libraries are available in both boot stages.

FSDK's systemd element does not runtime-depend on tpm2-tss. The initramfs
needs it for the cryptsetup token plugin, and the booted root needs it for
systemd-pcrlock, systemd-tpm2-setup and systemd-cryptenroll. A missing copy in
the root turns TPM-backed state enrollment into a silent fallback to the
empty-key LUKS slot, which the Secure Boot cases cannot distinguish.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    errors: list[str] = []
    rootfs = (ROOT / "elements/base/os-stack.bst").read_text()
    if "freedesktop-sdk.bst:components/tpm2-tss.bst" not in rootfs:
        errors.append("tpm2-tss is missing from the runtime stack")

    initramfs = (ROOT / "elements/kernel/initramfs.bst").read_text()
    if "freedesktop-sdk.bst:components/tpm2-tss.bst" not in initramfs:
        errors.append("tpm2-tss is missing from the initramfs stack")

    dracut = (ROOT / "files/config/dracut/50-mjolnir-tpm2.conf").read_text()
    if "libcryptsetup-token-systemd-tpm2.so" not in dracut:
        errors.append("initramfs has no systemd TPM2 cryptsetup token plugin")
    for lib in ("libtss2-esys.so.0", "libtss2-tctildr.so.0", "libtss2-tcti-device.so.0"):
        if lib not in dracut:
            errors.append(f"initramfs does not install {lib} for cryptenroll")
    if "mjolnir-initrd-pcr.conf" not in dracut:
        errors.append("initramfs does not install the PCR artifact tmpfiles rule")

    initrd_pcr = (ROOT / "files/config/tmpfiles.d/mjolnir-initrd-pcr.conf")
    if not initrd_pcr.is_file():
        errors.append("missing initramfs PCR artifact tmpfiles rule")
    else:
        text = initrd_pcr.read_text()
        if "/.extra/tpm2-pcr-signature.json" not in text:
            errors.append("initramfs rule does not copy the PCR signature")

    initramfs = (ROOT / "elements/kernel/initramfs.bst").read_text()
    if "mjolnir-initrd-pcr.conf" not in initramfs:
        errors.append("initramfs element does not stage the PCR tmpfiles rule")

    if errors:
        for error in errors:
            print(f"  - {error}")
        raise SystemExit(1)
    print("TPM2 userspace contract OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
