#!/usr/bin/env python3
"""Guard the compiled node-side TPM2_Quote emitter and its provisioning path."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ATTEST_C = ROOT / "plugins" / "console" / "src" / "attest.c"
ATTEST_H = ROOT / "plugins" / "console" / "src" / "attest.h"
EMITTER = ROOT / "plugins" / "console" / "src" / "attest-tpm.c"
MAKEFILE = ROOT / "plugins" / "console" / "src" / "Makefile"
FLEET_BST = ROOT / "elements" / "plugins" / "console" / "fleet.bst"
FLEET_UNIT = (ROOT / "plugins" / "console" / "files" / "systemd" /
              "mjolnir-fleet.service")
PROVISIONING = ROOT / "docs" / "PROVISIONING.md"

EXPECTED_PCRS = (0, 1, 2, 3, 4, 5, 7, 9, 11, 12, 13, 14, 15)


def main() -> int:
    errors: list[str] = []
    src = EMITTER.read_text()
    attest = ATTEST_C.read_text()
    header = ATTEST_H.read_text()

    for needle in ("Tss2_Sys_Quote", "Tss2_Sys_ReadPublic",
                   "Tss2_TctiLdr_Initialize", "MJOLNIR_AK_HANDLE",
                   "mjolnir_pcr_indices", "mjolnir.ak-public.pem",
                   "akPublicKeyPem", "attestationBase64", "signatureBase64"):
        if needle not in src:
            errors.append(f"emitter is missing {needle}")
    for forbidden in ("system(", "popen(", "execv", "sh -c"):
        if forbidden in src:
            errors.append(f"emitter invokes a shell or interpreter: {forbidden}")

    if "mjolnir_add_tpm_quote(root)" not in attest:
        errors.append("attest.c does not call the quote emitter")
    if "void mjolnir_add_tpm_quote" not in header:
        errors.append("attest.h does not declare the quote emitter")

    match = re.search(r"mjolnir_pcr_indices\[\] = \{([^}]*)\}", attest)
    if not match:
        errors.append("attest.c does not define the shared PCR list")
    else:
        pcrs = tuple(int(p) for p in re.findall(r"\d+", match.group(1)))
        if pcrs != EXPECTED_PCRS:
            errors.append(f"emitted PCR list changed: {pcrs}")
        mask = [0, 0]
        for pcr in pcrs:
            mask[pcr // 8] |= 1 << (pcr % 8)
        if tuple(mask) != (0xBF, 0xFA):
            errors.append(f"emitted PCR selection mask changed: {mask}")

    makefile = MAKEFILE.read_text()
    if "attest-tpm.c" not in makefile or "-ltss2-sys" not in makefile:
        errors.append("Makefile does not compile/link the TPM helper")
    if "tpm2-tss.bst" not in FLEET_BST.read_text():
        errors.append("fleet.bst does not depend on tpm2-tss")
    for device in ("/dev/tpmrm0", "/dev/tpm0"):
        if f"DeviceAllow={device} rw" not in FLEET_UNIT.read_text():
            errors.append(f"fleet service has no access to {device}")

    provisioning = PROVISIONING.read_text()
    for needle in ("tpm2_createak", "tpm2_evictcontrol", "0x81000002",
                   "mjolnir.ak-public.pem", "-f pem"):
        if needle not in provisioning:
            errors.append(f"PROVISIONING.md does not document {needle}")

    if errors:
        print("TPM2 quote emitter checks FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("TPM2 quote emitter checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
