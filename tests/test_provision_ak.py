#!/usr/bin/env python3
"""Static contract for the one-command TPM2 AK provisioning helper."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
script = (ROOT / "scripts" / "provision-ak.sh").read_text()

errors: list[str] = []
for fragment in (
    "--digest", "sha256:", "--cred-dir", "--inventory", "--name",
    "tpm2_createprimary", "tpm2_createak", "tpm2_evictcontrol",
    "0x81000002", "mjolnir.ak-public.pem", "mjolnir.image-digest",
    "install -m 600", "trap 'rm -rf \"$work\"' EXIT",
):
    if fragment not in script:
        errors.append(f"provision-ak.sh: missing {fragment!r}")
if "PRIVATE KEY" in script or "MJOLNIR_DB_KEY" in script:
    errors.append("provision-ak.sh must not carry private key material")

if errors:
    print("AK provisioning contract FAILED:", file=__import__("sys").stderr)
    for error in errors:
        print(f"  - {error}", file=__import__("sys").stderr)
    raise SystemExit(1)
print("AK provisioning contract OK")
