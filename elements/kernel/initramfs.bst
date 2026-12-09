kind: script
description: |
  Kernel, modules and initramfs for bootc. The FSDK kernel element installs
  vmlinuz and modules under /usr/lib/modules/<version>; dracut generates a
  systemd initramfs with bootc's compiled composefs root setup. The generated
  archive is then stripped of shells and shell hooks so the shipped boot
  artifact obeys hard rule 1.

build-depends:
- base/sandbox-tools.bst
# bootc brings the 51bootc and 50ostree dracut modules, initramfs-setup and
# ostree-prepare-root. Without them dracut never prepares the composefs
# deployment at /sysroot, so systemd-volatile-root finds no /sysroot/usr.
- mgmt/bootc.bst
- freedesktop-sdk.bst:components/fakecap.bst
- freedesktop-sdk.bst:components/dracut.bst
- freedesktop-sdk.bst:components/cryptsetup.bst
# dracut's crypt module depends on dm, whose check requires dmsetup. FSDK's
# cryptsetup element ships only libdevmapper; lvm2.bst provides the binary.
- freedesktop-sdk.bst:components/lvm2.bst
# systemd-repart creates the encrypted state partition with Format=btrfs and
# invokes mkfs.btrfs in the initramfs.
- freedesktop-sdk.bst:components/btrfs-progs.bst
- freedesktop-sdk.bst:components/tpm2-tss.bst
- freedesktop-sdk.bst:components/linux.bst
- freedesktop-sdk.bst:components/linux-firmware.bst
- freedesktop-sdk.bst:components/systemd.bst
- freedesktop-sdk.bst:components/kmod.bst
- freedesktop-sdk.bst:components/cpio.bst
- freedesktop-sdk.bst:components/zstd.bst
- filename: config/files-src.bst
  config:
    location: /config
- filename: kernel/initramfs-src.bst
  config:
    location: /initramfs-tools
- filename: mgmt/bootc.bst
  config:
    location: /bootc

environment:
  LD_PRELOAD: /usr/libexec/fakecap/fakecap.so
  FAKECAP_DB: /fakecap

variables:
  strip-binaries: ''

config:
  commands:
  - mkdir -p /fakecap /tmp /var/tmp /run
  - |
    set -eux
    version="$(ls -1 /usr/lib/modules | head -n1)"
    test -n "${version}"
    test -f "/usr/lib/modules/${version}/vmlinuz"
    echo "Kernel version: ${version}"
    # TPM2-backed LUKS needs cryptsetup, its systemd token plugin and tpm2-tss
    # in the initramfs. Under systemd.volatile=yes /etc/crypttab is tmpfs at
    # runtime, so the build-time copy below is what early boot reads.
    # FSDK splits debug symbols into /usr/lib/debug; a bare -name match picks
    # the .debug file, which is not a loadable cryptsetup token plugin.
    token=$(find /usr/lib /usr/lib64 -path '*/debug/*' -prune -o \
      -name 'libcryptsetup-token-systemd-tpm2.so*' -print -quit 2>/dev/null || true)
    test -n "${token}"
    echo "TPM2 cryptsetup token plugin: ${token}"
    if [ -n "${token}" ]; then
      install -Dm644 "${token}" /usr/lib/cryptsetup/libcryptsetup-token-systemd-tpm2.so
    fi
    install -Dm644 /config/crypttab /etc/crypttab
    install -Dm644 /config/dracut/50-mjolnir-tpm2.conf \
      /etc/dracut.conf.d/50-mjolnir-tpm2.conf
    install -Dm644 /config/tmpfiles.d/mjolnir-initrd-pcr.conf \
      /usr/lib/tmpfiles.d/mjolnir-initrd-pcr.conf
    # The PCR policy failure is reported by an OnFailure drop-in on the
    # cryptsetup instance. Stage both files for dracut's install_items so the
    # wires exist in the initramfs, not just in the booted rootfs.
    install -Dm644 /config/systemd/mjolnir-state-unseal-failed.service \
      /usr/lib/systemd/system/mjolnir-state-unseal-failed.service
    # Enroll before cryptsetup attaches the state mapping. cryptenroll needs the
    # LUKS header lock, which is held for as long as the mapping is live.
    install -Dm644 /config/systemd/mjolnir-state-enroll.service \
      /usr/lib/systemd/system/mjolnir-state-enroll.service
    mkdir -p /usr/lib/systemd/system/cryptsetup.target.wants
    ln -sf /usr/lib/systemd/system/mjolnir-state-enroll.service \
      /usr/lib/systemd/system/cryptsetup.target.wants/mjolnir-state-enroll.service
    # systemd-repart must create MjolnirState before the initrd reads crypttab
    # and starts cryptsetup. Stage the compiled tool, the image's own repart.d
    # definitions and ordering drop-ins. The device comes from the ESP label.
    repart_bin=$(command -v systemd-repart)
    test -n "${repart_bin}" || { echo "systemd-repart is missing" >&2; exit 1; }
    if [ "${repart_bin}" != /usr/bin/systemd-repart ]; then
      install -Dm755 "${repart_bin}" /usr/bin/systemd-repart
    fi
    mkfs_bin=$(command -v mkfs.btrfs)
    test -n "${mkfs_bin}" || { echo "mkfs.btrfs is missing" >&2; exit 1; }
    if [ "${mkfs_bin}" != /usr/bin/mkfs.btrfs ]; then
      install -Dm755 "${mkfs_bin}" /usr/bin/mkfs.btrfs
    fi
    install -Dm644 /config/repart.d/10-mjolnir-esp.conf \
      /usr/lib/repart.d/10-mjolnir-esp.conf
    install -Dm644 /config/repart.d/20-mjolnir-state.conf \
      /usr/lib/repart.d/20-mjolnir-state.conf
    install -d /usr/lib/systemd/system/cryptsetup.target.d
    cat > /usr/lib/systemd/system/cryptsetup.target.d/10-mjolnir-repart.conf <<'EOF'
    [Unit]
    Requires=systemd-repart.service
    After=systemd-repart.service
    EOF
    install -Dm644 /config/systemd/systemd-repart.service.d/10-mjolnir-disk.conf \
      /usr/lib/systemd/system/systemd-repart.service.d/10-mjolnir-disk.conf
    esc=$(printf '%s' '\x2d')
    install -Dm644 "/config/systemd/systemd-cryptsetup@mjolnir${esc}state.service.d/10-mjolnir-failure.conf" \
      "/usr/lib/systemd/system/systemd-cryptsetup@mjolnir${esc}state.service.d/10-mjolnir-failure.conf"
    # FSDK installs shared libraries in the multiarch libdir but ships an empty
    # /etc/ld.so.conf. dracut-install resolves DT_NEEDED from that file plus
    # /lib and /usr/lib, so with an empty config the initramfs contains no libc
    # and /init panics with "error while loading shared libraries".
    LIBDIR=""
    for candidate in /usr/lib/x86_64-linux-gnu/libc.so.6 \
                     /usr/lib/*/libc.so.6 /usr/lib/libc.so.6; do
      if [ -f "$candidate" ]; then LIBDIR=$(dirname "$candidate"); break; fi
    done
    test -n "$LIBDIR" || { echo "no libc.so.6 in the initramfs sandbox" >&2; exit 1; }
    {
      echo /lib
      echo /usr/lib
      echo "$LIBDIR"
    } > /etc/ld.so.conf
    echo "dracut library path: $LIBDIR"
    # bootc-root-setup mounts the composefs deployment onto /sysroot. Both it
    # and systemd-volatile-root are unordered members of initrd-root-fs.target,
    # but volatile-root resolves /sysroot/usr and fails in emergency mode if it
    # wins that race. Order it after the root setup that makes /usr exist.
    install -d /usr/lib/systemd/system/systemd-volatile-root.service.d
    cat > /usr/lib/systemd/system/systemd-volatile-root.service.d/10-after-bootc.conf <<'EOF'
    [Unit]
    After=bootc-root-setup.service
    Requires=bootc-root-setup.service
    EOF
    # dracut requires modules.dep in the sandbox root /usr/lib/modules.
    depmod -a "${version}"
    mkdir -p "%{install-root}/usr/lib/modules"
    cp -a "/usr/lib/modules/${version}" "%{install-root}/usr/lib/modules/"
    # bootc's dracut module installs only a compiled helper and a native
    # systemd unit. Its module-setup.sh is a build-time script; nothing from it
    # is copied into the initramfs as a shell payload.
    mkdir -p /usr/lib/dracut/modules.d/51bootc
    cp /bootc/usr/lib/dracut/modules.d/51bootc/module-setup.sh \
       /usr/lib/dracut/modules.d/51bootc/module-setup.sh
    cp /bootc/usr/lib/systemd/system/bootc-root-setup.service \
       /usr/lib/systemd/system/bootc-root-setup.service
    install -Dm755 /bootc/usr/lib/bootc/initramfs-setup \
       /usr/lib/bootc/initramfs-setup

    # Keep dracut's diagnostics visible when BST truncates the build log.
    if ! dracut --no-hostonly --zstd --reproducible --no-machineid \
           --kver "${version}" \
           --kernel-image "/usr/lib/modules/${version}/vmlinuz" \
           --add bootc \
           --install /usr/lib/systemd/system/systemd-volatile-root.service.d/10-after-bootc.conf \
           --fstab --verbose -f /initramfs.raw > /tmp/dracut.log 2>&1; then
      tail -80 /tmp/dracut.log >&2
      exit 1
    fi
    /initramfs-tools/sanitize-initramfs.sh /initramfs.raw /initramfs.img
    # Prove /init can load before the image is sealed into a UKI.
    for lib in libc.so.6 libgcc_s.so.1; do
      lsinitrd /initramfs.img | grep -q "/$lib" || {
        echo "initramfs is missing $lib" >&2
        exit 1
      }
    done
    # Prove the root setup and first-boot repart artifacts are in the initramfs.
    for f in bootc-root-setup.service initramfs-setup 10-after-bootc.conf \
             systemd-repart systemd-repart.service 10-mjolnir-repart.conf \
             mkfs.btrfs 10-mjolnir-disk.conf 10-mjolnir-esp.conf 20-mjolnir-state.conf; do
      lsinitrd /initramfs.img | grep -q "$f" || {
        echo "initramfs is missing $f" >&2
        exit 1
      }
    done
    # Prove the PCR failure report travels with the initramfs. A drop-in in
    # the rootfs alone cannot fire before switch-root.
    for f in usr/lib/systemd/system/mjolnir-state-unseal-failed.service \
             10-mjolnir-failure.conf usr/bin/echo; do
      lsinitrd /initramfs.img | grep -q "$f" || {
        echo "initramfs is missing the PCR failure reporter: $f" >&2
        exit 1
      }
    done
    install -Dm644 /initramfs.img \
      "%{install-root}/usr/lib/modules/${version}/initramfs.img"
    depmod -b "%{install-root}/usr" -a "${version}"
    echo "${version}" > "%{install-root}/usr/lib/mjolnir-kernel-version"
