#!/usr/bin/env bash
# Ensure the runner has OVMF firmware. GitHub images often ship it; the apt
# package is a fallback because its index has transient failures on 26.04.
set -euo pipefail

have_firmware() {
    local pattern
    for pattern in /usr/share/OVMF/OVMF_CODE*.fd /usr/share/OVMF/OVMF_VARS*.fd \
                   /usr/share/edk2/ovmf/OVMF_CODE*.fd \
                   /usr/share/edk2/ovmf/OVMF_VARS*.fd \
                   /usr/share/qemu/OVMF.fd /usr/share/qemu/OVMF_VARS.fd; do
        compgen -G "$pattern" >/dev/null && return 0
    done
    return 1
}

have_firmware && exit 0

for attempt in 1 2 3; do
    echo "==> Installing ovmf (attempt ${attempt}/3)"
    if bash scripts/prepare-runner-apt.sh && sudo apt-get install -y -qq ovmf && have_firmware; then
        exit 0
    fi
    sleep 10
done

echo "no OVMF firmware found after apt install" >&2
exit 1
