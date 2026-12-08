#!/usr/bin/env bash
# Verify image signature, legacy .sig tag and mandatory SBOM attestation.
# Keyless signatures and attestations are published as OCI tags derived from
# the image *tag*, not its digest, so verification must use the tag ref. The
# caller-supplied digest is checked separately against what the tag resolves to.
set -euo pipefail
IMAGE="${1:-ghcr.io/huntedraven7/mjolnir:testing}"
DIGEST="${2:-}"
OWNER="${GITHUB_REPOSITORY_OWNER:-HuntedRaven7}"
IDENTITY="^https://github\.com/${OWNER}/Mjolnir/\.github/workflows/build\.yml@refs/heads/(testing|gh-readonly-queue/testing/.+)$"
ISSUER="https://token.actions.githubusercontent.com"

[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || {
  echo "usage: $0 IMAGE sha256:<64 hex>" >&2
  exit 2
}

echo "==> verifying candidate digest"
ACTUAL="$(skopeo inspect --format '{{.Digest}}' "docker://${IMAGE}")"
[ "$ACTUAL" = "$DIGEST" ] || {
  echo "ERROR: ${IMAGE} resolves to ${ACTUAL}, expected ${DIGEST}" >&2
  exit 1
}
echo "PASS: image digest ${DIGEST}"

echo "==> verifying image signature"
cosign verify --new-bundle-format=false \
  --certificate-identity-regexp "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "$IMAGE" >/dev/null
echo "PASS: image signature"

echo "==> verifying legacy .sig tag (bootc/podman compatibility)"
cosign download signature "$IMAGE" >/dev/null
echo "PASS: legacy .sig tag present"

echo "==> checking SBOM attestation"
if cosign verify-attestation --type https://spdx.dev/Document/v2.3 \
    --certificate-identity-regexp "$IDENTITY" \
    --certificate-oidc-issuer "$ISSUER" "$IMAGE" >/dev/null 2>&1; then
  echo "PASS: SPDX SBOM attestation"
else
  echo "ERROR: no SPDX v2.3 attestation on this image; refusing to promote" >&2
  exit 1
fi
