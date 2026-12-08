#!/usr/bin/env python3
"""Check the observable first-boot provisioning contract end to end."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import test_pins  # noqa: E402

UNPREFIXED = (
    "role",
    "join-token",
    "ca-cert-hash",
    "control-plane-endpoint",
    "wifi-ssid",
    "wifi-psk",
)
HOMELAB = {
    "HOMELAB_KUBESTELLAR_CONSOLE_SIGN_IN": "homelab-console-sign-in",
    "HOMELAB_KUBESTELLAR_CONSOLE_ALLOWED_LOGINS": "homelab-console-allowed-logins",
    "HOMELAB_KUBESTELLAR_CONSOLE_ADMIN_LOGINS": "homelab-console-admin-logins",
    "HOMELAB_DOMAIN": "homelab-domain",
}

MANIFESTS = ("10-kubestellar-console.yaml", "20-httproute.yaml")


def versions_text() -> str:
    return (ROOT / "include/versions.yml").read_text()


def check_credentials() -> list[str]:
    errors: list[str] = []
    psk = "ab" * 32
    digest = "sha256:" + "cd" * 32
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "cred"
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/make-credentials.py"),
             "--out", str(out), "--role", "worker", "--join-token", "token",
             "--ca-cert-hash", "sha256:" + "a" * 64,
             "--endpoint", "control-plane.example:6443",
             "--wifi-ssid", "homelab", "--wifi-psk", psk,
             "--image-digest", digest],
            capture_output=True, text=True,
        )
        if result.returncode:
            errors.append(f"make-credentials.py failed: {result.stderr.strip()}")
            return errors
        names = {p.name for p in out.iterdir() if p.is_file()}
        for name in UNPREFIXED:
            if name not in names:
                errors.append(f"make-credentials.py: missing {name}")
            if f"mjolnir.{name}" in names:
                errors.append(f"make-credentials.py: unexpected mjolnir.{name}")
        if "mjolnir.image-digest" not in names:
            errors.append("make-credentials.py: dropped mjolnir.image-digest")
        elif (out / "mjolnir.image-digest").read_text().strip() != digest:
            errors.append("make-credentials.py: image digest content changed")
        if "wifi-psk" not in names:
            errors.append("make-credentials.py: missing wifi-psk")
        elif (out / "wifi-psk").read_text().strip() != psk:
            errors.append("make-credentials.py: wifi-psk content changed")

    helper = (ROOT / "src/mjolnir.c").read_text()
    for name in UNPREFIXED:
        if f'read_credential("{name}"' not in helper:
            errors.append(f"mjolnir.c: no longer reads {name}")
    for rel, needle in (("plugins/console/src/attest.c", "mjolnir.image-digest"),
                        ("plugins/console/src/attest-tpm.c", "mjolnir.ak-public.pem"),
                        ("scripts/provision-ak.sh", "mjolnir.ak-public.pem")):
        if needle not in (ROOT / rel).read_text():
            errors.append(f"{rel}: no longer uses {needle}")
    doc = (ROOT / "docs/PROVISIONING.md").read_text()
    for name in UNPREFIXED:
        if f"`{name}`" not in doc:
            errors.append(f"docs/PROVISIONING.md: missing {name}")
    return errors


def check_kubelet() -> list[str]:
    errors: list[str] = []
    text = (ROOT / "files/config/systemd/kubelet.service").read_text()
    for flag in ("--bootstrap-kubeconfig=/etc/kubernetes/bootstrap-kubelet.conf",
                 "--kubeconfig=/etc/kubernetes/kubelet.conf"):
        if flag not in text:
            errors.append(f"kubelet.service: missing {flag}")
    if "--kubeconfig=/var/lib/kubelet/kubeconfig" in text:
        errors.append("kubelet.service: still uses the unprovisioned kubeconfig path")
    if "$KUBELET_KUBEADM_ARGS" not in text:
        errors.append("kubelet.service: dropped $KUBELET_KUBEADM_ARGS")
    return errors


def check_wifi() -> list[str]:
    cc = shutil.which("cc")
    if not cc:
        return ["cc is unavailable; cannot verify WiFi credential validation"]
    source = ROOT / "src/mjolnir.c"
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "wifi-validation.c"
        harness.write_text(
            f'#define main mjolnir_unused_main\n#include "{source}"\n#undef main\n'
            "int main(int argc, char **argv) {\n"
            "    (void)argc;\n"
            "    return valid_wifi_credential(argv[1], argv[2]) ? 0 : 1;\n"
            "}\n"
        )
        binary = Path(tmp) / "wifi-validation"
        compile_result = subprocess.run(
            [cc, "-std=c11", "-I", str(ROOT / "src"), str(harness), "-o", str(binary)],
            capture_output=True, text=True,
        )
        if compile_result.returncode:
            errors.append("WiFi validation harness did not compile: "
                          + compile_result.stderr.strip()[:400])
            return errors
        psk = "ab" * 32
        cases = (
            ("homelab", psk, True),
            ("", psk, False),
            ("a/b", psk, False),
            ("a\nb", psk, False),
            ("a\rb", psk, False),
            ("homelab", "g" * 64, False),
            ("homelab", psk[:-1], False),
            ("homelab", psk.upper(), True),
        )
        for ssid, candidate, expected in cases:
            result = subprocess.run([str(binary), ssid, candidate])
            if (result.returncode == 0) != expected:
                errors.append(
                    f"WiFi validation result wrong for ssid={ssid!r}, "
                    f"psk={candidate[:4]!r}...: expected {expected}"
                )
    return errors


def check_manifests() -> list[str]:
    errors: list[str] = []
    versions = versions_text()
    values: dict[str, str] = {}
    for placeholder, key in HOMELAB.items():
        value = test_pins.pin(versions, key)
        if value is None:
            errors.append(f"include/versions.yml: missing {key} default")
        elif not re.fullmatch(r"[A-Za-z0-9._-]*", value):
            errors.append(f"include/versions.yml: unsafe sed value for {key}")
        else:
            values[placeholder] = value
    if errors:
        return errors

    bst = (ROOT / "elements/k8s/manifests.bst").read_text()
    for placeholder, key in HOMELAB.items():
        if f"s/${{{placeholder}}}/%{{{key}}}/g" not in bst:
            errors.append(f"manifests.bst: no substitution for {placeholder}")
    if r"grep -rn '\${HOMELAB_'" not in bst:
        errors.append("manifests.bst: no guard against surviving placeholders")

    lines = bst.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if "sed -i" in line and "HOMELAB_" in line), None)
    if start is None:
        errors.append("manifests.bst: no homelab sed command")
        return errors
    parts: list[str] = []
    for line in lines[start:]:
        parts.append(line.strip().rstrip("\\").strip())
        if '${manifest}"' in line:
            break
    script = " ".join(parts)
    for placeholder, value in values.items():
        script = script.replace("%{" + HOMELAB[placeholder] + "}", value)
    if "%{" in script:
        errors.append("manifests.bst: unresolved variable in sed command")
        return errors

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        target = root / "usr/share/mjolnir/manifests/kubestellar"
        target.mkdir(parents=True)
        for name in MANIFESTS:
            shutil.copy2(ROOT / "files/manifests/kubestellar" / name, target / name)
        env = dict(os.environ, root=str(root))
        for name in MANIFESTS:
            result = subprocess.run(script, shell=True,
                                    env=dict(env, manifest="kubestellar/" + name),
                                    capture_output=True, text=True)
            if result.returncode:
                errors.append(f"{name}: substitution failed: {result.stderr.strip()}")
                continue
            rendered = (target / name).read_text()
            if "${HOMELAB_" in rendered:
                errors.append(f"{name}: placeholder survived build-time substitution")
            domain = values["HOMELAB_DOMAIN"]
            if f"kubestellar.{domain}" not in rendered:
                errors.append(f"{name}: domain default was not rendered")
        console = (target / MANIFESTS[0]).read_text()
        for placeholder, value in values.items():
            if placeholder != "HOMELAB_DOMAIN" and value not in console:
                errors.append(f"{MANIFESTS[0]}: {placeholder} default was not rendered")
    return errors


def main() -> int:
    errors: list[str] = []
    for check in (check_credentials, check_kubelet, check_wifi, check_manifests):
        errors.extend(check())
    errors.extend(test_pins.check_kured_pins(versions_text()))
    if errors:
        print("Provisioning contract FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Provisioning contract OK (credentials, kubelet, WiFi, manifests, pins)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
