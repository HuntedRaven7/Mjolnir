#!/usr/bin/env bash
# Install real Secure Boot keys from CI secrets for a release-candidate build.
# This step is the fail-closed preflight: no silent fallback to throwaway keys.
set -euo pipefail

keydir="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/files/boot-keys}"

# Keep these lists index-aligned: CI secret name -> file in files/boot-keys/.
names=(MJOLNIR_DB_KEY MJOLNIR_DB_CRT MJOLNIR_VENDOR_KEY MJOLNIR_VENDOR_CRT)
files=(DB.key DB.crt VENDOR.key VENDOR.crt)

fail() {
    printf 'error: %s\n' "$1" >&2
    exit 1
}

# Check all four before writing anything, and name every absent secret so the
# operator can fix the whole set in one pass. See docs/SECURITY.md for format.
missing=()
for i in "${!names[@]}"; do
    name="${names[i]}"
    [[ -n "${!name:-}" ]] || missing+=("$name")
done
if ((${#missing[@]})); then
    fail "missing CI secret(s): ${missing[*]}; release builds require all four Secure Boot secrets (see docs/SECURITY.md); PR and local builds use scripts/gen-dev-keys.sh"
fi

mkdir -p "$keydir"
for i in "${!names[@]}"; do
    name="${names[i]}"
    file="${files[i]}"
    printf '%s\n' "${!name}" > "$keydir/$file"
    chmod 0600 "$keydir/$file"
done

# A secret that is present but malformed is as dangerous as one that is absent.
# Validate the PEM objects and that each private key matches its certificate.
for pair in DB VENDOR; do
    key="$keydir/$pair.key"
    crt="$keydir/$pair.crt"
    openssl pkey -in "$key" -noout -check >/dev/null 2>&1 ||
        fail "$pair.key is not a valid PEM private key"
    openssl x509 -in "$crt" -noout -subject >/dev/null 2>&1 ||
        fail "$pair.crt is not a valid certificate"
    bits="$(openssl pkey -in "$key" -noout -text 2>/dev/null | sed -n '1s/.*(\([0-9][0-9]*\) bit.*/\1/p' || true)"
    [[ -n "$bits" && "$bits" -ge 2048 ]] ||
        fail "$pair.key must be at least 2048 bits"
    key_fp="$(openssl pkey -in "$key" -pubout 2>/dev/null | openssl pkey -pubin -outform DER 2>/dev/null | openssl dgst -sha256 || true)"
    crt_fp="$(openssl x509 -in "$crt" -pubkey -noout 2>/dev/null | openssl pkey -pubin -outform DER 2>/dev/null | openssl dgst -sha256 || true)"
    [[ -n "$key_fp" && "$key_fp" == "$crt_fp" ]] ||
        fail "$pair.key does not match $pair.crt"
done
