#!/usr/bin/env python3
"""Test the attestation verifier's positive-evidence contract."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import struct
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify-attestation.py"

spec = importlib.util.spec_from_file_location("verify_attestation", SCRIPT)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
TS = "2026-12-08T12:00:00Z"
PCRS = {"0": "1" * 64, "11": "d" * 64}

ARGS = SimpleNamespace(
    expect_method="tpm2",
    expect_composefs=None,
    expect_uki_pe=None,
    expect_image_digest=None,
    expect_pcr11=None,
    max_age=300,
    now=NOW,
)

BASE = {
    "nonce": base64.b64encode(TS.encode()).decode(),
    "timestamp": TS,
    "method": "tpm2",
    "usrVerityRootHash": "a" * 64,
    "uki": {"peHashSha256": "b" * 64},
    "imageDigest": "sha256:" + "c" * 64,
    "pcrValues": dict(PCRS),
    "eventLogHashSha256": "e" * 64,
}


def attestation(pcrs: dict[str, str], nonce: bytes) -> tuple[bytes, bytes]:
    """Marshal a TPMS_ATTEST QUOTE over the selected SHA256 PCRs."""
    indices = sorted(int(k) for k in pcrs)
    select = bytearray(indices[-1] // 8 + 1)
    for index in indices:
        select[index // 8] |= 1 << (index % 8)
    digest = hashlib.sha256(
        b"".join(bytes.fromhex(pcrs[str(i)]) for i in indices)
    ).digest()
    blob = b"\x00\x04\xffTCG" + struct.pack(">H", 0x8018)
    blob += b"\x00\x00" + struct.pack(">H", len(nonce)) + nonce
    blob += struct.pack(">QII", 0, 0, 0) + b"\x01" + struct.pack(">Q", 0)
    blob += struct.pack(">I", 1) + struct.pack(">HB", 0x000B, len(select))
    blob += bytes(select) + struct.pack(">H", len(digest)) + digest
    return blob, digest


def make_quote(directory: Path, name: str, blob: bytes) -> dict[str, str]:
    key, pub, sig, att = (directory / f"{name}-{s}" for s in
                         ("key.pem", "pub.pem", "sig.bin", "att.bin"))
    subprocess.run(["openssl", "genpkey", "-algorithm", "RSA",
                    "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key)],
                   check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)],
                   check=True, capture_output=True)
    att.write_bytes(blob)
    subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key),
                    "-out", str(sig), str(att)], check=True, capture_output=True)
    return {
        "akPublicKeyPem": pub.read_text(),
        "attestationBase64": base64.b64encode(blob).decode(),
        "signatureBase64": base64.b64encode(sig.read_bytes()).decode(),
    }


def main() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        blob, _ = attestation(PCRS, TS.encode())
        quote = make_quote(directory, "valid", blob)
        full = {**BASE, "quote": quote}

        empty = mod.verify({"method": "tpm2"}, ARGS)
        if not empty:
            errors.append("evidence-free tpm2 report verified with no reasons")

        inventory = directory / "inventory"
        inventory.mkdir()
        (inventory / "node.pem").write_text(quote["akPublicKeyPem"])
        pinned_args = SimpleNamespace(**{**vars(ARGS), "ak_inventory": str(inventory)})

        # A report whose AK is only self-carried has no pinned evidence.
        if not mod.verify(full, ARGS):
            errors.append("report without an AK inventory verified")

        for field in ("usrVerityRootHash", "imageDigest", "eventLogHashSha256", "quote"):
            if not mod.verify({k: v for k, v in full.items() if k != field}, pinned_args):
                errors.append(f"missing {field} verified")
        for field, container in (("peHashSha256", "uki"), ("11", "pcrValues")):
            report = dict(full)
            report[container] = {}
            if not mod.verify(report, pinned_args):
                errors.append(f"missing {container}.{field} verified")
        for field in quote:
            report = dict(full, quote={k: v for k, v in quote.items() if k != field})
            if not mod.verify(report, pinned_args):
                errors.append(f"missing quote.{field} verified")

        if mod.verify(full, pinned_args):
            errors.append("complete report with a pinned AK did not verify")
        fresh = "2026-12-08T12:01:00Z"
        replay = {**full, "timestamp": fresh,
                  "nonce": base64.b64encode(fresh.encode()).decode()}
        reasons = mod.verify(replay, pinned_args)
        if not reasons or "extraData" not in " ".join(reasons):
            errors.append(f"replayed quote with a fresh timestamp verified: {reasons}")
        unbound = {**full, "timestamp": fresh}
        reasons = mod.verify(unbound, pinned_args)
        if not reasons or "does not bind" not in " ".join(reasons):
            errors.append(f"fresh timestamp outside the signed extraData verified: {reasons}")
        stale_args = SimpleNamespace(**{**vars(pinned_args),
                                        "now": NOW + timedelta(hours=1)})
        if not mod.verify(full, stale_args):
            errors.append("stale report verified")

        # An inventory pins the AK public key: a self-carried, unpinned key
        # must fail even when its quote signature is otherwise valid.
        other = make_quote(directory, "other", blob)
        (inventory / "node.pem").write_text(other["akPublicKeyPem"])
        if not mod.verify(full, pinned_args):
            errors.append("unpinned AK report verified")
        (inventory / "node.pem").write_text(quote["akPublicKeyPem"])

        # The compiled emitter selects exactly these 13 SHA-256 PCRs (mask
        # 0xBF, 0xFA). A pinned quote over that full selection must verify.
        full_pcrs = {str(i): f"{i:02x}" * 64
                     for i in (0, 1, 2, 3, 4, 5, 7, 9, 11, 12, 13, 14, 15)}
        full_blob, _ = attestation(full_pcrs, TS.encode())
        full_quote = make_quote(directory, "full", full_blob)
        full_inventory = directory / "full-inventory"
        full_inventory.mkdir()
        (full_inventory / "node.pem").write_text(full_quote["akPublicKeyPem"])
        full_args = SimpleNamespace(**{**vars(ARGS), "ak_inventory": str(full_inventory)})
        if mod.verify({**BASE, "pcrValues": full_pcrs,
                       "quote": full_quote}, full_args):
            errors.append("quote over the emitter's PCR selection did not verify")

        bad_sig = bytearray(base64.b64decode(quote["signatureBase64"]))
        bad_sig[0] ^= 1
        if not mod.verify(dict(full, quote={**quote,
                "signatureBase64": base64.b64encode(bad_sig).decode()}), pinned_args):
            errors.append("tampered quote signature verified")

        if not mod.verify(dict(full, pcrValues={**PCRS, "11": "f" * 64}), pinned_args):
            errors.append("quote did not bind report PCR values")

        bad_att = base64.b64decode(quote["attestationBase64"]).replace(b"\xffTCG", b"\xffTXX")
        if not mod.verify(dict(full, quote={**quote,
                "attestationBase64": base64.b64encode(bad_att).decode()}), pinned_args):
            errors.append("non-TPM attestation verified")

        any_args = SimpleNamespace(**{**vars(pinned_args), "expect_method": "any"})
        if not mod.verify(dict(full, method="none"), any_args):
            errors.append("method=none report (the no-evidence fallback) verified")

        mismatch_args = vars(pinned_args).copy()
        mismatch_args["expect_pcr11"] = "f" * 64
        if not mod.verify(full, SimpleNamespace(**mismatch_args)):
            errors.append("wrong expected PCR 11 verified")

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write('{"method":"tpm2"}')
            path = handle.name
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--report", path, "--expect-method", "tpm2"],
            capture_output=True, text=True,
        )
        Path(path).unlink()
        if proc.returncode != 1 or '"verified": false' not in proc.stdout:
            errors.append(f"CLI did not reject evidence-free report: rc={proc.returncode} {proc.stdout}")

        help_text = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                                   capture_output=True, text=True).stdout
        if "--require-event-log" in help_text:
            errors.append("dead --require-event-log flag still advertised")

    if errors:
        print("Attestation verifier checks FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Attestation verifier checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
