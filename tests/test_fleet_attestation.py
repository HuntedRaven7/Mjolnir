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
CARD = ROOT / "plugins" / "console" / "src" / "card.tsx"
CARD_JSON = ROOT / "plugins" / "console" / "card.json"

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
if [ "$1" = "-n" ]; then shift 2; fi
case "$1" in
  get) cat "$FAKE_NODE_LIST" ;;
  patch) exit 0 ;;
  *) exit 1 ;;
esac
''')
    kubectl.chmod(0o755)
    return kubectl


def patch_from_log(path: Path) -> dict | None:
    lines = path.read_text().splitlines()
    if "-p" not in lines:
        return None
    try:
        return json.loads(lines[lines.index("-p") + 1])
    except (IndexError, json.JSONDecodeError):
        return None


def check_verified_at(att: dict, label: str, errors: list[str]) -> None:
    """Check the UTC-seconds stamp published with a verification verdict."""
    verified_at = att.get("verifiedAt")
    if not isinstance(verified_at, str) or not verified_at.endswith("Z"):
        errors.append(f"{label}: verifiedAt is not a UTC timestamp: {verified_at}")
        return
    try:
        when = datetime.fromisoformat(verified_at.replace("Z", "+00:00"))
    except ValueError:
        errors.append(f"{label}: invalid verifiedAt: {verified_at}")
        return
    if abs((datetime.now(timezone.utc) - when).total_seconds()) > 60:
        errors.append(f"{label}: verifiedAt is not recent: {verified_at}")


def run_case(directory: Path, kubectl: Path, inventory: Path, report_obj: dict | None,
             name: str = "node-a") -> tuple[int, dict | None, str]:
    log = directory / "kubectl.log"
    nodes = directory / "nodes.json"
    log.write_text("")
    item: dict = {"metadata": {"name": name},
                  "spec": {"varlinkEndpoint": f"https://{name}:1031"}}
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
    return proc.returncode, patch_from_log(log), proc.stdout + proc.stderr


def run_cli(directory: Path, kubectl: Path, inventory: Path, report_obj: dict
            ) -> tuple[int, dict | None, str]:
    """Run the standalone verifier's --patch-node path with a fake kubectl."""
    path = directory / "cli-report.json"
    path.write_text(json.dumps(report_obj))
    log = directory / "cli-kubectl.log"
    log.write_text("")
    env = {**os.environ, "FAKE_KUBECTL_LOG": str(log)}
    proc = subprocess.run(
        [sys.executable, str(VERIFIER), "--report", str(path),
         "--expect-composefs", PINS["EXPECT_COMPOSEFS"],
         "--expect-uki-pe", PINS["EXPECT_UKI_PE"],
         "--expect-image-digest", PINS["EXPECT_IMAGE_DIGEST"],
         "--expect-pcr11", PINS["EXPECT_PCR11"],
         "--ak-inventory", str(inventory / "node-a.pem"),
         "--patch-node", "node-a", "--kubectl", str(kubectl)],
        capture_output=True, text=True, env=env,
    )
    return proc.returncode, patch_from_log(log), proc.stdout + proc.stderr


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
        other = sign_quote(directory, attestation(fresh.encode()))
        inventory = directory / "inventory"
        inventory.mkdir()
        (inventory / "node-a.pem").write_text(quote["akPublicKeyPem"])
        (inventory / "node-b.pem").write_text(other["akPublicKeyPem"])
        kubectl = make_kubectl(directory)

        earlier = stamp(timedelta(seconds=-30))
        stale_ts = stamp(timedelta(hours=-1))
        future_ts = stamp(timedelta(seconds=60))
        valid = report(quote, fresh.encode(), fresh)
        cross_node = report(other, fresh.encode(), fresh)
        future = report(quote, future_ts.encode(), future_ts)
        accumulated = report(quote, fresh.encode(), fresh)
        accumulated.pop("eventLogHashSha256")
        bad_sig = bytearray(base64.b64decode(quote["signatureBase64"]))
        bad_sig[0] ^= 1
        accumulated["quote"] = {**quote,
                                "signatureBase64": base64.b64encode(bad_sig).decode()}
        accumulated["pcrValues"] = {**PCRS, "11": "f" * 64}
        cases = (
            ("valid node", valid, 0, True, None),
            ("replayed quote with a fresh timestamp",
             report(quote, earlier.encode(), earlier), 1, False, "extraData"),
            ("fresh timestamp outside the signed quote",
             report(quote, fresh.encode(), earlier), 1, False, "does not bind"),
            ("stale timestamp",
             report(quote, stale_ts.encode(), stale_ts), 1, False, "timestamp"),
            ("future-dated timestamp", future, 1, False, "future-dated"),
            ("AK pinned for another node", cross_node, 1, False, "AK is not pinned"),
            ("quote findings accumulate", accumulated, 1, False,
             ("eventLogHashSha256", "signature did not verify", "PCR digest")),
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
                check_verified_at(att, label, errors)
            elif needle:
                reason = att.get("reason", "")
                for text in ((needle,) if isinstance(needle, str) else needle):
                    if text not in reason:
                        errors.append(f"{label}: reason lacks {text!r}: {reason}")

        card = CARD.read_text()
        if "verifiedAt" not in card or "STALE" not in card or "600000" not in card:
            errors.append("card does not render STALE for a ten-minute-old verdict")
        shipped = json.loads(CARD_JSON.read_text()).get("sourceCode", "")
        if "verifiedAt" not in shipped or "STALE" not in shipped or "600000" not in shipped:
            errors.append("shipped card.json does not render STALE for a ten-minute-old verdict")

        cli_rc, cli_patch, cli_output = run_cli(directory, kubectl, inventory, accumulated)
        cli_att = ((cli_patch or {}).get("status") or {}).get("attestation") or {}
        if cli_rc != 1 or cli_att.get("verified") is not False:
            errors.append(f"standalone CLI did not reject the report: rc={cli_rc} {cli_output}")
        reason = cli_att.get("reason", "")
        for text in ("eventLogHashSha256", "signature did not verify", "PCR digest"):
            if text not in reason:
                errors.append(f"standalone CLI patch lacks {text!r}: {reason}")

        ok_rc, ok_patch, ok_output = run_cli(directory, kubectl, inventory, valid)
        ok_att = ((ok_patch or {}).get("status") or {}).get("attestation") or {}
        if ok_rc != 0 or ok_att.get("verified") is not True:
            errors.append(f"standalone CLI did not accept a valid report: rc={ok_rc} {ok_output}")
        else:
            check_verified_at(ok_att, "standalone CLI patch", errors)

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
