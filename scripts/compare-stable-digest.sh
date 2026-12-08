#!/usr/bin/env bash
# Write the :stable comparison to GITHUB_OUTPUT; only explicit not-found is empty.
set -euo pipefail
IMAGE="$1"
DIGEST="$2"
OUTPUT="$3"
NOT_FOUND='(^|[^[:digit:]])404([^[:digit:]]|$)|manifest[[:space:]_]unknown'

if RESULT=$(skopeo inspect --no-tags --format '{{.Digest}}' \
    --creds "${GITHUB_ACTOR}:${GH_TOKEN}" "docker://${IMAGE}:stable" 2>&1); then
  STABLE="${RESULT}"
elif [[ "${RESULT}" =~ $NOT_FOUND ]]; then
  STABLE=""
else
  echo "::error::cannot inspect :stable: ${RESULT}" >&2
  exit 1
fi

if [ -n "${STABLE}" ] && [ "${DIGEST}" = "${STABLE}" ]; then
  SHOULD_RELEASE=false
  echo "Already current: ${DIGEST}"
else
  SHOULD_RELEASE=true
  echo "Promotion needed: ${DIGEST} (stable: ${STABLE:-none})"
fi
printf 'stable_digest=%s\nshould_release=%s\n' "${STABLE}" "${SHOULD_RELEASE}" >> "$OUTPUT"
