#!/usr/bin/env python3
"""Check the off-image fleet verifier and the async Upgrade contract."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLEET_SCRIPT = ROOT / "scripts" / "verify-fleet-attestation.py"
VERIFIER = ROOT / "scripts" / "verify-attestation.py"
FLEET_C = ROOT / "plugins" / "console" / "src" / "fleet.c"

ANNOTATION = "mjolnir.kubestellar.io/attestation"

PCRS = {"0": "1" * 64, "11": "d" * 64}
PINS = {
    "EXPECT_COMPOSEFS": "a" * 64,
    "EXPECT_UKI_PE": "b" * 64,
    "EXPECT_IMAGE_DIGEST": "sha256:" + "c" * 64,
    "EXPECT_PCR11": PCRS["11"],
}
EVIDENCE = (
    "method", "nonce", "timestamp", "bootId", "machineId", "pcrBank",
    "pcrValues", "quote", "eventLogHashSha256", "uki", "usrVerityRootHash",
    "imageDigest",
)


def stamp(offset: timedelta = timedelta(0)) -> str:
    return (datetime.now(timezone.utc) + offset).strftime("%Y-%m-%dT%H:%M:%SZ")


def attestation(nonce: bytes) -> bytes:
    """Marshal a TPMS_ATTEST QUOTE whose extraData is the signed timestamp."""
    indices = sorted(int(k) for k in PCRS)
    select = bytearray(indices[-1] // 8 + 1)
    for index in indices:
        select[index // 8] |= 1 << (index % 8)
    digest = hashlib.sha256(
        b"".join(bytes.fromhex(PCRS[str(i)]) for i in indices)
    ).digest()
    blob = b"\x00\x04\xffTCG" + struct.pack(">H", 0x8018)
    blob += b"\x00\x00" + struct.pack(">H", len(nonce)) + nonce
    blob += struct.pack(">QII", 0, 0, 0) + b"\x01" + struct.pack(">Q", 0)
    blob += struct.pack(">I", 1) + struct.pack(">HB", 0x000B, len(select))
    return blob + bytes(select) + struct.pack(">H", len(digest)) + digest


def sign_quote(directory: Path, blob: bytes) -> dict[str, str]:
    key, pub, sig, att = (directory / f"ak-{s}" for s in
                         ("key.pem", "pub.pem", "sig.bin", "att.bin"))
    att.write_bytes(blob)
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA",
                    "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout",
                    "-out", str(pub)], check=True, capture_output=True)
    subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key),
                    "-out", str(sig), str(att)], check=True, capture_output=True)
    return {
        "akPublicKeyPem": pub.read_text(),
        "attestationBase64": base64.b64encode(blob).decode(),
        "signatureBase64": base64.b64encode(sig.read_bytes()).decode(),
    }


def report(quote: dict[str, str], nonce: bytes, timestamp: str) -> dict:
    return {
        "method": "tpm2",
        "nonce": base64.b64encode(nonce).decode(),
        "timestamp": timestamp,
        "bootId": "boot-1",
        "machineId": "machine-1",
        "pcrBank": "sha256",
        "pcrValues": dict(PCRS),
        "quote": quote,
        "eventLogHashSha256": "e" * 64,
        "uki": {"peHashSha256": PINS["EXPECT_UKI_PE"],
                "path": "/efi/EFI/Linux/bootc/default.efi"},
        "usrVerityRootHash": PINS["EXPECT_COMPOSEFS"],
        "imageDigest": PINS["EXPECT_IMAGE_DIGEST"],
    }


def make_kubectl(directory: Path) -> Path:
    kubectl = directory / "kubectl"
    kubectl.write_text(r'''#!/bin/sh
for arg in "$@"; do printf '%s\n' "$arg" >> "$FAKE_KUBECTL_LOG"; done
case "$1" in
  get) cat "$FAKE_NODE_LIST" ;;
  patch) exit 0 ;;
  *) exit 1 ;;
esac
''')
    kubectl.chmod(0o755)
    return kubectl


def run_case(directory: Path, kubectl: Path, inventory: Path, report_obj: dict | None
             ) -> tuple[int, dict | None, str]:
    log = directory / "kubectl.log"
    nodes = directory / "nodes.json"
    log.write_text("")
    item: dict = {"metadata": {"name": "node-a"},
                  "spec": {"varlinkEndpoint": "https://node-a:1031"}}
    if report_obj is not None:
        item["metadata"]["annotations"] = {ANNOTATION: json.dumps(report_obj)}
    nodes.write_text(json.dumps({"items": [item]}))
    env = {**os.environ, **PINS,
           "MJOLNIR_AK_INVENTORY": str(inventory),
           "FAKE_KUBECTL_LOG": str(log),
           "FAKE_NODE_LIST": str(nodes)}
    proc = subprocess.run(
        [sys.executable, str(FLEET_SCRIPT), "--kubectl", str(kubectl),
         "--verifier", str(VERIFIER)],
        capture_output=True, text=True, env=env,
    )
    lines = log.read_text().splitlines()
    patch = None
    if "-p" in lines:
        try:
            patch = json.loads(lines[lines.index("-p") + 1])
        except (IndexError, json.JSONDecodeError):
            patch = None
    return proc.returncode, patch, proc.stdout + proc.stderr


def upgrade_contract(errors: list[str]) -> None:
    fleet = FLEET_C.read_text()
    marker = 'method, "io.mjolnir.Fleet.Upgrade"'
    if marker not in fleet:
        errors.append("fleet.c has no Upgrade branch")
        return
    branch = fleet.split(marker, 1)[1].split("\n    }", 1)[0]
    if 'start_unit("mjolnir-upgrade.service")' not in branch:
        errors.append("Upgrade does not start mjolnir-upgrade.service")
    for forbidden in ("/usr/bin/bootc", "run_capture", "sleep("):
        if forbidden in branch:
            errors.append(f"Upgrade still blocks on {forbidden}")
    if '"io.mjolnir.Fleet.BootcStatus"' not in fleet:
        errors.append("BootcStatus is no longer available for progress")
    mission = json.loads((ROOT / "plugins" / "console" / "mission.json").read_text())
    step = next((s for s in mission["mission"]["steps"]
                 if s.get("id") == "step-04-upgrade"), None)
    commands = json.dumps(step) if step else ""
    if ".status.staged.image.image.image" not in commands:
        errors.append("mission Upgrade validation does not read the staged image reference")


def main() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        fresh = stamp()
        quote = sign_quote(directory, attestation(fresh.encode()))
        inventory = directory / "inventory"
        inventory.mkdir()
        (inventory / "node.pem").write_text(quote["akPublicKeyPem"])
        kubectl = make_kubectl(directory)

        earlier = stamp(timedelta(seconds=-30))
        stale_ts = stamp(timedelta(hours=-1))
        valid = report(quote, fresh.encode(), fresh)
        cases = (
            ("valid node", valid, 0, True, None),
            ("replayed quote with a fresh timestamp",
             report(quote, earlier.encode(), earlier), 1, False, "extraData"),
            ("fresh timestamp outside the signed quote",
             report(quote, fresh.encode(), earlier), 1, False, "does not bind"),
            ("stale timestamp",
             report(quote, stale_ts.encode(), stale_ts), 1, False, "timestamp"),
            ("no published report", None, 1, False, "no report"),
        )
        for label, report_obj, expected_rc, expected_verified, needle in cases:
            rc, patch, output = run_case(directory, kubectl, inventory, report_obj)
            att = ((patch or {}).get("status") or {}).get("attestation") or {}
            if rc != expected_rc or att.get("verified") is not expected_verified:
                errors.append(f"{label}: rc={rc}, verdict={att.get('verified')}: {output}")
                continue
            if expected_verified:
                for field in EVIDENCE:
                    if field not in att:
                        errors.append(f"{label}: patched evidence omits {field}")
                if att.get("nonce") != report_obj["nonce"]:
                    errors.append(f"{label}: patched nonce differs from the report")
                if att.get("reason"):
                    errors.append(f"{label}: verified node has a reason: {att['reason']}")
            elif needle and needle not in att.get("reason", ""):
                errors.append(f"{label}: reason lacks {needle!r}: {att.get('reason')}")

    upgrade_contract(errors)
    if errors:
        print("Fleet attestation checks FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Fleet attestation checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
