#!/usr/bin/env bash
# Build the final BST element twice from scratch and compare:
#   1. the BuildStream artifact CAS digest (rootfs bytes), and
#   2. a hash of the complete OCI layout (layers, config, annotations).
# Both must match for the build to be reproducible.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
ELEMENT="${ELEMENT:-oci/mjolnir.bst}"
OUT=.repro
KEYDIR=files/boot-keys
KEYS=(DB.key DB.crt VENDOR.key VENDOR.crt PCR.key PCR.pub DEBUG.key DEBUG.crt \
      UNKNOWN_PCR.key UNKNOWN_PCR.pub)
mkdir -p "$OUT"

have_keys() {
  local f
  for f in "${KEYS[@]}"; do
    test -f "$KEYDIR/$f" || return 1
  done
}

# Signing keys must be identical in both builds. Missing dev keys come from
# the signing-only element's own output, then stay fixed for both builds.
if ! have_keys; then
  rm -rf "$OUT/bootstrap-keys"
  just bst build uki/boot-keys.bst >/dev/null
  just bst artifact checkout uki/boot-keys.bst \
    --directory "/src/$OUT/bootstrap-keys" >/dev/null
  mkdir -p "$KEYDIR"
  cp -a "$OUT/bootstrap-keys"/*.key "$OUT/bootstrap-keys"/*.crt \
        "$OUT/bootstrap-keys"/*.pub "$KEYDIR/"
fi

build_once() {
  local n="$1" element
  rm -rf "$OUT/oci-$n"
  for element in "$ELEMENT" uki/boot-keys.bst uki/mjolnir-uki.bst oci/rootfs.bst; do
    just bst artifact delete "$element" >/dev/null 2>&1 || true
  done

  just bst build --ignore-project-artifact-remotes --artifact-remote invalid "$ELEMENT" >/dev/null
  just bst show --deps none --format '%{artifact-cas-digest}' "$ELEMENT" > "$OUT/cas-$n.txt"
  just bst artifact checkout "$ELEMENT" --directory "/src/$OUT/oci-$n" >/dev/null
  (cd "$OUT/oci-$n" && find . -type f -print0 | sort -z | xargs -0 sha256sum) \
    | sha256sum | awk '{print $1}' > "$OUT/layout-$n.sha"
  echo "build $n: CAS=$(cat "$OUT/cas-$n.txt") OCI=$(cat "$OUT/layout-$n.sha")"
}

build_once 1
build_once 2

if ! diff -u "$OUT/cas-1.txt" "$OUT/cas-2.txt"; then
  echo "::error::BuildStream artifact CAS digests differ between builds" >&2
  exit 1
fi
if ! diff -u "$OUT/layout-1.sha" "$OUT/layout-2.sha"; then
  echo "::error::OCI layouts differ between builds" >&2
  exit 1
fi
echo "Reproducibility check passed"
