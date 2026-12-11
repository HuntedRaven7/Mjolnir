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
    "HOMELAB_STORAGE_NODE": "homelab-storage-node",
}

MANIFESTS = ("10-kubestellar-console.yaml", "20-httproute.yaml")


def versions_text() -> str:
    return (ROOT / "include/versions.yml").read_text()


def credential_run(out: Path, **options: str) -> subprocess.CompletedProcess[str]:
    values = {
        "role": "worker",
        "join-token": "abcdef.0123456789abcdef",
        "ca-cert-hash": "sha256:" + "a" * 64,
        "endpoint": "cp.example:6443",
        "postgres-password": "pg-pass",
        "console-jwt-secret": "jwt-secret",
        "console-bootstrap-token": "boot-token",
    }
    values.update(options)
    argv = [sys.executable, str(ROOT / "scripts/make-credentials.py"),
            "--out", str(out)]
    for name, value in values.items():
        argv.extend((f"--{name}", value))
    return subprocess.run(argv, capture_output=True, text=True)


def check_credentials() -> list[str]:
    errors: list[str] = []
    psk = "ab" * 32
    digest = "sha256:" + "cd" * 32
    network_input = "  ADDRESS= 192.0.2.10/24\n\tDNS=\t192.0.2.1\n"
    network = "ADDRESS=192.0.2.10/24\nDNS=192.0.2.1\n"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "cred"
        config = Path(tmp) / "network.conf"
        config.write_text(network_input, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/make-credentials.py"),
             "--out", str(out), "--role", "worker",
             "--join-token", "abcdef.0123456789abcdef",
             "--ca-cert-hash", "sha256:" + "a" * 64,
             "--endpoint", "control-plane.example:6443",
             "--wifi-ssid", "homelab", "--wifi-psk", psk,
             "--image-digest", digest, "--network-config", str(config),
             "--auto-upgrade", "true",
             "--postgres-password", "pg-pass",
             "--console-jwt-secret", "jwt-secret",
             "--console-bootstrap-token", "boot-token"],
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
        if "mjolnir.network-config" not in names:
            errors.append("make-credentials.py: dropped mjolnir.network-config")
        elif (out / "mjolnir.network-config").read_text() != network:
            errors.append("make-credentials.py: network config content changed")
        if "mjolnir.auto-upgrade" not in names:
            errors.append("make-credentials.py: dropped mjolnir.auto-upgrade")
        elif (out / "mjolnir.auto-upgrade").read_text().strip() != "true":
            errors.append("make-credentials.py: auto-upgrade credential content changed")
        if "wifi-psk" not in names:
            errors.append("make-credentials.py: missing wifi-psk")
        elif (out / "wifi-psk").read_text().strip() != psk:
            errors.append("make-credentials.py: wifi-psk content changed")
        for name, value in (("postgres-password", "pg-pass"),
                            ("console-jwt-secret", "jwt-secret"),
                            ("console-bootstrap-token", "boot-token")):
            if not (out / name).exists():
                errors.append(f"make-credentials.py: missing {name}")
            elif (out / name).read_text().strip() != value:
                errors.append(f"make-credentials.py: {name} content changed")

    with tempfile.TemporaryDirectory() as tmp:
        bad_config = Path(tmp) / "bad-network.conf"
        bad_config.write_text("ADDRESS=192.0.2.10/24\n", encoding="utf-8")
        rejected = Path(tmp) / "rejected-cred"
        bad = subprocess.run(
            [sys.executable, str(ROOT / "scripts/make-credentials.py"),
             "--out", str(rejected), "--role", "control-plane",
             "--network-config", str(bad_config),
             "--postgres-password", "pg-pass",
             "--console-jwt-secret", "jwt-secret",
             "--console-bootstrap-token", "boot-token"],
            capture_output=True, text=True,
        )
        if bad.returncode == 0 or (rejected / "mjolnir.network-config").exists():
            errors.append("make-credentials.py accepted a static network config without DNS")
        bare_config = Path(tmp) / "bare-network.conf"
        bare_config.write_text("ADDRESS=192.0.2.10\nDNS=192.0.2.1\n", encoding="utf-8")
        bare_rejected = Path(tmp) / "bare-cred"
        bare = subprocess.run(
            [sys.executable, str(ROOT / "scripts/make-credentials.py"),
             "--out", str(bare_rejected), "--role", "control-plane",
             "--network-config", str(bare_config),
             "--postgres-password", "pg-pass",
             "--console-jwt-secret", "jwt-secret",
             "--console-bootstrap-token", "boot-token"],
            capture_output=True, text=True,
        )
        if bare.returncode == 0 or (bare_rejected / "mjolnir.network-config").exists():
            errors.append("make-credentials.py accepted an address without a CIDR prefix")
        family_config = Path(tmp) / "family-network.conf"
        family_config.write_text("ADDRESS=192.0.2.10/24\nDNS=2001:db8::53\n", encoding="utf-8")
        family_rejected = Path(tmp) / "family-cred"
        family = subprocess.run(
            [sys.executable, str(ROOT / "scripts/make-credentials.py"),
             "--out", str(family_rejected), "--role", "control-plane",
             "--network-config", str(family_config),
             "--postgres-password", "pg-pass",
             "--console-jwt-secret", "jwt-secret",
             "--console-bootstrap-token", "boot-token"],
            capture_output=True, text=True,
        )
        if family.returncode == 0 or (family_rejected / "mjolnir.network-config").exists():
            errors.append("make-credentials.py accepted a DNS address from another family")

        complete = {
            "role": "control-plane",
            "postgres-password": "pg-pass",
            "console-jwt-secret": "jwt-secret",
            "console-bootstrap-token": "boot-token",
        }
        complete_out = Path(tmp) / "complete-control-plane"
        if credential_run(complete_out, **complete).returncode:
            errors.append("make-credentials.py rejected a complete control-plane credential set")
        else:
            for name in ("postgres-password", "console-jwt-secret",
                         "console-bootstrap-token"):
                if not (complete_out / name).is_file():
                    errors.append(f"make-credentials.py: control-plane missing {name}")
        for index, missing in enumerate(("postgres-password", "console-jwt-secret",
                                         "console-bootstrap-token")):
            incomplete = dict(complete)
            incomplete[missing] = ""
            out = Path(tmp) / f"incomplete-{index}"
            result = credential_run(out, **incomplete)
            if result.returncode == 0 or (out / "role").exists():
                errors.append(
                    f"make-credentials.py accepted control-plane credentials without {missing}")

    helper = (ROOT / "src/mjolnir.c").read_text()
    for name in UNPREFIXED:
        if f'read_credential("{name}"' not in helper:
            errors.append(f"mjolnir.c: no longer reads {name}")
    for name in ("journal.forward_to_socket", "mjolnir.network-config", "mjolnir.auto-upgrade"):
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


def check_credential_formats() -> list[str]:
    errors: list[str] = []
    cases = (
        ("valid join token", {"join-token": "abc123.0123456789abcdef"}, True),
        ("uppercase join token", {"join-token": "ABC123.0123456789abcdef"}, False),
        ("short join token", {"join-token": "abcdef.0123456789abcde"}, False),
        ("token without dot", {"join-token": "abcdef0123456789abcdef"}, False),
        ("64-hex CA hash", {"ca-cert-hash": "sha256:" + "a" * 64}, True),
        ("short CA hash", {"ca-cert-hash": "sha256:" + "a" * 63}, False),
        ("long CA hash", {"ca-cert-hash": "sha256:" + "a" * 65}, False),
        ("non-hex CA hash", {"ca-cert-hash": "sha256:" + "g" * 64}, False),
        ("lowest port", {"endpoint": "cp.example:1"}, True),
        ("highest port", {"endpoint": "cp.example:65535"}, True),
        ("port zero", {"endpoint": "cp.example:0"}, False),
        ("port above range", {"endpoint": "cp.example:65536"}, False),
    )
    with tempfile.TemporaryDirectory() as tmp:
        for index, (label, options, accepted) in enumerate(cases):
            out = Path(tmp) / f"format-{index}"
            result = credential_run(out, **options)
            if (result.returncode == 0) != accepted:
                errors.append(f"credential format {label}: exit {result.returncode}, "
                              f"expected {'accept' if accepted else 'reject'}")
            elif not accepted and (out / "role").exists():
                errors.append(f"credential format {label}: wrote credentials after rejecting")
    return errors


def check_credential_cleanup() -> list[str]:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "cred"
        out.mkdir(mode=0o700)
        operator = {
            "mjolnir.ak-public.pem": "AK PUBLIC KEY\n",
            "mjolnir.image-digest": "sha256:" + "cd" * 32 + "\n",
            "reset-confirm.cred": "sealed confirm\n",
            "reset-lone-cp.cred": "sealed lone cp\n",
            "mjolnir.boot-report": "true\n",
        }
        stale = ("registry-token", "etcd-snapshot-token", "mjolnir.auto-upgrade",
                 "varlink-httpd.tls.trust")
        for name, value in operator.items():
            (out / name).write_text(value, encoding="utf-8")
        for name in stale:
            (out / name).write_text("old\n", encoding="utf-8")
        result = credential_run(out, **{
            "postgres-password": "pg-pass",
            "console-jwt-secret": "jwt-secret",
            "console-bootstrap-token": "boot-token",
        })
        if result.returncode:
            return [f"credential regeneration failed: {result.stderr.strip()}"]
        for name, value in operator.items():
            if not (out / name).exists() or (out / name).read_text() != value:
                errors.append(f"credential regeneration changed operator file {name}")
        for name in stale:
            if (out / name).exists():
                errors.append(f"credential regeneration left stale owned file {name}")
        for name, value in (("postgres-password", "pg-pass"),
                            ("console-jwt-secret", "jwt-secret"),
                            ("console-bootstrap-token", "boot-token")):
            if not (out / name).exists() or (out / name).read_text().strip() != value:
                errors.append(f"credential regeneration did not refresh {name}")
    return errors


def check_role_gate() -> list[str]:
    errors: list[str] = []
    cc = shutil.which("cc")
    if not cc:
        return ["cc is unavailable; cannot verify role credential handling"]
    source = ROOT / "src/mjolnir.c"
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "role-gate.c"
        harness.write_text(
            "#define main mjolnir_unused_main\n"
            f'#include "{source}"\n'
            "#undef main\n"
            "int main(int argc, char **argv) {\n"
            "    (void)argc;\n"
            '    return !strcmp(argv[1], "init") ? cmd_init() : cmd_join();\n'
            "}\n"
        )
        binary = Path(tmp) / "role-gate"
        compiled = subprocess.run(
            [cc, "-std=c11", "-I", str(ROOT / "src"), str(harness), "-o", str(binary)],
            capture_output=True, text=True,
        )
        if compiled.returncode:
            errors.append("role gate harness did not compile: "
                          + compiled.stderr.strip()[:400])
            return errors
        cred_dir = Path(tmp) / "cred"
        cred_dir.mkdir()
        env = dict(os.environ, CREDENTIALS_DIRECTORY=str(cred_dir))
        for command, valid, other in (("init", "control-plane", "worker"),
                                      ("join", "worker", "control-plane")):
            for label, role, expected in (("different role", other, 0),
                                          ("missing role", None, 1),
                                          ("unknown role", "storage", 1)):
                for entry in cred_dir.iterdir():
                    entry.unlink()
                if role is not None:
                    (cred_dir / "role").write_text(role + "\n", encoding="utf-8")
                result = subprocess.run([str(binary), command], capture_output=True,
                                        text=True, env=env)
                if result.returncode != expected:
                    errors.append(f"{command} with {label}: exit {result.returncode}, "
                                  f"expected {expected}")
                elif expected == 0 and "nothing to do" not in result.stderr:
                    errors.append(f"{command} with {label}: did not skip cleanly")
    return errors


def check_console_secrets() -> list[str]:
    errors: list[str] = []
    cc = shutil.which("cc")
    if not cc:
        return ["cc is unavailable; cannot verify console Secret creation"]
    source = ROOT / "src/mjolnir.c"
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "apply-secrets.c"
        harness.write_text(
            r'''#define _GNU_SOURCE
#include <fcntl.h>
#include <stdlib.h>
#include <unistd.h>
int fake_execv(const char *path, char *const argv[]);
#define main mjolnir_unused_main
#define execv fake_execv
''' + f'#include "{source}"\n' + r'''
#undef execv
#undef main
int fake_execv(const char *path, char *const argv[]) {
    const char *log = getenv("MJOLNIR_TEST_EXEC_LOG");
    if (log) {
        int fd = open(log, O_WRONLY | O_CREAT | O_APPEND, 0600);
        if (fd >= 0) {
            char line[4096];
            size_t n = (size_t)snprintf(line, sizeof(line), "%s", path);
            for (int i = 1; argv[i] && n + 1 < sizeof(line); i++)
                n += (size_t)snprintf(line + n, sizeof(line) - n, " %s", argv[i]);
            if (n < sizeof(line)) line[n++] = '\n';
            write(fd, line, n);
            close(fd);
        }
    }
    _exit(0);
}
int main(void) { return cmd_apply(); }
''',
            encoding="utf-8",
        )
        binary = Path(tmp) / "apply-secrets"
        compiled = subprocess.run(
            [cc, "-std=c11", "-I", str(ROOT / "src"), str(harness), "-o", str(binary)],
            capture_output=True, text=True,
        )
        if compiled.returncode:
            errors.append("console Secret harness did not compile: "
                          + compiled.stderr.strip()[:400])
            return errors
        cred_dir = Path(tmp) / "cred"
        cred_dir.mkdir()
        secrets = (
            ("postgres-password", "kubeflex-system", "postgres-postgresql",
             "postgres-password", "pg-pass"),
            ("console-jwt-secret", "kubestellar-console", "kubestellar-console-jwt",
             "jwt-secret", "jwt-secret-value"),
            ("console-bootstrap-token", "kubestellar-console",
             "kubestellar-console-bootstrap", "bootstrap-token", "boot-token"),
        )
        for name, _, _, _, value in secrets:
            (cred_dir / name).write_text(value + "\n", encoding="utf-8")
        log = Path(tmp) / "exec.log"
        env = dict(os.environ, CREDENTIALS_DIRECTORY=str(cred_dir),
                   MJOLNIR_TEST_EXEC_LOG=str(log))
        for _ in range(2):
            result = subprocess.run([str(binary)], capture_output=True, text=True,
                                    env=env)
            if result.returncode:
                errors.append(f"apply exited {result.returncode}: {result.stderr.strip()}")
                return errors
        lines = log.read_text().splitlines()
        prefix = "/usr/bin/kubectl --kubeconfig /etc/kubernetes/admin.conf"
        apply_line = f"{prefix} apply -f -"
        namespace_files = (
            "/usr/share/mjolnir/manifests/kubestellar/01-namespace.yaml",
            "/usr/share/mjolnir/manifests/kubestellar/30-console-namespace.yaml",
        )
        rollout = (f"{prefix} -n kube-system rollout status "
                   "daemonset/cilium --timeout=10m")
        ends = [i for i, line in enumerate(lines) if line == rollout]
        if len(ends) != 2:
            errors.append(f"apply issued {len(ends)} rollouts, expected two")
            return errors
        runs = (lines[:ends[0] + 1], lines[ends[0] + 1:ends[1] + 1])
        for run_lines in runs:
            first_secret = min((i for i, line in enumerate(run_lines)
                                if "create secret generic" in line), default=-1)
            for path in namespace_files:
                positions = [i for i, line in enumerate(run_lines)
                             if f"-f {path}" in line]
                if len(positions) != 1:
                    errors.append(f"apply did not apply {path.rsplit('/', 1)[-1]} once")
                elif first_secret < 0 or positions[0] > first_secret:
                    errors.append(f"{path.rsplit('/', 1)[-1]} must be applied before Secrets")
            for _, namespace, name, key, value in secrets:
                create = (f"{prefix} create secret generic {name} "
                          f"--namespace={namespace} --from-literal={key}={value} "
                          "--dry-run=client -o yaml")
                if run_lines.count(create) != 1:
                    errors.append(f"apply did not create the {name} Secret from its credential")
            if run_lines.count(apply_line) != len(secrets):
                errors.append("Secrets are not applied with kubectl apply (not idempotent)")
            manifest = next((i for i, line in enumerate(run_lines)
                             if "-f /usr/share/mjolnir/manifests/" in line
                             and not any(path in line for path in namespace_files)), None)
            last_secret = max((i for i, line in enumerate(run_lines)
                               if line == apply_line), default=-1)
            if manifest is None or manifest < last_secret:
                errors.append("Secrets must be applied before the remaining manifests")
        if sorted(runs[0]) != sorted(runs[1]):
            errors.append("a second apply issued different commands")

        (cred_dir / "console-jwt-secret").unlink()
        missing_log = Path(tmp) / "missing.log"
        missing_env = dict(env, MJOLNIR_TEST_EXEC_LOG=str(missing_log))
        result = subprocess.run([str(binary)], capture_output=True, text=True,
                                env=missing_env)
        if result.returncode != 1:
            errors.append(f"apply with a missing credential exited {result.returncode}, expected 1")
        elif any("-f /usr/share/mjolnir/manifests/" in line
                 for line in missing_log.read_text().splitlines()):
            errors.append("apply continued to manifests with a missing credential")
    return errors


def check_ak_provisioning() -> list[str]:
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir()
        log = Path(tmp) / "tpm.log"
        fake = """#!/usr/bin/env bash
name=$(basename "$0")
printf '%s' "$name" >> "$TPM_LOG"
for arg in "$@"; do printf ' %s' "$arg" >> "$TPM_LOG"; done
printf '\\n' >> "$TPM_LOG"
if [ "$name" = tpm2_createak ]; then
  while [ $# -gt 0 ]; do
    if [ "$1" = -u ]; then printf 'AK PUBLIC\\n' > "$2"; fi
    shift
  done
fi
"""
        for name in ("tpm2_createprimary", "tpm2_createak", "tpm2_evictcontrol"):
            tool = bin_dir / name
            tool.write_text(fake)
            tool.chmod(0o755)
        cred_dir = Path(tmp) / "cred"
        env = dict(os.environ, TPM_LOG=str(log),
                   PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
        result = subprocess.run(
            [str(ROOT / "scripts/provision-ak.sh"),
             "--digest", "sha256:" + "cd" * 32, "--cred-dir", str(cred_dir)],
            capture_output=True, text=True, env=env,
        )
        if result.returncode:
            return [f"provision-ak.sh failed: {result.stderr.strip()}"]
        lines = log.read_text().splitlines()
        primary = next((line for line in lines
                        if line.startswith("tpm2_createprimary ")), "")
        context = next((arg for arg in primary.split() if arg.endswith("primary.ctx")), "")
        createak = next((line for line in lines if line.startswith("tpm2_createak ")), "")
        if not context or f"-C {context}" not in createak:
            errors.append("provision-ak.sh did not pass the temporary primary context to createak")
    return errors


def check_kubeadm_init() -> list[str]:
    text = (ROOT / "files/config/kubeadm-init.yaml").read_text()
    if "serverTLSBootstrap" in text:
        return ["kubeadm-init.yaml enables server TLS bootstrap with no CSR approver"]
    return []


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


def check_network() -> list[str]:
    errors: list[str] = []
    cc = shutil.which("cc")
    if not cc:
        return ["cc is unavailable; cannot verify network credential validation"]
    source = ROOT / "src/mjolnir.c"
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "network-validation.c"
        harness.write_text(
            f'#define main mjolnir_unused_main\n#include "{source}"\n#undef main\n'
            "int main(int argc, char **argv) {\n"
            "    struct network_config c;\n"
            "    (void)argc;\n"
            "    if (!parse_network_config(argv[1], &c)) return 2;\n"
            "    char out[1024];\n"
            "    render_network_config(&c, out, sizeof(out));\n"
            "    fputs(out, stdout);\n"
            "    return 0;\n"
            "}\n"
        )
        binary = Path(tmp) / "network-validation"
        compiled = subprocess.run(
            [cc, "-std=c11", "-I", str(ROOT / "src"), str(harness), "-o", str(binary)],
            capture_output=True, text=True,
        )
        if compiled.returncode:
            errors.append("network validation harness did not compile: "
                          + compiled.stderr.strip()[:400])
            return errors
        dhcp = "[Match]\nName=*\n\n[Network]\nDHCP=yes\n"
        cases = (
            ("DHCP=yes\n", 0, dhcp),
            ("ADDRESS=192.0.2.10/24\nDNS=192.0.2.1\n", 0,
             "[Match]\nName=*\n\n[Network]\nDNS=192.0.2.1\n\n"
             "[Address]\nAddress=192.0.2.10/24\n"),
            ("ADDRESS=2001:db8::10/64\nGATEWAY=2001:db8::1\nDNS=2001:db8::53\n", 0,
             "Gateway=2001:db8::1\n\n[Address]\nAddress=2001:db8::10/64\n"),
            ("  DHCP=yes\n", 0, dhcp),
            ("\tADDRESS=192.0.2.10/24\n  DNS=192.0.2.1\n", 0,
             "[Match]\nName=*\n\n[Network]\nDNS=192.0.2.1\n\n"
             "[Address]\nAddress=192.0.2.10/24\n"),
            ("ADDRESS= 192.0.2.10/24\nDNS=\t192.0.2.1\n", 0,
             "[Match]\nName=*\n\n[Network]\nDNS=192.0.2.1\n\n"
             "[Address]\nAddress=192.0.2.10/24\n"),
            ("DHCP= yes\n", 0, dhcp),
            ("ADDRESS=192.0.2.10/24\nDNS=2001:db8::53\n", 2, None),
            ("ADDRESS=2001:db8::10/64\nGATEWAY=192.0.2.1\nDNS=2001:db8::53\n", 2, None),
            ("ADDRESS=fe80::1%eth0/64\nDNS=2001:db8::53\n", 2, None),
            ("DHCP=no\n", 2, None),
            ("ADDRESS=192.0.2.10\nDNS=192.0.2.1\n", 2, None),
            ("ADDRESS=192.0.2.999/24\nDNS=192.0.2.1\n", 2, None),
            ("ADDRESS=192.0.2.10/33\nDNS=192.0.2.1\n", 2, None),
            ("ADDRESS=192.0.2.10/\nDNS=192.0.2.1\n", 2, None),
            ("ADDRESS=192.0.2.10/24\n", 2, None),
            ("DHCP=yes\nADDRESS=192.0.2.10/24\nDNS=192.0.2.1\n", 2, None),
            ("UNKNOWN=yes\n", 2, None),
            ("DNS=192.0.2.1\nDNS=192.0.2.2\n", 2, None),
        )
        for value, expected_code, expected_text in cases:
            result = subprocess.run([str(binary), value], capture_output=True, text=True)
            if result.returncode != expected_code:
                errors.append(f"network config {value!r}: exit {result.returncode}, "
                              f"expected {expected_code}")
            elif expected_text and expected_text not in result.stdout:
                errors.append(f"network config {value!r}: rendered {result.stdout!r}")
    return errors


def check_network_canonical() -> list[str]:
    errors: list[str] = []
    cc = shutil.which("cc")
    if not cc:
        return ["cc is unavailable; cannot verify canonical network credentials"]
    source = ROOT / "src/mjolnir.c"
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "network-render.c"
        harness.write_text(
            f'#define main mjolnir_unused_main\n#include "{source}"\n#undef main\n'
            "int main(int argc, char **argv) {\n"
            "    struct network_config c;\n"
            "    (void)argc;\n"
            "    if (!parse_network_config(argv[1], &c)) return 2;\n"
            "    char out[1024];\n"
            "    render_network_config(&c, out, sizeof(out));\n"
            "    fputs(out, stdout);\n"
            "    return 0;\n"
            "}\n"
        )
        binary = Path(tmp) / "network-render"
        compiled = subprocess.run(
            [cc, "-std=c11", "-I", str(ROOT / "src"), str(harness), "-o", str(binary)],
            capture_output=True, text=True,
        )
        if compiled.returncode:
            errors.append("network render harness did not compile: "
                          + compiled.stderr.strip()[:400])
            return errors
        cases = (
            (" DHCP = yes \n", "DHCP=yes\n", "[Network]\nDHCP=yes\n"),
            ("  ADDRESS= 192.0.2.10/24\n\tDNS=\t192.0.2.1\n",
             "ADDRESS=192.0.2.10/24\nDNS=192.0.2.1\n",
             "DNS=192.0.2.1\n\n[Address]\nAddress=192.0.2.10/24\n"),
            ("GATEWAY=10.0.0.1\nADDRESS=10.0.0.5/8\nDNS=1.1.1.1\n",
             "ADDRESS=10.0.0.5/8\nGATEWAY=10.0.0.1\nDNS=1.1.1.1\n",
             "Gateway=10.0.0.1\n\n[Address]\nAddress=10.0.0.5/8\n"),
            ("ADDRESS=2001:0db8::10/64\nDNS=2001:0db8::53\n",
             "ADDRESS=2001:db8::10/64\nDNS=2001:db8::53\n",
             "DNS=2001:db8::53\n\n[Address]\nAddress=2001:db8::10/64\n"),
        )
        for index, (raw, canonical, rendered) in enumerate(cases):
            config = Path(tmp) / f"input-{index}.conf"
            config.write_text(raw, encoding="utf-8")
            out = Path(tmp) / f"cred-{index}"
            generated = subprocess.run(
                [sys.executable, str(ROOT / "scripts/make-credentials.py"),
                 "--out", str(out), "--role", "control-plane",
                 "--postgres-password", "pg-pass",
                 "--console-jwt-secret", "jwt-secret",
                 "--console-bootstrap-token", "boot-token",
                 "--network-config", str(config)],
                capture_output=True, text=True,
            )
            if generated.returncode:
                errors.append(f"generator rejected accepted form {raw!r}: "
                              + generated.stderr.strip())
                continue
            credential = (out / "mjolnir.network-config").read_text()
            if credential != canonical:
                errors.append(f"generator wrote {credential!r}, expected {canonical!r}")
                continue
            parsed = subprocess.run([str(binary), credential], capture_output=True, text=True)
            if parsed.returncode:
                errors.append(f"helper rejected canonical credential {credential!r}")
            elif rendered not in parsed.stdout:
                errors.append(f"helper rendered {parsed.stdout!r} without {rendered!r}")
        rejected = (
            ("ADDRESS=fe80::1%eth0/64\nDNS=2001:db8::53\n", "zone id in ADDRESS"),
            ("ADDRESS=192.0.2.10/24\nGATEWAY=fe80::1%eth0\nDNS=192.0.2.1\n",
             "zone id in GATEWAY"),
            ("ADDRESS=192.0.2.10/24\nDNS=fe80::1%eth0\n", "zone id in DNS"),
        )
        for index, (raw, label) in enumerate(rejected, start=len(cases)):
            config = Path(tmp) / f"rejected-{index}.conf"
            config.write_text(raw, encoding="utf-8")
            out = Path(tmp) / f"rejected-cred-{index}"
            generated = subprocess.run(
                [sys.executable, str(ROOT / "scripts/make-credentials.py"),
                 "--out", str(out), "--role", "control-plane",
                 "--postgres-password", "pg-pass",
                 "--console-jwt-secret", "jwt-secret",
                 "--console-bootstrap-token", "boot-token",
                 "--network-config", str(config)],
                capture_output=True, text=True,
            )
            if generated.returncode == 0 or (out / "mjolnir.network-config").exists():
                errors.append(f"generator accepted {label}")
        direct_bad = (
            "ADDRESS=192.0.2.10/24\nDNS=2001:db8::53\n",
            "ADDRESS=2001:db8::10/64\nGATEWAY=192.0.2.1\nDNS=2001:db8::53\n",
        )
        for credential in direct_bad:
            parsed = subprocess.run([str(binary), credential], capture_output=True, text=True)
            if parsed.returncode != 2:
                errors.append(f"helper accepted cross-family credential {credential!r}")
    return errors


def check_auto_upgrade() -> list[str]:
    errors: list[str] = []
    cc = shutil.which("cc")
    if not cc:
        return ["cc is unavailable; cannot verify auto-upgrade opt-in"]
    source = ROOT / "src/mjolnir.c"
    with tempfile.TemporaryDirectory() as tmp:
        harness = Path(tmp) / "auto-upgrade.c"
        harness.write_text(
            "static const char *reload0, *reload1;\n"
            "#define main mjolnir_unused_main\n"
            f'#include "{source}"\n'
            "#undef main\n"
            "int main(int argc, char **argv) {\n"
            "    (void)argc;\n"
            "    reload0 = RELOAD_ARGV[0];\n"
            "    reload1 = RELOAD_ARGV[1];\n"
            "    ensure_timer_link(argv[1], argv[2], argv[3], !strcmp(argv[4], \"true\"));\n"
            "    printf(\"%s %s\\n\", reload0, reload1);\n"
            "    return 0;\n"
            "}\n"
        )
        binary = Path(tmp) / "auto-upgrade"
        compiled = subprocess.run(
            [cc, "-std=c11", "-I", str(ROOT / "src"), str(harness), "-o", str(binary)],
            capture_output=True, text=True,
        )
        if compiled.returncode:
            errors.append("auto-upgrade harness did not compile: "
                          + compiled.stderr.strip()[:400])
            return errors
        wants = Path(tmp) / "wants"
        wants.mkdir()
        link = wants / "mjolnir-upgrade.timer"
        target = "/usr/lib/systemd/system/mjolnir-upgrade.timer"

        def run(enabled: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(binary), str(wants), str(link), target, enabled],
                capture_output=True, text=True,
            )

        result = run("true")
        if result.returncode or not link.is_symlink() or os.readlink(link) != target:
            errors.append("auto-upgrade did not create the timer wants symlink")
        if result.stdout.strip() != "/usr/bin/systemctl daemon-reload":
            errors.append("auto-upgrade did not request a systemd daemon-reload")
        result = run("true")
        if result.returncode or not link.is_symlink() or os.readlink(link) != target:
            errors.append("auto-upgrade is not idempotent")
        os.unlink(link)
        os.symlink(wants / "wrong.timer", link)
        result = run("true")
        if result.returncode or os.readlink(link) != target:
            errors.append("auto-upgrade did not replace a stale timer wants link")
        result = run("false")
        if result.returncode or link.is_symlink() or link.exists():
            errors.append("auto-upgrade false did not remove the timer wants link")
        result = run("false")
        if result.returncode:
            errors.append("auto-upgrade false is not idempotent")
    helper = source.read_text()
    for needle in ("run(RELOAD_ARGV)",
                   "activate_timer(UPGRADE_WANTS, UPGRADE_LINK, UPGRADE_TARGET, enabled)"):
        if needle not in helper:
            errors.append(f"mjolnir.c: auto-upgrade is not wired to daemon-reload: {needle}")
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
    for check in (check_credentials, check_credential_formats, check_credential_cleanup,
                  check_role_gate, check_console_secrets, check_ak_provisioning,
                  check_kubeadm_init, check_kubelet, check_wifi, check_network,
                  check_network_canonical, check_auto_upgrade, check_manifests):
        errors.extend(check())
    errors.extend(test_pins.check_kured_pins(versions_text()))
    if errors:
        print("Provisioning contract FAILED:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("Provisioning contract OK (credentials, kubelet, WiFi, network, manifests, pins)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
