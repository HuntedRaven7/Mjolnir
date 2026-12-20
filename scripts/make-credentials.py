#!/usr/bin/env python3
"""Build a systemd credential directory for provisioning a Mjolnir node.

The output directory is meant to be handed to the provisioning system (mounted
at /run/credentials/@system/, or used with systemd's credential tooling). No
credential value is ever written to stdout or to the repository.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import stat
import sys
from pathlib import Path

PSK = re.compile(r"^[0-9a-fA-F]{64}$")
JOIN_TOKEN = re.compile(r"^[a-z0-9]{6}\.[a-z0-9]{16}$")
CA_HASH = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
ENDPOINT = re.compile(r"^[^:\s]+:(\d{1,5})$")
JOURNAL_SOCKET = re.compile(r"^\S{1,255}$")
IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

# Only these names are safe to remove on regeneration. Sealed reset
# credentials, attestation files and other operator-supplied credentials are
# left alone. mjolnir.image-digest is shared with provision-ak.sh: a supplied
# value overwrites it, otherwise the operator's value stays in place.
OWNED = frozenset({
    "role", "join-token", "ca-cert-hash", "control-plane-endpoint",
    "wifi-ssid", "wifi-psk", "journal.forward_to_socket",
    "mjolnir.network-config", "mjolnir.auto-upgrade", "registry-user",
    "registry-token", "etcd-snapshot-url", "etcd-snapshot-token",
    "varlink-httpd.tls.trust", "postgres-password", "console-jwt-secret",
    "console-bootstrap-token",
})


def valid_endpoint(value: str) -> bool:
    match = ENDPOINT.fullmatch(value)
    return match is not None and 1 <= int(match.group(1)) <= 65535


def write_secret(directory: Path, name: str, value: str) -> None:
    if not value:
        return
    path = directory / name
    path.write_text(value.rstrip("\n") + "\n", encoding="utf-8")
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def canonical_network_config(text: str) -> str | None:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if "=" not in entry:
            return None
        key, value = (part.strip() for part in entry.split("=", 1))
        if key in fields or key not in ("DHCP", "ADDRESS", "GATEWAY", "DNS"):
            return None
        fields[key] = value
    if fields.get("DHCP") == "yes":
        return "DHCP=yes\n" if set(fields) == {"DHCP"} else None
    if "DHCP" in fields or "ADDRESS" not in fields or "DNS" not in fields:
        return None
    for name in ("ADDRESS", "GATEWAY", "DNS"):
        if "%" in fields.get(name, ""):
            return None
    if "/" not in fields["ADDRESS"]:
        return None
    try:
        address = ipaddress.ip_interface(fields["ADDRESS"])
        dns = ipaddress.ip_address(fields["DNS"])
        gateway = (ipaddress.ip_address(fields["GATEWAY"])
                   if "GATEWAY" in fields else None)
    except ValueError:
        return None
    if dns.version != address.version:
        return None
    if gateway is not None and gateway.version != address.version:
        return None
    lines = [f"ADDRESS={address.with_prefixlen}"]
    if gateway is not None:
        lines.append(f"GATEWAY={gateway}")
    lines.append(f"DNS={dns}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, type=Path, help="credential directory to create")
    ap.add_argument("--role", required=True, choices=("control-plane", "worker"))
    ap.add_argument("--join-token")
    ap.add_argument("--ca-cert-hash")
    ap.add_argument("--endpoint")
    ap.add_argument("--wifi-ssid")
    ap.add_argument("--wifi-psk")
    ap.add_argument("--tls-ca", type=Path, help="PEM CA for varlink mTLS client verification")
    ap.add_argument("--journal-forward-socket",
                    help="journald socket address for off-node export")
    ap.add_argument("--registry-user")
    ap.add_argument("--registry-token")
    ap.add_argument("--snapshot-url", help="https destination for etcd snapshots")
    ap.add_argument("--snapshot-token", help="bearer token for the snapshot destination")
    ap.add_argument("--image-digest",
                    help="attested image digest (sha256:<64 hex>) from the signed release manifest")
    ap.add_argument("--postgres-password", help="KubeFlex postgres password")
    ap.add_argument("--console-jwt-secret", help="KubeStellar console JWT secret")
    ap.add_argument("--console-bootstrap-token", help="KubeStellar console bootstrap token")
    ap.add_argument("--network-config", type=Path,
                    help="file with DHCP=yes or ADDRESS/GATEWAY/DNS lines")
    ap.add_argument("--auto-upgrade", choices=("true", "false"),
                    help="opt in to the weekly staged update timer")
    args = ap.parse_args()

    errors: list[str] = []
    if args.role == "worker":
        for label, value, pattern in (
            ("--join-token", args.join_token, JOIN_TOKEN),
            ("--ca-cert-hash", args.ca_cert_hash, CA_HASH),
        ):
            if not value:
                errors.append(f"{label} is required for role worker")
            elif not pattern.fullmatch(value):
                errors.append(f"{label} has an invalid format")
        if not args.endpoint:
            errors.append("--endpoint is required for role worker")
        elif not valid_endpoint(args.endpoint):
            errors.append("--endpoint must be host:port with port 1-65535")
    elif args.role == "control-plane":
        for label, value in (
            ("--postgres-password", args.postgres_password),
            ("--console-jwt-secret", args.console_jwt_secret),
            ("--console-bootstrap-token", args.console_bootstrap_token),
        ):
            if not value:
                errors.append(f"{label} is required for role control-plane")
    if bool(args.wifi_ssid) != bool(args.wifi_psk):
        errors.append("--wifi-ssid and --wifi-psk must be given together")
    if args.wifi_psk and not PSK.fullmatch(args.wifi_psk):
        errors.append("--wifi-psk must be exactly 64 hex characters")
    if args.tls_ca and not args.tls_ca.is_file():
        errors.append(f"--tls-ca file not found: {args.tls_ca}")
    if args.journal_forward_socket and not JOURNAL_SOCKET.fullmatch(args.journal_forward_socket):
        errors.append("--journal-forward-socket must be one address with no whitespace")
    network_config = ""
    if args.network_config:
        if not args.network_config.is_file():
            errors.append(f"--network-config file not found: {args.network_config}")
        else:
            network_config = args.network_config.read_text(encoding="utf-8")
            canonical = canonical_network_config(network_config)
            if canonical is None:
                errors.append("--network-config must be DHCP=yes or ADDRESS/GATEWAY/DNS with valid addresses")
            else:
                network_config = canonical
    if args.registry_user and not args.registry_token:
        errors.append("--registry-token is required with --registry-user")
    if args.registry_token and not args.registry_user:
        errors.append("--registry-user is required with --registry-token")
    if args.snapshot_url and not args.snapshot_url.startswith("https://"):
        errors.append("--snapshot-url must be an https URL")
    if args.snapshot_token and not args.snapshot_url:
        errors.append("--snapshot-token is required with --snapshot-url")
    if args.image_digest and not IMAGE_DIGEST.fullmatch(args.image_digest):
        errors.append("--image-digest must be sha256:<64 hex>")
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 1

    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for entry in args.out.iterdir():
        if entry.is_file() and entry.name in OWNED:
            entry.unlink()
    args.out.chmod(0o700)

    write_secret(args.out, "role", args.role)
    write_secret(args.out, "join-token", args.join_token)
    write_secret(args.out, "ca-cert-hash", args.ca_cert_hash)
    write_secret(args.out, "control-plane-endpoint", args.endpoint)
    write_secret(args.out, "wifi-ssid", args.wifi_ssid)
    write_secret(args.out, "wifi-psk", args.wifi_psk)
    write_secret(args.out, "journal.forward_to_socket", args.journal_forward_socket)
    write_secret(args.out, "mjolnir.network-config", network_config)
    write_secret(args.out, "mjolnir.auto-upgrade", args.auto_upgrade)
    write_secret(args.out, "registry-user", args.registry_user)
    write_secret(args.out, "registry-token", args.registry_token)
    write_secret(args.out, "etcd-snapshot-url", args.snapshot_url)
    write_secret(args.out, "etcd-snapshot-token", args.snapshot_token)
    write_secret(args.out, "mjolnir.image-digest", args.image_digest)
    write_secret(args.out, "postgres-password", args.postgres_password)
    write_secret(args.out, "console-jwt-secret", args.console_jwt_secret)
    write_secret(args.out, "console-bootstrap-token", args.console_bootstrap_token)
    if args.tls_ca:
        (args.out / "varlink-httpd.tls.trust").write_bytes(args.tls_ca.read_bytes())
        (args.out / "varlink-httpd.tls.trust").chmod(stat.S_IRUSR)

    names = sorted(p.name for p in args.out.iterdir() if p.is_file())
    print(f"Wrote {len(names)} credentials to {args.out} (mode 0700, files 0600):")
    for name in names:
        print(f"  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
