#!/usr/bin/env python3
"""Verify a Mjolnir attestation report against pinned expectations.

The node only publishes evidence. This tool is the verifier side: it compares
the report with values from the release (composefs digest, UKI PE hash, image
digest, PCR 11) and, for a tpm2 report, verifies the TPM quote signature against
the AK and binds it to the reported PCR values. It can write the resulting
`verified` field back to a MjolnirNode's status when run by a fleet controller.

Example:
  python3 scripts/verify-attestation.py --report report.json \
    --expect-composefs "$COMPOSEFS_DIGEST" \
    --expect-image-digest "$IMAGE_DIGEST" \
    --patch-node mjolnir-1
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from datetime import datetime, timezone

# "none" is the verifier's display fallback for a report with no method and a
# CRD placeholder for an unattested node; it is never emitted by attest.c. A
# report claiming "none" has no attestation method, so it must never satisfy
# the verified=true positive-evidence contract.
METHODS = ("tpm2",)
MAX_AGE = 300


def compare(label: str, expected: str, actual: Any, reasons: list[str]) -> None:
    got = actual if isinstance(actual, str) else ""
    if expected.lower() != got.lower():
        reasons.append(f"{label}: expected {expected}, got {got or '<missing>'}")


def require(label: str, actual: Any, reasons: list[str]) -> None:
    if not isinstance(actual, str) or not actual.strip():
        reasons.append(f"{label}: missing evidence")


def decode_nonce(nonce: Any, reasons: list[str]) -> bytes | None:
    if not isinstance(nonce, str) or not nonce.strip():
        return None
    try:
        return base64.b64decode(nonce, validate=True)
    except (binascii.Error, ValueError) as exc:
        reasons.append(f"nonce: invalid base64 ({exc})")
        return None


def parse_quote_attestation(att: bytes) -> tuple[set[int], bytes, bytes]:
    """Read the PCR selection and digest from a marshalled TPMS_ATTEST QUOTE."""
    offset = 0

    def take(size: int) -> bytes:
        nonlocal offset
        if size < 0 or offset + size > len(att):
            raise ValueError("truncated attestation")
        part = att[offset:offset + size]
        offset += size
        return part

    def uint(size: int) -> int:
        return int.from_bytes(take(size), "big")

    def tpm2b() -> bytes:
        return take(uint(2))

    if tpm2b() != b"\xffTCG" or uint(2) != 0x8018:
        raise ValueError("not a TPM2_SHA256 QUOTE attestation")
    tpm2b()  # qualifiedSigner
    extra = tpm2b()  # extraData
    uint(8)  # clock
    uint(4)  # resetCount
    uint(4)  # restartCount
    take(1)  # safe
    uint(8)  # firmwareVersion
    if uint(4) != 1 or uint(2) != 0x000B:
        raise ValueError("expected a single SHA256 PCR selection")
    select = take(take(1)[0])
    digest = tpm2b()
    if offset != len(att):
        raise ValueError("trailing attestation data")
    selected = {i for i in range(len(select) * 8) if select[i // 8] & (1 << (i % 8))}
    return selected, digest, extra


def check_ak_inventory(pem: str, args: argparse.Namespace, reasons: list[str]) -> None:
    """Require the report's AK to be pinned in a verifier inventory directory."""
    inventory = getattr(args, "ak_inventory", None)
    if not inventory or not str(inventory).strip():
        reasons.append("quote.akPublicKeyPem: no pinned AK inventory configured")
        return
    directory = Path(inventory)
    candidates = sorted(directory.glob("*.pem")) if directory.is_dir() else [directory]
    candidates = [path for path in candidates if path.is_file()]
    if not candidates:
        reasons.append(f"quote.akPublicKeyPem: no AK in inventory {inventory}")
        return
    normalize = lambda text: "".join(text.split())
    pinned = {normalize(path.read_text(encoding="utf-8")) for path in candidates}
    if normalize(pem) not in pinned:
        reasons.append("quote.akPublicKeyPem: AK is not pinned in the verifier inventory")


def verify_quote(report: dict[str, Any], pcrs: dict[str, Any], reasons: list[str],
                 args: argparse.Namespace, expected: bytes | None) -> None:
    """A tpm2 verdict needs a signed TPM quote bound to the reported PCRs."""
    quote = report.get("quote")
    if not isinstance(quote, dict):
        reasons.append("quote: missing TPM2 quote evidence")
        return
    pem, att_b64 = quote.get("akPublicKeyPem"), quote.get("attestationBase64")
    sig_b64 = quote.get("signatureBase64")
    for label, value in (("akPublicKeyPem", pem), ("attestationBase64", att_b64),
                         ("signatureBase64", sig_b64)):
        require(f"quote.{label}", value, reasons)
    if any(not isinstance(value, str) for value in (pem, att_b64, sig_b64)):
        reasons.append("quote: fields must be strings")
        return

    check_ak_inventory(pem, args, reasons)
    try:
        att = base64.b64decode(att_b64, validate=True)
        sig = base64.b64decode(sig_b64, validate=True)
        selected, digest, extra = parse_quote_attestation(att)
        indices = {int(k) for k in pcrs if k.isdigit()}
        values = b"".join(bytes.fromhex(pcrs[str(i)]) for i in sorted(indices))
    except (binascii.Error, TypeError, ValueError) as exc:
        reasons.append(f"quote: invalid evidence ({exc})")
        return

    if selected != indices:
        reasons.append("quote: PCR selection does not match the report")
    if hashlib.sha256(values).digest() != digest:
        reasons.append("quote: PCR digest does not match the reported PCR values")
    if expected is not None and extra != expected:
        reasons.append("quote.extraData: does not match the report nonce")

    openssl = shutil.which("openssl")
    if not openssl:
        reasons.append("quote: openssl not available for AK signature verification")
        return
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "ak.pem").write_text(pem, encoding="utf-8")
        (directory / "quote.bin").write_bytes(att)
        (directory / "sig.bin").write_bytes(sig)
        result = subprocess.run(
            [openssl, "dgst", "-sha256", "-verify", str(directory / "ak.pem"),
             "-signature", str(directory / "sig.bin"), str(directory / "quote.bin")],
            capture_output=True, text=True,
        )
    if result.returncode != 0:
        reasons.append("quote: signature did not verify against the AK")


def verify(report: dict[str, Any], args: argparse.Namespace) -> list[str]:
    reasons: list[str] = []
    method = report.get("method", "")
    nonce = report.get("nonce")
    timestamp = report.get("timestamp")
    require("nonce", nonce, reasons)
    require("timestamp", timestamp, reasons)
    expected = decode_nonce(nonce, reasons)
    if isinstance(timestamp, str) and timestamp.strip():
        try:
            issued = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            reasons.append("timestamp: invalid ISO 8601 value")
        else:
            if issued.tzinfo is None:
                reasons.append("timestamp: missing timezone")
            else:
                max_age = getattr(args, "max_age", MAX_AGE)
                now = getattr(args, "now", None) or datetime.now(timezone.utc)
                age = (now - issued).total_seconds()
                if age < 0:
                    reasons.append("timestamp: future-dated report (clock skew)")
                if age > max_age:
                    reasons.append(f"timestamp: outside the {max_age}s freshness window")
                if expected is not None and expected != timestamp.encode("utf-8"):
                    reasons.append("nonce: does not bind the reported timestamp")
    if method not in METHODS:
        reasons.append(f"method: unknown value {method!r}")
    if args.expect_method != "any" and method != args.expect_method:
        reasons.append(f"method: expected {args.expect_method}, got {method}")
    if args.expect_method == "tpm2" and method != "tpm2":
        reasons.append("method: TPM2 evidence required")

    uki = report.get("uki") or {}
    pcrs = report.get("pcrValues") or {}
    composefs = report.get("usrVerityRootHash")
    pe_hash = uki.get("peHashSha256")
    image_digest = report.get("imageDigest")
    pcr11 = pcrs.get("11")
    event_log = report.get("eventLogHashSha256")

    require("usrVerityRootHash", composefs, reasons)
    require("uki.peHashSha256", pe_hash, reasons)
    require("imageDigest", image_digest, reasons)
    require('pcrValues["11"]', pcr11, reasons)
    require("eventLogHashSha256", event_log, reasons)
    if method == "tpm2":
        verify_quote(report, pcrs, reasons, args, expected)

    if args.expect_composefs:
        compare("usrVerityRootHash", args.expect_composefs, composefs, reasons)
    if args.expect_uki_pe:
        compare("uki.peHashSha256", args.expect_uki_pe, pe_hash, reasons)
    if args.expect_image_digest:
        compare("imageDigest", args.expect_image_digest, image_digest, reasons)
    if args.expect_pcr11:
        compare('pcrValues["11"]', args.expect_pcr11, pcr11, reasons)
    return reasons


def patch_node(name: str, namespace: str, kubectl: str, verified: bool,
               reasons: list[str]) -> None:
    patch = {
        "status": {
            "attestation": {
                "verified": verified,
                "verifiedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reason": "; ".join(reasons),
            }
        }
    }
    cmd = [
        kubectl, "-n", namespace, "patch", "mjolnirnode", name,
        "--subresource=status", "--type=merge", "-p", json.dumps(patch),
    ]
    subprocess.run(cmd, check=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report", help="JSON report file (default: stdin)")
    ap.add_argument("--expect-method", choices=("any",) + METHODS, default="tpm2")
    ap.add_argument("--expect-composefs")
    ap.add_argument("--expect-uki-pe")
    ap.add_argument("--expect-image-digest")
    ap.add_argument("--expect-pcr11")
    ap.add_argument("--max-age", type=int, default=MAX_AGE,
                    help="maximum report age in seconds (default: 300)")
    ap.add_argument("--ak-inventory", help="directory of pinned AK public keys (.pem)")
    ap.add_argument("--patch-node", help="MjolnirNode to patch with the verdict")
    ap.add_argument("--namespace", default="default")
    ap.add_argument("--kubectl", default="kubectl")
    args = ap.parse_args()
    if args.max_age <= 0:
        print("error: --max-age must be positive", file=sys.stderr)
        return 2

    if args.patch_node and shutil.which(args.kubectl) is None:
        print(f"error: {args.kubectl} not found", file=sys.stderr)
        return 2

    try:
        if args.report:
            with open(args.report, encoding="utf-8") as handle:
                report = json.load(handle)
        else:
            report = json.load(sys.stdin)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read report: {exc}", file=sys.stderr)
        return 2

    reasons = verify(report, args)
    verified = not reasons
    result = {
        "verified": verified,
        "method": report.get("method", "none"),
        "reasons": reasons,
    }
    print(json.dumps(result, sort_keys=True))
    if args.patch_node:
        patch_node(args.patch_node, args.namespace, args.kubectl, verified, reasons)

        print(f"patched {args.patch_node}: verified={verified}", file=sys.stderr)
    return 0 if verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
