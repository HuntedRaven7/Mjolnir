#!/usr/bin/env bash
# Provision a node's TPM2 attestation key and credentials in one command.
# Must run with access to the target node's TPM and owner hierarchy. No private
# key material leaves the TPM; only the public key is written to the inventory.
set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
usage: provision-ak.sh --digest sha256:<64 hex> [--cred-dir DIR] [--inventory DIR] [--name NAME]

  --digest      image digest from the signed release manifest (required)
  --cred-dir    systemd credential directory (default /run/credentials/@system)
  --inventory   directory to record the AK public key for verifier pinning
  --name        inventory filename stem (default: hostname)
USAGE
  exit 2
}

digest="${IMAGE_DIGEST:-}"
cred_dir="/run/credentials/@system"
inventory=""
name="$(hostname)"

while [ $# -gt 0 ]; do
  case "$1" in
    --digest) digest="${2:-}"; shift 2 ;;
    --cred-dir) cred_dir="${2:-}"; shift 2 ;;
    --inventory) inventory="${2:-}"; shift 2 ;;
    --name) name="${2:-}"; shift 2 ;;
    -h|--help) usage ;;
    *) echo "error: unknown argument $1" >&2; usage ;;
  esac
done

[[ "$digest" =~ ^sha256:[0-9a-fA-F]{64}$ ]] || {
  echo "error: --digest must be sha256:<64 hex> (got '${digest:-missing}')" >&2
  exit 2
}
for tool in tpm2_createprimary tpm2_createak tpm2_evictcontrol mktemp install; do
  command -v "$tool" >/dev/null || { echo "error: $tool not found" >&2; exit 2; }
done

handle=0x81000002
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Idempotent rotation: drop any existing AK at the fixed handle first.
tpm2_evictcontrol -C o -c "$handle" 2>/dev/null || true
tpm2_createprimary -C o -c "$work/primary.ctx"
tpm2_createak -C "$work/primary.ctx" -c "$work/ak.ctx" -u "$work/ak-public.pem" \
  -n "$work/ak.name" -G rsa -g sha256 -s rsassa -f pem
tpm2_evictcontrol -C o -c "$work/ak.ctx" "$handle"

install -d -m 700 "$cred_dir"
install -m 600 "$work/ak-public.pem" "$cred_dir/mjolnir.ak-public.pem"
printf '%s' "$digest" > "$work/mjolnir.image-digest"
install -m 600 "$work/mjolnir.image-digest" "$cred_dir/mjolnir.image-digest"

if [ -n "$inventory" ]; then
  install -d -m 700 "$inventory"
  install -m 600 "$work/ak-public.pem" "$inventory/${name}.pem"
  echo "AK public key recorded at $inventory/${name}.pem; pin it in the verifier inventory."
else
  echo "AK provisioned. Record $work/ak-public.pem in the verifier inventory before this command exits."
  echo "Warning: the temporary directory is removed on exit; use --inventory to keep the public key."
fi
echo "Credentials: $cred_dir/mjolnir.ak-public.pem, $cred_dir/mjolnir.image-digest"
