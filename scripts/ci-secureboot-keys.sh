#!/usr/bin/env bash
# Install real Secure Boot keys from CI secrets for a release-candidate build.
# Absent or empty secrets fail the build: no silent fallback to throwaway keys.
set -euo pipefail

keydir="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/files/boot-keys}"

install_key() {
    local name="$1" value="$2"
    if [ -z "$value" ]; then
        printf 'error: missing CI secret for %s; release builds require real Secure Boot keys\n' \
            "$name" >&2
        exit 1
    fi
    mkdir -p "$keydir"
    printf '%s\n' "$value" > "$keydir/$name"
    chmod 0600 "$keydir/$name"
}

install_key DB.key "${MJOLNIR_DB_KEY:-}"
install_key DB.crt "${MJOLNIR_DB_CRT:-}"
install_key VENDOR.key "${MJOLNIR_VENDOR_KEY:-}"
install_key VENDOR.crt "${MJOLNIR_VENDOR_CRT:-}"

for name in DB.key DB.crt VENDOR.key VENDOR.crt; do
    if [ ! -s "$keydir/$name" ]; then
        printf 'error: %s is empty; refusing to build with throwaway Secure Boot keys\n' \
            "$name" >&2
        exit 1
    fi
done

for name in DB.crt VENDOR.crt; do
    if ! openssl x509 -in "$keydir/$name" -noout -subject >/dev/null 2>&1; then
        printf 'error: %s is not a valid certificate\n' "$name" >&2
        exit 1
    fi
done
