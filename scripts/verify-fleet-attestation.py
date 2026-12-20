#!/usr/bin/env python3
"""Verify the attestation report published by each MjolnirNode.

This tool runs off the image. It lists MjolnirNode CRDs with kubectl, calls
scripts/verify-attestation.py with pinned release values, and writes the
verdict and evidence to status.attestation. A node publishes its report in the
mjolnir.kubestellar.io/attestation annotation, so no node address is stored
here. Every node must verify or the command exits non-zero.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ANNOTATION = "mjolnir.kubestellar.io/attestation"
EVIDENCE = (
    "method", "nonce", "timestamp", "bootId", "machineId", "pcrBank",
    "pcrValues", "quote", "eventLogHashSha256", "uki", "usrVerityRootHash",
    "imageDigest",
)
PINS = (
    "EXPECT_COMPOSEFS", "EXPECT_UKI_PE", "EXPECT_IMAGE_DIGEST",
    "EXPECT_PCR11", "MJOLNIR_AK_INVENTORY",
)
DEFAULT_VERIFIER = Path(__file__).resolve().parent / "verify-attestation.py"


def list_nodes(kubectl: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        [kubectl, "get", "mjolnirnodes", "-o", "json"],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout).get("items", [])


def patch_node(kubectl: str, name: str, report: dict[str, Any], verified: bool,
               reasons: list[str]) -> None:
    attestation = {field: report[field] for field in EVIDENCE if field in report}
    attestation["verified"] = verified
    attestation["verifiedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    attestation["reason"] = "; ".join(reasons)
    patch = {"status": {"attestation": attestation}}
    subprocess.run([
        kubectl, "patch", "mjolnirnode", name, "--subresource=status",
        "--type=merge", "-p", json.dumps(patch, sort_keys=True),
    ], check=True)


def verify_node(node: dict[str, Any], name: str, args: argparse.Namespace,
                pins: dict[str, str]) -> tuple[dict[str, Any], bool, list[str]]:
    annotations = (node.get("metadata") or {}).get("annotations") or {}
    raw = annotations.get(ANNOTATION)
    if not raw:
        return {}, False, ["attestation: no report published"]
    try:
        report = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        return {}, False, [f"attestation: invalid report ({exc})"]
    if not isinstance(report, dict):
        return {}, False, ["attestation: report is not an object"]

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(report, handle)
        path = Path(handle.name)
    try:
        cmd = [
            sys.executable, str(args.verifier), "--report", str(path),
            "--expect-composefs", pins["EXPECT_COMPOSEFS"],
            "--expect-uki-pe", pins["EXPECT_UKI_PE"],
            "--expect-image-digest", pins["EXPECT_IMAGE_DIGEST"],
            "--expect-pcr11", pins["EXPECT_PCR11"],
            "--ak-inventory", str(Path(pins["MJOLNIR_AK_INVENTORY"]) / f"{name}.pem"),
            "--max-age", str(args.max_age),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
    finally:
        path.unlink()
    try:
        verdict = json.loads(result.stdout)
    except json.JSONDecodeError:
        return report, False, ["attestation: verifier gave no JSON verdict"]
    reasons = verdict.get("reasons")
    if not isinstance(reasons, list):
        reasons = ["attestation: verifier gave no reason"]
    return report, result.returncode == 0 and verdict.get("verified") is True, reasons

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kubectl", default="kubectl")
    ap.add_argument("--verifier", type=Path, default=DEFAULT_VERIFIER)
    ap.add_argument("--max-age", type=int, default=300,
                    help="maximum report age in seconds (default: 300)")
    args = ap.parse_args()

    pins = {name: os.environ.get(name, "") for name in PINS}
    missing = [name for name, value in pins.items() if not value.strip()]
    if missing:
        print(f"error: missing pinned values: {', '.join(missing)}", file=sys.stderr)
        return 2
    if args.max_age <= 0:
        print("error: --max-age must be positive", file=sys.stderr)
        return 2
    if shutil.which(args.kubectl) is None:
        print(f"error: {args.kubectl} not found", file=sys.stderr)
        return 2
    if not args.verifier.is_file():
        print(f"error: verifier not found: {args.verifier}", file=sys.stderr)
        return 2

    try:
        nodes = list_nodes(args.kubectl)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        print(f"error: cannot list MjolnirNodes: {exc}", file=sys.stderr)
        return 1
    if not nodes:
        print("error: no MjolnirNode CRDs found", file=sys.stderr)
        return 1

    failures: list[str] = []
    for node in nodes:
        name = (node.get("metadata") or {}).get("name")
        if not isinstance(name, str) or not name:
            failures.append("unnamed MjolnirNode")
            continue
        report, verified, reasons = verify_node(node, name, args, pins)

        try:
            patch_node(args.kubectl, name, report, verified, reasons)
        except (OSError, subprocess.CalledProcessError) as exc:
            failures.append(f"{name}: cannot patch status ({exc})")
            continue
        print(f"{name}: verified={str(verified).lower()}")
        if not verified:
            failures.append(f"{name}: {'; '.join(reasons)}")

    for failure in failures:
        print(f"error: {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
