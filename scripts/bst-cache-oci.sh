#!/usr/bin/env bash
# Move the BuildStream cache between CI runs as a GHCR OCI artifact.
# Adapted from Siddhj2206/frameless (Apache-2.0) for Mjolnir.
#
# Why not actions/cache: the FSDK cache is many GB and GitHub's per-repo cache
# limit is 10 GB, so the entry gets evicted and every run starts cold. GHCR
# container storage and bandwidth are free and have no such ceiling.
#
# We snapshot the whole cache rather than only our own artifacts: BuildStream
# has no CAS delete and an artifact ref is just a pointer, so selecting a delta
# needs a reachability walk. A full snapshot is simple and correct.
#
# The cache is an optimisation: a failure here must never fail the image build.
# Pull treats every problem as "start cold"; push reports the error but the
# workflow carries `continue-on-error`.
#
# Environment:
#   BST_CACHE_REF  required. e.g. ghcr.io/owner/mjolnir-cache-v2
#   BST_CACHE_KEY  optional. A graph-derived key; when set, a second tag is
#                  written so a cache matching the current graph is preferred
#                  over the rolling one.
#   BST_CACHE_DIR  optional. Defaults to ~/.cache/buildstream.
#   GH_TOKEN, GITHUB_ACTOR  optional. Used to log in when both are set.

set -euo pipefail
# GHCR rejects large HTTP/2 uploads and downloads with a PROTOCOL_ERROR stream
# mid-transfer. ORAS is a Go binary, so disable HTTP/2 for both pull and push.
export GODEBUG=http2client=0

MEDIA_TYPE="application/vnd.buildstream.cas.tar.zst"
PART_MEDIA_TYPE="application/vnd.buildstream.cas.tar.zst.part"
CHUNK_SIZE="${BST_CACHE_CHUNK_SIZE:-2G}"
PULL_ATTEMPTS=3
CACHE_DIR="${BST_CACHE_DIR:-${HOME}/.cache/buildstream}"
REF="${BST_CACHE_REF:-}"
KEY="${BST_CACHE_KEY:-}"

# Set by push() and read by the EXIT trap; must outlive the function.
tmp=""

usage() {
    echo "usage: $(basename "$0") {pull|push}" >&2
    exit 2
}

cleanup() {
    if [ -n "${tmp}" ]; then
        rm -rf "${tmp}"
    fi
}
trap cleanup EXIT

require_ref() {
    if [ -z "${REF}" ]; then
        echo "BST_CACHE_REF is not set (e.g. ghcr.io/owner/mjolnir-cache-v2)" >&2
        exit 1
    fi
}

require_tools() {
    local tool
    for tool in "$@"; do
        if ! command -v "${tool}" >/dev/null 2>&1; then
            echo "${tool} is required but not on PATH" >&2
            exit 1
        fi
    done
}

login() {
    if [ -n "${GH_TOKEN:-}" ] && [ -n "${GITHUB_ACTOR:-}" ]; then
        # A failed login still allows an anonymous pull; the cache is optional.
        printf '%s' "${GH_TOKEN}" | oras login ghcr.io -u "${GITHUB_ACTOR}" --password-stdin >/dev/null 2>&1 ||
            echo "==> GHCR login failed; continuing anonymously" >&2
    fi
}

# Try the graph key first, then the rolling tag: the rolling one may be from a
# different graph, but BuildStream still uses whatever artifacts match. Every
# failure is a cold start rather than an error — see the header.
pull() {
    require_ref
    require_tools oras tar zstd
    login

    local tag attempt reason
    for tag in ${KEY:+"${KEY}"} latest; do
        for ((attempt = 1; attempt <= PULL_ATTEMPTS; attempt++)); do
            echo "==> Trying ${REF}:${tag} (attempt ${attempt}/${PULL_ATTEMPTS})"
            tmp="$(mktemp -d)"

            # Pull directly rather than probing with `oras manifest fetch`,
            # whose subcommand varies across oras CLI versions.
            if ! oras pull "${REF}:${tag}" -o "${tmp}" >/dev/null 2>"${tmp}/oras.err"; then
                reason="$(tr '\r' '\n' <"${tmp}/oras.err" | grep -v '^[[:space:]]*$' | tail -3 || true)"
                rm -rf "${tmp}"
                tmp=""

                # A missing tag is definitive (normal for the graph key on the
                # first run after a junction change); don't retry it.
                if printf '%s' "${reason}" | grep -qi 'not found'; then
                    echo "==> ${REF}:${tag} does not exist; trying the next tag"
                    break
                fi

                echo "==> Pull of ${REF}:${tag} failed:"
                if [ -n "${reason}" ]; then
                    printf '%s\n' "${reason}" | sed 's/^/    /'
                fi
                if [ "${attempt}" -lt "${PULL_ATTEMPTS}" ]; then
                    sleep 15
                fi
                continue
            fi

            local -a parts=()
            shopt -s nullglob
            parts=("${tmp}"/cache-part-*)
            shopt -u nullglob
            if [ "${#parts[@]}" -eq 0 ]; then
                echo "==> ${REF}:${tag} has no cache parts; trying the next tag"
                rm -rf "${tmp}"
                tmp=""
                break
            fi
            cat "${parts[@]}" >"${tmp}/cache.tar.zst"

            mkdir -p "${CACHE_DIR}"
            if zstd -d -c "${tmp}/cache.tar.zst" | tar -xf - -C "${CACHE_DIR}"; then
                rm -rf "${tmp}"
                tmp=""
                echo "==> Restored from ${REF}:${tag}"
                return 0
            fi

            echo "==> Extracting ${REF}:${tag} failed; trying the next tag"
            rm -rf "${tmp}"
            tmp=""
            break
        done
    done

    echo "==> No usable cache at ${REF}; starting cold"
}

# latest is written on every trusted run, success or failure, so a failed
# trusted build still warms the next one. Callers must not push from PR runs:
# that would replace the shared tag restored by later runs. The graph key is
# written only when the caller passes one (CI passes it only on success), so a
# partial cache never claims to be the complete one for a graph.
push() {
    require_ref
    require_tools oras tar zstd split
    login

    tmp="$(mktemp -d)"

    echo "==> Packing ${CACHE_DIR}"
    local -a parts=() specs=()
    # A 26 GB single blob dies mid-transfer. Bounded parts finish before the
    # registry proxy closes the connection and each part has its own retry.
    tar -cf - -C "${CACHE_DIR}" --exclude 'cas/staging' --exclude 'cas/tmp' . |
        zstd -T0 | split -b "${CHUNK_SIZE}" -d -a 4 - "${tmp}/cache-part-"
    shopt -s nullglob
    parts=("${tmp}"/cache-part-*)
    shopt -u nullglob
    if [ "${#parts[@]}" -eq 0 ]; then
        echo "packing produced no cache parts" >&2
        exit 1
    fi
    du -ch "${parts[@]}" | tail -1 | awk '{print "    " $1 " total"}'
    for part in "${parts[@]}"; do
        specs+=("${part##*/}:${PART_MEDIA_TYPE}")
    done

    # oras rejects absolute paths, so push from inside the temp directory.
    (
        cd "${tmp}"
        oras push "${REF}:latest" "${specs[@]}" >/dev/null
    )
    echo "==> Pushed ${REF}:latest"

    if [ -n "${KEY}" ]; then
        (
            cd "${tmp}"
            oras push "${REF}:${KEY}" "${specs[@]}" >/dev/null
        )
        echo "==> Pushed ${REF}:${KEY}"
    fi
}

case "${1:-}" in
pull) pull ;;
push) push ;;
*) usage ;;
esac
