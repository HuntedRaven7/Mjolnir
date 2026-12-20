#!/usr/bin/env python3
"""Static guard for the headless live-ISO installer contract.

Reads repository sources only: no network, no Go toolchain, no built image and
no installed systemd units. Every assertion protects a user-visible guarantee
of the installer described in docs/INSTALLER.md.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "installer"
UNIT = INSTALLER / "systemd" / "mjolnir-installer.service"
BUILD_ISO = INSTALLER / "build-iso.sh"
JUSTFILE = ROOT / "Justfile"
VERSIONS = ROOT / "include" / "versions.yml"

# Installer CLI options. Go declares these through the flag package
# (flag.String("config", ...)); the same option appears as --config on the
# command line. Both spellings are accepted by _has_flag below.
FLAGS = (
    "config",
    "yes",
    "dry-run",
    "version",
    "credentials-dir",
    "image",
    "disk",
    "role",
    "encrypt",
)
CONFIG_FIELDS = (
    "image",
    "disk",
    "role",
    "hostname",
    "ssid",
    "psk",
    "registryUser",
    "registryToken",
    "filesystem",
    "encrypted",
    "reboot",
)
CREDENTIAL_NAMES = (
    "role",
    "wifi-ssid",
    "wifi-psk",
    "registry-user",
    "registry-token",
    "join-token",
    "ca-cert-hash",
    "control-plane-endpoint",
    "varlink-httpd.tls.trust",
    "mjolnir.network-config",
    "mjolnir.image-digest",
    "mjolnir.ak-public.pem",
    "postgres-password",
    "console-jwt-secret",
    "console-bootstrap-token",
)
LOOKUP_PATHS = (
    "CREDENTIALS_DIRECTORY",
    "/run/credentials/mjolnir-installer.service",
    "/run/credentials/@system",
)
FIRST_BOOT = (
    "role",
    "join-token",
    "ca-cert-hash",
    "control-plane-endpoint",
    "wifi-ssid",
    "wifi-psk",
)
INSTALL_ARGV = (
    "podman",
    "pull",
    "run",
    "--rm",
    "--privileged",
    "--pid=host",
    "/dev:/dev",
    "--tmpfs",
    "/run/udev",
    "/var/lib/containers",
    "bootc",
    "install",
    "to-disk",
    "--composefs-backend",
    "--wipe",
    "--filesystem",
    "btrfs",
    "--bootloader",
    "systemd",
    "--block-setup",
    "tpm2-luks",
)
ESP_STAGING = (
    "systemd-creds",
    "encrypt",
    "--name=",
    "--with-key=tpm2",
    "--tpm2-public-key=",
    "objcopy",
    "-O",
    "binary",
    "-j",
    ".pcrpkey",
)

SHELL_PATTERNS = (
    re.compile(r"--karg\b"),
    re.compile(r"/bin/(?:sh|bash|zsh)\b"),
    re.compile(r"\bsh\s+-c\b"),
    re.compile(r"\bbash\s+-c\b"),
    re.compile(r"\b(?:python3?|perl|ruby)\b"),
)
DIGEST_LITERAL = re.compile(r"\bsha256:[0-9a-fA-F]{64}\b")
TAGGED_IMAGE = re.compile(
    r"(?:ghcr\.io|quay\.io|docker\.io)/[^\s\"'`:]+:(?:latest|testing|stable|main)\b"
)
# Staging targets <mnt>/loader/credentials. Go builds it with
# filepath.Join(mnt, "loader", "credentials"); a literal path is equivalent.
ESP_DEST = re.compile(
    r"/loader/credentials/?"
    r"""|\b(?:filepath|path)\.Join\([^()\n]*["']loader["']\s*,\s*["']credentials["']\s*\)"""
)


def _require(errors: list[str], ok: bool, message: str) -> None:
    if not ok:
        errors.append(message)


def _has_flag(go: str, name: str) -> bool:
    """True when a CLI option is registered via flag.* or spelled as --name."""
    if re.search(rf"--{re.escape(name)}\b", go) is not None:
        return True
    return re.search(rf"\bflag\.\w+\([^)\n]*[\"']{re.escape(name)}[\"']", go) is not None


def _has_esp_credentials_dir(text: str) -> bool:
    """True for a literal or joined <mnt>/loader/credentials destination."""
    return ESP_DEST.search(text) is not None


def _recipe(text: str, name: str) -> str:
    """Return a just recipe body without depending on the `just` binary."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(rf"^{re.escape(name)}(?:\s[^:]*)?:", line):
            body: list[str] = []
            for following in lines[i + 1 :]:
                if following and not following[0].isspace():
                    break
                body.append(following)
            return "\n".join(body)
    return ""


def _import_names(text: str) -> set[str]:
    names: set[str] = set()
    for line in text.splitlines():
        if line.startswith("ImportCredential="):
            value = line.split("=", 1)[1].strip().split("=")[0].strip()
            names.add(value.rsplit("/", 1)[-1])
    return names


def check_no_shell_or_karg(errors: list[str], texts: dict[str, str]) -> None:
    """The runner uses argv only; the signed UKI owns the kernel cmdline."""
    for label in ("go", "unit"):
        for pattern in SHELL_PATTERNS:
            match = pattern.search(texts[label])
            _require(
                errors,
                match is None,
                f"{label}: forbidden command/cmdline pattern {pattern.pattern!r}: "
                f"{match.group(0)!r}" if match else "",
            )


def check_flags_and_config(errors: list[str], go: str) -> None:
    for flag in FLAGS:
        _require(
            errors,
            _has_flag(go, flag),
            f"installer: missing flag --{flag}",
        )
    for field in CONFIG_FIELDS:
        _require(errors, field in go, f"installer: missing JSON config field {field}")
    _require(
        errors,
        "encoding/json" in go,
        "installer: headless JSON config is not decoded",
    )


def check_no_hardcoded_image(errors: list[str], go: str) -> None:
    match = DIGEST_LITERAL.search(go)
    _require(
        errors,
        match is None,
        f"installer: hardcoded image digest {match.group(0)!r}"
        if match
        else "",
    )
    match = TAGGED_IMAGE.search(go)
    _require(
        errors,
        match is None,
        f"installer: hardcoded mutable image ref {match.group(0)!r}"
        if match
        else "",
    )
    _require(
        errors,
        _has_flag(go, "image") and re.search(r'json:"image|"image"', go) is not None,
        "installer: image must come from --image or the JSON config",
    )


def check_credentials(errors: list[str], go: str) -> None:
    for name in CREDENTIAL_NAMES:
        _require(errors, name in go, f"installer: missing credential name {name}")
    for path in LOOKUP_PATHS:
        _require(errors, path in go, f"installer: missing credential lookup {path}")
    _require(
        errors,
        _has_flag(go, "credentials-dir"),
        "installer: missing credential lookup --credentials-dir",
    )
    _require(
        errors,
        "--password-stdin" in go and "login" in go,
        "installer: registry token must go to podman login --password-stdin",
    )
    _require(
        errors,
        bool(re.search(r"redact", go, re.IGNORECASE)),
        "installer: dry-run must redact secret values",
    )
    _require(
        errors,
        _has_flag(go, "dry-run"),
        "installer: dry-run flag missing",
    )
    staged_enroll = [
        line
        for line in go.splitlines()
        if "mjolnir.enroll" in line.lower()
        and (
            "encrypt" in line.lower()
            or "copy" in line.lower()
            or _has_esp_credentials_dir(line)
        )
    ]
    _require(
        errors,
        not staged_enroll,
        "installer: mjolnir.enroll is one-shot and must never be staged on the ESP",
    )


def check_validation(errors: list[str], go: str) -> None:
    normalized = re.sub(r"\\+", "", go)
    lowered = go.lower()
    for role in ("control-plane", "worker"):
        _require(errors, role in go, f"installer: missing role validation for {role}")
    _require(
        errors,
        "^[a-z0-9]{6}.[a-z0-9]{16}$" in normalized,
        "installer: join-token validation pattern regressed",
    )
    _require(
        errors,
        "^sha256:[a-f0-9]{64}$" in normalized,
        "installer: sha256 digest validation pattern regressed",
    )
    for keyword in ("disk", "removable", "mount", "boot"):
        _require(errors, keyword in lowered, f"installer: disk eligibility ignores {keyword}")
    _require(
        errors,
        bool(re.search(r"20\s*(?:\*|<<)\s*(?:1024|1|30)|20_?000_?000_?000", normalized)),
        "installer: missing 20 GiB minimum disk size check",
    )
    _require(
        errors,
        "port" in lowered,
        "installer: control-plane endpoint port is not validated",
    )


def check_install_flow(errors: list[str], go: str) -> None:
    for token in INSTALL_ARGV:
        _require(errors, token in go, f"installer: install argv missing {token}")
    _require(
        errors,
        "wipefs" in go.lower(),
        "installer: optional wipefs step missing",
    )


def check_esp_staging(errors: list[str], go: str) -> None:
    for token in ESP_STAGING:
        _require(errors, token in go, f"installer: ESP credential staging missing {token}")
    _require(
        errors,
        _has_esp_credentials_dir(go),
        'installer: ESP credentials must be staged under loader/credentials '
        '(filepath.Join(mnt, "loader", "credentials"))',
    )
    _require(
        errors,
        "pcrpkey" in go.lower(),
        "installer: TPM2 public key must come from the signed UKI .pcrpkey",
    )


def check_unit(errors: list[str], unit: str) -> None:
    _require(
        errors,
        "ExecStart=/opt/mjolnir-install --yes --config /etc/mjolnir-installer.json" in unit,
        "unit: ExecStart must run the installed binary headlessly with --yes and --config",
    )
    names = _import_names(unit)
    for name in FIRST_BOOT:
        _require(errors, name in names, f"unit: missing ImportCredential={name}")
    _require(
        errors,
        "LoadCredential=" not in unit,
        "unit: LoadCredential= fails when optional credentials are absent; use ImportCredential=",
    )
    _require(
        errors,
        re.search(r"^\[Install\]$", unit, re.MULTILINE) is not None
        and "WantedBy=multi-user.target" in unit,
        "unit: [Install] WantedBy=multi-user.target missing",
    )
    for key in ("StandardOutput=journal+console", "StandardError=journal+console"):
        _require(errors, key in unit, f"unit: {key} missing")


def check_build_iso(errors: list[str], build: str) -> None:
    _require(
        errors,
        "include/versions.yml" in build,
        "build-iso.sh: must read pins from include/versions.yml",
    )
    _require(
        errors,
        "versions.yml" in build and re.search(r"\b(?:grep|yq|awk|sed)\b", build) is not None,
        "build-iso.sh: no pin extraction from include/versions.yml",
    )
    match = DIGEST_LITERAL.search(build)
    _require(
        errors,
        match is None,
        f"build-iso.sh: hardcoded digest {match.group(0)!r} instead of a versions.yml pin"
        if match
        else "",
    )
    for token in ("CGO_ENABLED=0", "/opt/mjolnir-install", "mjolnir-installer.service"):
        _require(errors, token in build, f"build-iso.sh: missing {token}")


def check_justfile(errors: list[str], justfile: str) -> None:
    iso = _recipe(justfile, "iso")
    _require(
        errors,
        bool(iso) and "installer/build-iso.sh" in iso,
        "Justfile: iso recipe must call installer/build-iso.sh",
    )
    static = _recipe(justfile, "test-static")
    _require(
        errors,
        "python3 tests/test_installer.py" in static,
        "Justfile: test-static must run tests/test_installer.py",
    )
    _require(
        errors,
        justfile.count("tests/test_installer.py") == 1,
        "Justfile: tests/test_installer.py must appear exactly once",
    )


def main() -> int:
    go_files = sorted(INSTALLER.rglob("*.go")) if INSTALLER.is_dir() else []
    required = (UNIT, BUILD_ISO, JUSTFILE, VERSIONS)
    missing = [str(path.relative_to(ROOT)) for path in required if not path.is_file()]
    if not go_files:
        missing.append("installer/*.go")
    if missing:
        print("Installer contract FAILED (missing sources):", file=sys.stderr)
        for path in missing:
            print(f"  - {path}", file=sys.stderr)
        return 1

    texts = {
        "go": "\n".join(path.read_text() for path in go_files),
        "unit": UNIT.read_text(),
        "build": BUILD_ISO.read_text(),
        "justfile": JUSTFILE.read_text(),
        "versions": VERSIONS.read_text(),
    }
    errors: list[str] = []
    check_no_shell_or_karg(errors, texts)
    check_flags_and_config(errors, texts["go"])
    check_no_hardcoded_image(errors, texts["go"])
    check_credentials(errors, texts["go"])
    check_validation(errors, texts["go"])
    check_install_flow(errors, texts["go"])
    check_esp_staging(errors, texts["go"])
    check_unit(errors, texts["unit"])
    check_build_iso(errors, texts["build"])
    check_justfile(errors, texts["justfile"])

    if errors:
        print("Installer contract FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Installer contract passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
