#!/usr/bin/env bash
# Verify the :testing digest, signature, legacy .sig tag and mandatory SBOM attestation.
set -euo pipefail
IMAGE="${1:-ghcr.io/huntedraven7/mjolnir:testing}"
DIGEST="${2:-}"
CHECK_TESTING_TAG="${3:-true}"
OWNER="${GITHUB_REPOSITORY_OWNER:-HuntedRaven7}"
IDENTITY="^https://github\.com/${OWNER}/Mjolnir/\.github/workflows/build\.yml@refs/heads/(testing|gh-readonly-queue/testing/.+)$"
ISSUER="https://token.actions.githubusercontent.com"

[ -n "$DIGEST" ] || { echo "usage: $0 IMAGE DIGEST" >&2; exit 2; }
[[ "${DIGEST}" =~ ^sha256:[0-9a-f]{64}$ ]] || {
  echo "ERROR: invalid digest: ${DIGEST}" >&2; exit 2; }
REF="${IMAGE%:*}@${DIGEST}"

# A registry ref without a tag resolves to :latest, so name :testing here.
# Recovery by SHA promotes an older digest that is no longer at :testing.
if [ "${CHECK_TESTING_TAG}" = "true" ]; then
  TESTING_REF="docker://${IMAGE%:*}:testing"
  ACTUAL=$(skopeo inspect --no-tags --format '{{.Digest}}' "$TESTING_REF")
  [ "${ACTUAL}" = "${DIGEST}" ] || {
    echo "ERROR: ${TESTING_REF} is ${ACTUAL}, not ${DIGEST}; refusing to promote" >&2
    exit 1; }
fi

echo "==> verifying image signature"
cosign verify --new-bundle-format=false \
  --certificate-identity-regexp "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "$REF" >/dev/null
echo "PASS: image signature"

echo "==> verifying legacy .sig tag (bootc/podman compatibility)"
cosign download signature "$REF" >/dev/null
echo "PASS: legacy .sig tag present"

echo "==> checking SBOM attestation"
if cosign verify-attestation --type https://spdx.dev/Document/v2.3 \
    --certificate-identity-regexp "$IDENTITY" \
    --certificate-oidc-issuer "$ISSUER" "$REF" >/dev/null 2>&1; then
  echo "PASS: SPDX SBOM attestation"
else
  echo "ERROR: no SPDX v2.3 attestation on this image; refusing to promote" >&2
  exit 1
fi
