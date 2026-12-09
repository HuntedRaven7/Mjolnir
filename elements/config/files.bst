kind: script
description: |
  Install systemd units, kubeadm/containerd config, presets, sysusers,
  tmpfiles, and bootc install defaults.

build-depends:
- base/sandbox-tools.bst
- filename: config/files-src.bst
  config:
    location: /config

config:
  commands:
  - |
    set -eu
    root="%{install-root}"
    mkdir -p "${root}/etc/mjolnir"
    sed 's/@KUBERNETES_VERSION@/%{kubernetes-version}/g' \
      /config/kubeadm-init.yaml > "${root}/etc/mjolnir/kubeadm-init.yaml"
    # Impermanent root: /etc and /var are tmpfs each boot. Persistent state
    # is re-attached by native .mount units from /usr (fstab is ephemeral).
    # crypttab is consumed by dracut at build time and rehydrated into the
    # volatile /etc at boot. Only mapping options are stored; no keys.
    install -Dm644 /config/crypttab "${root}/etc/crypttab"
    install -Dm644 /config/crypttab "${root}/usr/share/factory/etc/crypttab"
    # Every signed cmdline source is explicit so a new kargs.d file cannot be
    # silently omitted: volatile root, boot-test status, diagnostics console.
    mkdir -p "${root}/usr/lib/bootc/kargs.d"
    install -m644 \
      /config/bootc/kargs.d/40-console.toml \
      /config/bootc/kargs.d/50-volatile.toml \
      /config/bootc/kargs.d/60-journal-console.toml \
      "${root}/usr/lib/bootc/kargs.d/"
    install -Dm644 /config/repart.d/10-mjolnir-esp.conf \
      "${root}/usr/lib/repart.d/10-mjolnir-esp.conf"
    install -Dm644 /config/repart.d/20-mjolnir-state.conf \
      "${root}/usr/lib/repart.d/20-mjolnir-state.conf"
    install -Dm644 /config/journald/10-persistent.conf \
      "${root}/usr/lib/systemd/journald.conf.d/10-persistent.conf"
    install -Dm644 /config/logind/50-ignore-lid.conf \
      "${root}/usr/lib/systemd/logind.conf.d/50-ignore-lid.conf"
    install -Dm644 /config/tmpfiles.d/mjolnir-volatile.conf \
      "${root}/usr/lib/tmpfiles.d/mjolnir-volatile.conf"
    install -Dm644 /config/systemd/var-lib-mjolnir.mount \
      "${root}/usr/lib/systemd/system/var-lib-mjolnir.mount"
    # The cryptsetup instance drop-in lives in a directory, so the *.service
    # glob below does not copy it. The initramfs stages its own copy.
    esc=$(printf '%s' '\x2d')
    install -Dm644 "/config/systemd/systemd-cryptsetup@mjolnir${esc}state.service.d/10-mjolnir-failure.conf" \
      "${root}/usr/lib/systemd/system/systemd-cryptsetup@mjolnir${esc}state.service.d/10-mjolnir-failure.conf"
    # systemd.volatile=yes reseeds /etc from /usr/share/factory/etc each boot.
    # Preset symlinks are created after local-fs.target's initial transaction,
    # so stage every state mount's wants link in factory /etc at build time.
    mkdir -p "${root}/usr/share/factory/etc/systemd/system/local-fs.target.wants"
    for m in var-lib-mjolnir var-lib-etcd etc-machine-id \
             etc-NetworkManager-system-connections \
             var-lib-containerd var-lib-kubelet var-log-journal var-lib-cni \
             etc-kubernetes; do
      install -Dm644 "/config/systemd/${m}.mount" \
        "${root}/usr/lib/systemd/system/${m}.mount"
      ln -sf "/usr/lib/systemd/system/${m}.mount" \
        "${root}/usr/share/factory/etc/systemd/system/local-fs.target.wants/${m}.mount"
    done
    # The bind sources live on MjolnirState, which is only mounted at
    # local-fs.target. Create them in that window, before the bind mounts run.
    install -Dm644 /config/systemd/mjolnir-bind-sources.service \
      "${root}/usr/lib/systemd/system/mjolnir-bind-sources.service"
    ln -sf /usr/lib/systemd/system/mjolnir-bind-sources.service \
      "${root}/usr/share/factory/etc/systemd/system/local-fs.target.wants/mjolnir-bind-sources.service"
    install -Dm644 /config/tmpfiles.d/mjolnir-bind-sources.conf \
      "${root}/usr/lib/tmpfiles.d/mjolnir-bind-sources.conf"
    # Local PV directories must carry the workload UID and GID before kubelet
    # mounts them. systemd-tmpfiles-setup runs after local-fs.target.
    install -Dm644 /config/tmpfiles.d/mjolnir-storage.conf \
      "${root}/usr/lib/tmpfiles.d/mjolnir-storage.conf"
    install -Dm644 /config/containerd-config.toml "${root}/usr/share/mjolnir/containerd/config.toml"
    install -Dm644 /config/crictl.yaml "${root}/etc/crictl.yaml"
    install -Dm644 /config/presets/80-mjolnir.preset \
      "${root}/usr/lib/systemd/system-preset/80-mjolnir.preset"
    # systemd.volatile=yes seeds /etc from /usr/share/factory/etc on every
    # boot. Preset symlinks created once the manager starts are too late for
    # local-fs.target's initial transaction, so stage the state wants here as
    # well; otherwise var-lib-mjolnir.mount and the needle units never run.
    mkdir -p "${root}/usr/share/factory/etc/systemd/system/local-fs.target.wants" \
      "${root}/usr/share/factory/etc/systemd/system/multi-user.target.wants"
    ln -sf /usr/lib/systemd/system/var-lib-mjolnir.mount \
      "${root}/usr/share/factory/etc/systemd/system/local-fs.target.wants/var-lib-mjolnir.mount"
    # The unlock needle runs at multi-user.target; preset symlinks appear
    # after local-fs.target's initial transaction, so stage its wants here.
    # State enrollment now runs in the initrd before cryptsetup attaches.
    ln -sf /usr/lib/systemd/system/mjolnir-state-unlocked.service \
      "${root}/usr/share/factory/etc/systemd/system/multi-user.target.wants/mjolnir-state-unlocked.service"
    mkdir -p "${root}/usr/lib/systemd/system"
    cp /config/systemd/*.service /config/systemd/*.socket /config/systemd/*.timer \
      "${root}/usr/lib/systemd/system/" 2>/dev/null || true
    install -Dm644 /config/sysusers.d/mjolnir.conf "${root}/usr/lib/sysusers.d/mjolnir.conf"
    install -Dm644 /config/tmpfiles.d/mjolnir.conf "${root}/usr/lib/tmpfiles.d/mjolnir.conf"
    install -Dm644 /config/sysctl.d/90-kubernetes.conf "${root}/usr/lib/sysctl.d/90-kubernetes.conf"
    install -Dm644 /config/modules-load.d/kubernetes.conf "${root}/usr/lib/modules-load.d/kubernetes.conf"
    install -Dm644 /config/bootc-install/00-defaults.toml "${root}/usr/lib/bootc/install/00-defaults.toml"
    install -Dm644 /config/ostree/prepare-root.conf "${root}/usr/lib/ostree/prepare-root.conf"
    install -Dm644 /config/NetworkManager/conf.d/10-wifi-backend.conf \
      "${root}/etc/NetworkManager/conf.d/10-wifi-backend.conf"
