#!/usr/bin/env python3
"""Verify that the image contains everything bootc needs to install and boot.

This is a static check; the full install+boot test (`just disk`, `just vm`)
requires a real root user namespace and is documented in docs/BUILD.md.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

PODMAN = os.environ.get("PODMAN", "podman").split()
image = sys.argv[1] if len(sys.argv) > 1 else "mjolnir:latest"

required = [
    "/usr/lib/bootc/install/00-defaults.toml",
    "/usr/lib/systemd/systemd",
    "/usr/bin/bootc",
    "/usr/bin/kubeadm",
    "/usr/bin/kubelet",
    "/usr/bin/containerd",
    "/usr/bin/runc",
    "/usr/bin/varlink-httpd",
    "/usr/bin/mjolnir-helper",
    "/usr/bin/mjolnir-fleet",
    "/usr/lib/systemd/system/mjolnir-fleet-varlink.socket",
    "/usr/lib/systemd/system/mjolnir-fleet-publish.timer",
    "/usr/share/mjolnir/manifests/crds/mjolnirnodes.yaml",
    "/usr/share/mjolnir/manifests/kured/kured.yaml",
    "/usr/lib/bootc/kargs.d/50-volatile.toml",
    "/usr/lib/bootc/kargs.d/60-journal-console.toml",
    "/usr/lib/repart.d/20-mjolnir-state.conf",
    "/etc/crypttab",
    "/usr/lib/systemd/system/mjolnir-state-enroll.service",
    "/usr/lib/systemd/system/mjolnir-state-unlocked.service",
    "/usr/lib/systemd/system/mjolnir-state-unseal-failed.service",
    "/usr/lib/systemd/system/systemd-cryptsetup@mjolnir\\x2dstate.service.d/10-mjolnir-failure.conf",
    "/usr/lib/systemd/system/mjolnir-reset-node-identity.service",
    "/usr/lib/systemd/system/mjolnir-reset-etcd-data.service",
    "/usr/lib/systemd/system/mjolnir-reset-full.service",
    "/usr/lib/systemd/system/mjolnir-etcd-snapshot.service",
    "/usr/lib/systemd/system/mjolnir-etcd-snapshot.timer",
    "/usr/lib/systemd/system/mjolnir-boot-report.service",
    "/usr/lib/systemd/system/var-lib-mjolnir.mount",
    "/usr/lib/systemd/system/var-lib-etcd.mount",
    "/usr/lib/systemd/system/var-lib-containerd.mount",
    "/usr/lib/systemd/system/var-lib-kubelet.mount",
    "/usr/lib/systemd/system/var-log-journal.mount",
    "/usr/lib/tmpfiles.d/mjolnir-volatile.conf",
    "/usr/lib/systemd/system/mjolnir-factory-reset.target",
    "/usr/bin/nmcli",
    "/usr/bin/wpa_supplicant",
    "/etc/mjolnir/kubeadm-init.yaml",
    "/usr/share/mjolnir/manifests/cilium/00-cilium.yaml",
    "/usr/lib/systemd/system/mjolnir-init.service",
    "/usr/lib/systemd/system/varlink-httpd.socket",
    "/boot/mjolnir-composefs-digest.txt",
    "/boot/mjolnir-debug/mjolnir-debug.conf",
    "/usr/lib/bootc/kargs.d/40-console.toml",
]

# Use podman mount from a created container to inspect the full tree quickly.
name = "mjolnir-boot-assets"
subprocess.run(PODMAN + ["rm", "-f", name], capture_output=True)
subprocess.run(PODMAN + ["create", "--name", name, image], check=True)
try:
    out = subprocess.run(
        PODMAN + ["export", name], check=True, stdout=subprocess.PIPE
    ).stdout
except Exception as exc:
    print(f"failed to export image: {exc}", file=sys.stderr)
    raise SystemExit(1)
finally:
    subprocess.run(PODMAN + ["rm", "-f", name], capture_output=True)

# tarfile can read from a bytes buffer; import here to keep the top small.
import io  # noqa: E402
import tarfile  # noqa: E402

with tarfile.open(fileobj=io.BytesIO(out), mode="r:") as tf:
    names = set(m.name.lstrip("./") for m in tf.getmembers())

errors = [f"missing {p}" for p in required if p.lstrip("/") not in names]
if "usr/lib/systemd/system/mjolnir-reboot.timer" in names:
    errors.append("obsolete mjolnir-reboot.timer is still present (kured replaces it)")

# The signed loader must be in the tree whose digest is pinned; the UKIs must
# live under /boot, which composefs empties before hashing.
loaders = [n for n in names if n.startswith("usr/lib/systemd/boot/efi/")
           and n.endswith(".efi.signed")]
if not loaders:
    errors.append("missing signed systemd-boot loader")
primary = [n for n in names if n.startswith("boot/EFI/Linux/") and n.endswith(".efi")]
debug = [n for n in names if n.startswith("boot/mjolnir-debug/") and n.endswith(".efi")]
if len(primary) != 1:
    errors.append(f"expected one bootc-managed UKI, found {len(primary)}: {primary}")
if len(debug) != 1:
    errors.append(f"expected one debug UKI, found {len(debug)}: {debug}")
if "usr/share/mjolnir/composefs-digest.txt" in names:
    errors.append("composefs digest file inside the hashed rootfs is self-referential")

kernels = [n for n in names if n.startswith("usr/lib/modules/") and n.endswith("/vmlinuz")]
if not kernels:
    errors.append("missing kernel (usr/lib/modules/<ver>/vmlinuz)")
else:
    for k in kernels:
        initramfs = k.rsplit("/", 1)[0] + "/initramfs.img"
        if initramfs not in names:
            errors.append(f"missing initramfs for {k}")

inspect = subprocess.run(
    PODMAN + ["inspect", image], check=True, capture_output=True, text=True
).stdout
meta = json.loads(inspect)[0]
cfg = meta.get("Config", {})
labels = cfg.get("Labels", {})
if labels.get("containers.bootc") != "1":
    errors.append("missing containers.bootc=1 label")

if errors:
    print("Boot asset check FAILED:", file=sys.stderr)
    for e in errors:
        print(f"  - {e}", file=sys.stderr)
    raise SystemExit(1)
print("Boot asset check passed")
