#!/usr/bin/env bash
# Build a UEFI live ISO: systemd-boot loads a dracut-generated initramfs whose
# dmsquash-live module mounts /LiveOS/squashfs.img from the ISO as the live
# root. That root holds the static Go installer, podman/skopeo/bootc and
# systemd. Only argv is used to run programs; install-time kernel arguments
# are never added (the signed UKI owns its own cmdline).
#
# Host prerequisites: podman, mtools (mformat, mcopy, mmd), mksquashfs,
# xorriso and tar. A host Go toolchain is optional: without one the static
# installer is built in the pinned Go container from include/versions.yml.
#
# Usage: IMAGE=ghcr.io/huntedraven7/mjolnir@sha256:<64 hex> \
#          ./installer/build-iso.sh [amd64|arm64]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD="$ROOT/build/iso"
OUT="$ROOT/dist"
VERSIONS="$ROOT/include/versions.yml"

ARCH="${1:-${ARCH:-amd64}}"
case "$ARCH" in
  amd64) EFI_ARCH=x64; BOOT_EFI=BOOTX64.EFI; GOARCH=amd64 ;;
  arm64) EFI_ARCH=aa64; BOOT_EFI=BOOTAA64.EFI; GOARCH=arm64 ;;
  *) echo "unsupported arch: $ARCH (expected amd64 or arm64)" >&2; exit 2 ;;
esac
EFI_BOOT_PATH="/usr/lib/systemd/boot/efi/systemd-boot${EFI_ARCH}.efi"

die() { echo "ERROR: $*" >&2; exit 1; }

# include/versions.yml is the single source of truth for build images. Both
# references are digests; a mutable tag is never used as an image source.
yaml_value() {
  sed -n -E "s/^[[:space:]]*$1:[[:space:]]*\"([^\"]+)\".*/\1/p" "$VERSIONS" | head -n1
}

pin() {
  local value
  value="$(yaml_value "$1")"
  [ -n "$value" ] || die "missing pin '$1' in $VERSIONS"
  [[ "$value" =~ ^sha256:[0-9a-f]{64}$ ]] || die "invalid digest for '$1': $value"
  printf '%s' "$value"
}

BASE_DIGEST="$(pin installer-base-image-digest)"
GO_DIGEST="$(pin installer-go-image-digest)"
BASE_IMAGE="quay.io/fedora/fedora-bootc@${BASE_DIGEST}"
GO_IMAGE="docker.io/library/golang@${GO_DIGEST}"

# The image to install comes from the environment or, when configured, from
# versions.yml. It must be digest-pinned as well, and it is never a credential.
IMAGE="${IMAGE:-$(yaml_value installer-image)}"
[[ "$IMAGE" =~ ^[[:alnum:]._-]+(:[0-9]+)?(/[[:alnum:]._-]+)+@sha256:[0-9a-f]{64}$ ]] \
  || die "IMAGE must be a digest-pinned reference (ghcr.io/huntedraven7/mjolnir@sha256:<64 hex>); got '${IMAGE:-<unset>}'"

for tool in podman mformat mcopy mmd mksquashfs xorriso tar; do
  command -v "$tool" >/dev/null || die "missing tool: $tool"
done

# Always start from a clean staging tree: podman cp fails when a destination
# from an earlier layout (or an interrupted run) still exists, e.g. a regular
# file where it wants to create a directory.
rm -rf "$BUILD"
mkdir -p "$BUILD"/{esp/EFI/BOOT,esp/loader/entries,esp/LiveOS,squashfs/opt,squashfs/etc}
mkdir -p "$OUT"
ROOTFS="$BUILD/squashfs"
INSTALL_BIN=/opt/mjolnir-install

echo "==> building static installer"
if command -v go >/dev/null 2>&1; then
  (cd "$ROOT/installer" && GOOS=linux GOARCH="$GOARCH" CGO_ENABLED=0 \
    go build -trimpath -ldflags='-s -w' -o "$ROOTFS$INSTALL_BIN" .)
else
  echo "host go not found; building in pinned $GO_IMAGE"
  podman run --rm --network=none \
    -e GOOS=linux -e GOARCH="$GOARCH" -e CGO_ENABLED=0 -e GOCACHE=/tmp/gocache \
    -v "$ROOT/installer:/src:ro" -v "$ROOTFS/opt:/out" -w /src \
    "$GO_IMAGE" go build -trimpath -ldflags='-s -w' -o /out/mjolnir-install .
fi

echo "==> staging live root filesystem from $BASE_IMAGE"
# dracut needs a running container, so start one with an idle PID 1. A unique
# name keeps the build safe when more than one checkout builds at once.
CID="mjolnir-iso-root-$$"
podman rm -f "$CID" >/dev/null 2>&1 || true
CID=$(podman run -d --name "$CID" "$BASE_IMAGE" sleep infinity)
trap 'podman rm -f "$CID" >/dev/null 2>&1 || true' EXIT
# Stage the complete base filesystem. Cherry-picking binaries left the live
# root without helpers referenced by systemd units (lvm, udevadm,
# systemd-tmpfiles, hwdb, ...), which produced failed units on real hardware.
# The export resolves the base image's ostree hardlinks.
podman export "$CID" | tar -x -C "$ROOTFS"
# The ostree object store is only needed to resolve those hardlinks.
rm -rf "$ROOTFS/sysroot"
# Documentation, locales and development data are not needed in an installer.
# Keep /usr/lib/firmware: the live image still has to drive real hardware.
rm -rf "$ROOTFS/usr/share/doc" "$ROOTFS/usr/share/man" \
  "$ROOTFS/usr/share/locale" "$ROOTFS/usr/share/help" \
  "$ROOTFS/usr/share/icons" "$ROOTFS/usr/share/backgrounds" \
  "$ROOTFS/usr/share/sounds" "$ROOTFS/usr/lib/debug" \
  "$ROOTFS/usr/src" "$ROOTFS/usr/include" "$ROOTFS/var/cache" \
  "$ROOTFS/var/lib/dnf"
if [ -d "$ROOTFS/usr/lib/systemd/system" ]; then
  find "$ROOTFS/usr/lib/systemd/system" -name 'sshd*' -delete
fi

# Headless configuration: only the pinned image and filesystem are baked in.
# Secrets come from systemd credentials at boot, never from this file.
cat > "$ROOTFS/etc/mjolnir-installer.json" <<EOF
{"image":"$IMAGE","filesystem":"btrfs"}
EOF
chmod 644 "$ROOTFS/etc/mjolnir-installer.json"
install -Dm644 "$ROOT/installer/systemd/mjolnir-installer.service" \
  "$ROOTFS/usr/lib/systemd/system/mjolnir-installer.service"
mkdir -p "$ROOTFS/usr/lib/systemd/system/multi-user.target.wants"
ln -sf ../mjolnir-installer.service \
  "$ROOTFS/usr/lib/systemd/system/multi-user.target.wants/mjolnir-installer.service"

echo "==> building live root squashfs"
mksquashfs "$ROOTFS" "$BUILD/esp/LiveOS/squashfs.img" -noappend -comp xz -no-xattrs

echo "==> building initramfs with dracut"
# The bootc image ships dracut but not the live-root modules. Vendor the
# version-matched modules (see installer/dracut-modules/README.md) into the
# throwaway container; they are used only to build this ISO.
for module in 90dmsquash-live 99img-lib; do
  podman exec "$CID" rm -rf "/usr/lib/dracut/modules.d/$module" 2>/dev/null || true
  podman cp "$ROOT/installer/dracut-modules/$module" \
    "$CID:/usr/lib/dracut/modules.d/$module"
done
KVER=""
for moduledir in "$ROOTFS"/usr/lib/modules/*/; do
  [ -d "$moduledir" ] || continue
  KVER="$(basename "$moduledir")"
  break
done
[ -n "$KVER" ] || die "no kernel version in $BASE_IMAGE"
# OSTree makes /root a symlink to var/roothome. dracut's create_directories
# tries to recreate that symlink in the initramfs staging tree, where the
# target does not exist, and fails with "dracut-install: ERROR: installing
# '/root'". The live root was already exported above, so normalising /root
# in this throwaway container only affects initramfs generation.
podman exec "$CID" bash -c 'if [ -L /root ]; then rm -f /root && mkdir /root; fi'
# --no-hostonly is required: dmsquash-live refuses to run in host-only mode.
# isofs is needed to read the ISO once the firmware hands over to the kernel.
podman exec "$CID" dracut --no-hostonly --kver "$KVER" \
  --add 'dmsquash-live img-lib' --add-drivers isofs --force /tmp/initramfs.img
podman cp "$CID:/tmp/initramfs.img" "$BUILD/esp/initrd.img"
podman cp "$CID:/usr/lib/modules/$KVER/vmlinuz" "$BUILD/esp/vmlinuz"

echo "==> assembling ESP"
BOOT_SOURCE="${SYSTEMD_BOOT_EFI:-}"
EFI_HINT="install a systemd-boot EFI package on the host (systemd-boot-unsigned on Fedora, systemd-boot-efi on Debian/Ubuntu; provides $EFI_BOOT_PATH), set SYSTEMD_BOOT_EFI=<existing EFI binary path>, or use a pinned base image that contains $EFI_BOOT_PATH"
if [ -n "$BOOT_SOURCE" ]; then
  [ -f "$BOOT_SOURCE" ] || die "SYSTEMD_BOOT_EFI='$BOOT_SOURCE' does not exist; $EFI_HINT"
  cp "$BOOT_SOURCE" "$BUILD/esp/EFI/BOOT/$BOOT_EFI"
elif podman cp "$CID:$EFI_BOOT_PATH" \
     "$BUILD/esp/EFI/BOOT/$BOOT_EFI" 2>/dev/null; then
  :
elif [ -f "$EFI_BOOT_PATH" ]; then
  cp "$EFI_BOOT_PATH" "$BUILD/esp/EFI/BOOT/$BOOT_EFI"
else
  die "no systemd-boot EFI binary found at '$EFI_BOOT_PATH' on the host or in the pinned base image; $EFI_HINT"
fi

cat > "$BUILD/esp/loader/loader.conf" <<'EOF'
default mjolnir
timeout 5
editor no
EOF
# selinux=0: the full base brings its SELinux policy, but the squashfs-backed
# live root cannot set the security xattrs systemd wants and it aborts with
# "Failed to allocate manager object". SELinux is not needed in the installer.
cat > "$BUILD/esp/loader/entries/mjolnir.conf" <<'EOF'
title Mjolnir Installer
linux /vmlinuz
initrd /initrd.img
options console=tty0 console=ttyS0,115200 root=live:CDLABEL=MJOLNIR_INSTALL rd.live.dir=/LiveOS rd.live.squashimg=squashfs.img rd.live.overlay.overlayfs=1 selinux=0
EOF
# mformat needs an existing image file, and xorriso resolves -e relative to
# the ISO root, so the FAT image must live inside $BUILD/esp. It has to hold
# both the kernel and the dracut initramfs.
EFI_IMG="$BUILD/esp/efi.img"
# 192M holds the kernel + dracut initramfs (~125M) with headroom, without
# wasting another 64M in every ISO.
truncate -s 192M "$EFI_IMG"
mformat -i "$EFI_IMG" -F ::
mmd -i "$EFI_IMG" ::EFI ::EFI/BOOT ::loader ::loader/entries
mcopy -i "$EFI_IMG" "$BUILD/esp/EFI/BOOT/$BOOT_EFI" ::EFI/BOOT/$BOOT_EFI
mcopy -i "$EFI_IMG" "$BUILD/esp/loader/loader.conf" ::loader/loader.conf
mcopy -i "$EFI_IMG" "$BUILD/esp/loader/entries/mjolnir.conf" ::loader/entries/mjolnir.conf
mcopy -i "$EFI_IMG" "$BUILD/esp/vmlinuz" ::vmlinuz
mcopy -i "$EFI_IMG" "$BUILD/esp/initrd.img" ::initrd.img

echo "==> writing ISO"
ISO="$OUT/mjolnir-installer-${ARCH}.iso"
xorriso -as mkisofs -o "$ISO" -R -J -joliet-long -V MJOLNIR_INSTALL \
  -eltorito-alt-boot -e efi.img -no-emul-boot --efi-boot-part --efi-boot-image \
  "$BUILD/esp"
echo "wrote $ISO"
