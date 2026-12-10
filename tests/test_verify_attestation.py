#!/usr/bin/env python3
"""Test the attestation verifier's fail-closed verdicts."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify-attestation.py"

PCRS = {"0": "0" * 64, "11": "1" * 64}
EXPECTATIONS = (
    "--expect-composefs", "a" * 64,
    "--expect-uki-pe", "b" * 64,
    "--expect-image-digest", "sha256:" + "c" * 64,
    "--expect-pcr11", PCRS["11"],
)



def stamp(offset: timedelta = timedelta(0)) -> str:
    return (datetime.now(timezone.utc) + offset).strftime("%Y-%m-%dT%H:%M:%SZ")
FRESH = stamp()


def attestation(pcrs: dict[str, str], nonce: bytes) -> bytes:
    """Marshal a TPMS_ATTEST QUOTE over the selected SHA256 PCRs."""
    indices = sorted(int(k) for k in pcrs)
    select = bytearray(indices[-1] // 8 + 1)
    for index in indices:
        select[index // 8] |= 1 << (index % 8)
    digest = hashlib.sha256(
        b"".join(bytes.fromhex(pcrs[str(i)]) for i in indices)
    ).digest()
    blob = b"\x00\x04\xffTCG" + struct.pack(">H", 0x8018)
    blob += b"\x00\x00"  # qualifiedSigner
    blob += struct.pack(">H", len(nonce)) + nonce  # extraData
    blob += struct.pack(">QII", 0, 0, 0) + b"\x01" + struct.pack(">Q", 0)
    blob += struct.pack(">I", 1) + struct.pack(">HB", 0x000B, len(select))
    return blob + bytes(select) + struct.pack(">H", len(digest)) + digest


def sign_quote(directory: Path, name: str, blob: bytes) -> dict[str, str]:
    """Create an AK and sign a quote with it."""
    key, pub, sig, att = (directory / f"{name}-{suffix}" for suffix in
                         ("key.pem", "pub.pem", "sig.bin", "att.bin"))
    att.write_bytes(blob)
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA",
                    "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key),
                    "-out", str(sig), str(att)], check=True, capture_output=True)
    return {
        "akPublicKeyPem": pub.read_text(),
        "attestationBase64": base64.b64encode(blob).decode(),
        "signatureBase64": base64.b64encode(sig.read_bytes()).decode(),
    }


def verdict(report: dict, inventory: Path | None) -> tuple[int, dict]:
    """Run the verifier CLI and read its JSON verdict."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(report, handle)
        path = Path(handle.name)
    cmd = [sys.executable, str(SCRIPT), "--report", str(path), *EXPECTATIONS]
    if inventory is not None:
        cmd += ["--ak-inventory", str(inventory)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        path.unlink()
    return proc.returncode, json.loads(proc.stdout)


def main() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        quote = sign_quote(directory, "ak", attestation(PCRS, FRESH.encode()))
        inventory = directory / "inventory"
        inventory.mkdir()
        (inventory / "ak.pem").write_text(quote["akPublicKeyPem"])
        empty_inventory = directory / "empty"
        empty_inventory.mkdir()

        report = {
            "method": "tpm2",
            "usrVerityRootHash": "a" * 64,
            "uki": {"peHashSha256": "b" * 64},
            "imageDigest": "sha256:" + "c" * 64,
            "pcrValues": dict(PCRS),
            "eventLogHashSha256": "d" * 64,
            "quote": quote,
            "nonce": base64.b64encode(FRESH.encode()).decode(),
            "timestamp": FRESH,
        }
        bad_sig = bytearray(base64.b64decode(quote["signatureBase64"]))
        bad_sig[0] ^= 1
        bad_quote = {**quote, "signatureBase64": base64.b64encode(bad_sig).decode()}
        earlier = stamp(timedelta(seconds=-30))

        cases = (
            ("valid tpm2 report with a pinned AK", report, inventory, 0, True),
            ("software report with matching digests",
             {**report, "method": "software"}, inventory, 1, False),
            ("tpm2 report without an inventory", report, None, 1, False),
            ("tpm2 report with an empty inventory", report, empty_inventory, 1, False),
            ("tpm2 report with a bad quote",
             {**report, "quote": bad_quote}, inventory, 1, False),
            ("tpm2 report with a nonce outside the signed quote",
             {**report, "nonce": base64.b64encode(b"x" * 32).decode()},
             inventory, 1, False),
            ("replayed quote with a fresh timestamp",
             {**report, "timestamp": earlier,
              "nonce": base64.b64encode(earlier.encode()).decode()},
             inventory, 1, False),
            ("fresh timestamp outside the signed quote",
             {**report, "timestamp": earlier}, inventory, 1, False),
            ("tpm2 report without a nonce",
             {k: v for k, v in report.items() if k != "nonce"},
             inventory, 1, False),
            ("tpm2 report with a stale timestamp",
             {**report, "timestamp": stamp(timedelta(hours=-1))},
             inventory, 1, False),
        )
        for label, case, ak_dir, expected_rc, expected_verified in cases:
            rc, result = verdict(case, ak_dir)
            if rc != expected_rc or result.get("verified") is not expected_verified:
                errors.append(f"{label}: rc={rc}, verdict={result}")
            if not expected_verified and not result.get("reasons"):
                errors.append(f"{label}: no reasons returned")
            needles = {
                "replayed quote with a fresh timestamp": "extraData",
                "fresh timestamp outside the signed quote": "does not bind",
            }
            needle = needles.get(label)
            if needle and needle not in " ".join(result.get("reasons", [])):
                errors.append(f"{label}: missing {needle!r} in {result}")

    if errors:
        print("Attestation fail-closed checks FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Attestation fail-closed checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
