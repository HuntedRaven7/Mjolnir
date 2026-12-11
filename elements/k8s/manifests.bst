kind: script
description: |
  Install the pinned CNI and KubeStellar manifests.

build-depends:
- base/sandbox-tools.bst
- filename: k8s/manifests-src.bst
  config:
    location: /manifests

config:
  commands:
  - |
    set -eu
    root="%{install-root}"
    mkdir -p "${root}/usr/share/mjolnir/manifests"
    cp -a /manifests/cilium /manifests/kubestellar "${root}/usr/share/mjolnir/manifests/"
    cp /manifests/storage/*.yaml "${root}/usr/share/mjolnir/manifests/kubestellar/"
    install -Dm644 /manifests/NOTICE "${root}/usr/share/mjolnir/manifests/NOTICE"
    for manifest in kubestellar/10-kubestellar-console.yaml \
                    kubestellar/20-httproute.yaml; do
      sed -i -e 's/${HOMELAB_KUBESTELLAR_CONSOLE_SIGN_IN}/%{homelab-console-sign-in}/g' \
          -e 's/${HOMELAB_KUBESTELLAR_CONSOLE_ALLOWED_LOGINS}/%{homelab-console-allowed-logins}/g' \
          -e 's/${HOMELAB_KUBESTELLAR_CONSOLE_ADMIN_LOGINS}/%{homelab-console-admin-logins}/g' \
          -e 's/${HOMELAB_DOMAIN}/%{homelab-domain}/g' \
          "${root}/usr/share/mjolnir/manifests/${manifest}"
    done
    sed -i -e 's/${HOMELAB_STORAGE_NODE}/%{homelab-storage-node}/g' \
        "${root}/usr/share/mjolnir/manifests/kubestellar/00-local-storage.yaml"

    if grep -rn '\${HOMELAB_' "${root}/usr/share/mjolnir/manifests"; then
      echo "ERROR: unsubstituted homelab placeholder in manifests" >&2
      exit 1
    fi
    if grep -rnE 'image: "?[^[:space:]]*[/:]' "${root}/usr/share/mjolnir/manifests" \
        | grep -v '@sha256:[0-9a-f]\{64\}'; then
      echo "ERROR: unpinned image reference in manifests" >&2
      exit 1
    fi
