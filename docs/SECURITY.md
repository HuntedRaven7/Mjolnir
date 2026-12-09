# Security features

## Interpreter policy

The "no shell / no interpreter" rule is enforced at three layers by
`tests/interpreter_policy.py`: file contents in the exported rootfs (shebangs
and ELF `DT_NEEDED` links to interpreter libraries), the BuildStream runtime
graph of `base/os-stack.bst`, and every shipped systemd unit plus the sysusers
shell configuration. Build-only dependencies such as `bash` in
`base/sandbox-tools.bst` are allowed. Intentional exceptions live in
[`tests/interpreter-allowlist.json`](../tests/interpreter-allowlist.json); each
entry needs a reason and a PR/issue reference, so adding one is a reviewable
change rather than a silent carve-out.

## SBOM (software bill of materials)

Mjolnir publishes an **SPDX 2.3 SBOM generated from the BuildStream source
graph** (`just sbom`), using `buildstream-sbom` pinned by commit in
`include/versions.yml`. This captures junctioned FSDK sources that a post-build
syft scan cannot see. Non-PR builds generate it during the `image` job and
push it as an SPDX v2.3 attestation on the image digest; the `quality.yml` job
also uploads it as a CI artifact.

Verify a published image with `scripts/verify-image.sh IMAGE DIGEST`:
- keyless `cosign verify` with our workflow identity
- legacy `.sig` tag presence (bootc/podman compatibility)
- mandatory SPDX v2.3 attestation whose predicate is that BST-native SBOM

`sign-and-publish@v1` is configured with `generate-sbom: false`, signs the
immutable digest pushed by the build, and uses an explicit
`certificate-identity-regexp` because its default regexp only matches
projectbluefin orgs.

Promotion to `:stable` **re-verifies** the signature and SPDX attestation on
that exact digest before mutating the tag (see `docs/RELEASING.md`). An
unsigned or unattested `:testing` image can never become `:stable`.

## Sealed boot (signed UKI + composefs)

Mjolnir builds a **signed, sealed Unified Kernel Image (UKI)** using
`bootc container ukify` (see `elements/uki/mjolnir-uki.bst`):

- The kernel and initramfs come from `kernel/initramfs.bst` and are embedded in
  the UKI. They are not moved out of the tree being hashed.
- `bootc container ukify` computes the **composefs digest of the final rootfs**
  (`oci/rootfs.bst`, including the signed systemd-boot loader) and bakes it into
  the signed `.cmdline` section (`composefs.digest=v1-sha512-12:…` plus the
  legacy `composefs=…` fallback). Our `kargs.d` entries, including
  `systemd.volatile=yes` and `console=ttyS0`, are baked in too — no `--karg` is
  allowed at install time because that would be unsigned.
- The UKI is signed with `systemd-sbsign` (reproducible: uses `SOURCE_DATE_EPOCH`)
  and verified with `sbverify`. systemd-boot is signed in the signing-only
  `uki/systemd-boot.bst` element, so it is already part of the hashed rootfs.
- `bootc install to-disk --composefs-backend --bootloader systemd` detects the
  UKI at `/boot/EFI/Linux/`, regenerates the composefs digest from the final OCI
  rootfs, and refuses to install unless the two agree. The digest, not a mutable
  path, is the root of trust. `testsuite/boot/test-boot.sh` runs this install and
  a subsequent OVMF boot on every pull request.
- Keys are never committed. `files/boot-keys/` is gitignored; non-PR CI builds
  write the real DB/VENDOR keys from `MJOLNIR_DB_KEY`, `MJOLNIR_DB_CRT`,
  `MJOLNIR_VENDOR_KEY` and `MJOLNIR_VENDOR_CRT` secrets via
  `scripts/ci-secureboot-keys.sh`, which fails closed when any is absent.
  Pull-request and local builds generate throwaway keys at build time via
  `scripts/gen-dev-keys.sh` (or on demand in the `uki/boot-keys.bst` element).
  Signing elements are never in a runtime stack, because their BST artifacts
  contain key material.

### Release Secure Boot secrets

Release-candidate builds (pushes to `testing`, never pull requests) need four
repository Actions secrets. Their values are never stored in the repository:
GitHub injects them into the **"Install release Secure Boot keys"** step in
`.github/workflows/build.yml`, which calls `scripts/ci-secureboot-keys.sh`.
That script is the fail-closed preflight: it checks all four before writing
anything, validates PEM format and key/certificate pairing, and exits with the
names of every missing secret. Its output files are consumed only by the
signing-only `uki/boot-keys.bst` and `uki/mjolnir-uki.bst` elements.

| Secret | Written as | Required format |
| --- | --- | --- |
| `MJOLNIR_DB_KEY` | `files/boot-keys/DB.key` | PEM RSA private key (PKCS#1 or PKCS#8), at least 2048 bits; must match `MJOLNIR_DB_CRT` |
| `MJOLNIR_DB_CRT` | `files/boot-keys/DB.crt` | PEM X.509 certificate for the DB key |
| `MJOLNIR_VENDOR_KEY` | `files/boot-keys/VENDOR.key` | PEM RSA private key; must match `MJOLNIR_VENDOR_CRT` |
| `MJOLNIR_VENDOR_CRT` | `files/boot-keys/VENDOR.crt` | PEM X.509 certificate for the vendor key |

Rotate the DB and VENDOR pairs together: generate new keys, update all four
secrets in one change, rebuild and re-sign the UKI, and re-enroll the new DB
and vendor certificates in firmware before retiring the old pair. A partial
rotation cannot produce a verifiable image. Enrollment on real hardware stays
manual and out of band. Pull-request and local builds do not read these secrets;
they use throwaway keys from `scripts/gen-dev-keys.sh`.

### Debug UKI

A second UKI is built from the same rootfs and therefore pins the same verified
root. It is signed by a **distinct DEBUG key pair** that is generated in
`uki/boot-keys.bst` and is never enrolled in production firmware. It has its own
filename (`mjolnir-debug-<kver>.efi`) and a `Mjolnir (debug)` title, and is staged under
`/boot/mjolnir-debug`. It is not an enabled layer or a bootc-managed deployment:
bootc rejects a second composefs cmdline under `/boot/EFI/Linux` and names all
of the UKIs it installs after the deployment digest. Provisioning copies the
debug binary and its `mjolnir-debug.conf` onto the ESP only when a debug entry
is wanted; the default image always boots the DB/VENDOR-signed UKI.

For downstream unlock tests, Mjolnir also publishes an OVMF variable store
enrolling both `VENDOR.crt` and `DEBUG.crt`, the production UKI, and a UKI
signed by DEBUG with a separate PCR key. Their stable URLs and regeneration
steps are in [docs/SECUREBOOT-FIXTURES.md](SECUREBOOT-FIXTURES.md). Only public
key material is published.

The `mjolnir.boot-report` systemd credential is opt-in and prints `bootc status`
JSON on the serial console. CI uses it to assert bootc status and image
provenance without a shell in the image.

On real hardware you must enroll the DB key in firmware (setup mode via
`loader/keys/auto/`, or shim/MOK). The image alone cannot enroll keys for you —
that is deliberately an out-of-band, physically local step.

## Measured boot attestation

`mjolnir-fleet` produces an opportunistic attestation report
(`io.mjolnir.Fleet.Attestation`) and includes it in `MjolnirNode.status.attestation`:

- SHA-256 PCR values from `/sys/class/tpm/tpm0/pcr-sha256/*` when a TPM is present
- SHA-256 hash of the binary TCG event log
- the image digest from the `mjolnir.image-digest` systemd credential, written by
  provisioning from the signed release manifest (see
  [PROVISIONING.md](PROVISIONING.md))
- SHA-256 hashes of every signed UKI discovered on the ESP, with the default
  bootc-managed entry (`EFI/Linux/bootc/bootc_composefs-*.efi`) preferred for
  the flat `uki.peHashSha256` field. The `uki.candidates` array also reports the
  opt-in debug entry, so attestation never assumes a single `.efi` on the ESP.
- the pinned composefs digest parsed from `/proc/cmdline`
  (`composefs.digest=v1-sha512-12:…`, with a `composefs=` fallback) — this is a
  SHA-512 digest, not a dm-verity root hash; the legacy field name is kept for
  CRD compatibility
- boot ID and machine ID

**This is a hardware-backed proof when an attestation key (AK) is provisioned.**
`mjolnir-fleet` emits a `TPM2_Quote` from the compiled helper using the tpm2-tss
libraries already in the image, an attestation key provisioned off-node into a
TPM persistent handle and its public key from the
`mjolnir.ak-public.pem` credential (see `docs/PROVISIONING.md`). The quote covers
the SHA-256 PCR selection reported in `pcrValues` plus a fresh nonce; the helper
publishes the AK public key as PEM, the marshalled `TPMS_ATTEST` and the raw
signature as base64. The verifier checks the signature against that AK and
binds the quote's PCR digest to the reported PCR values. The report also
carries a base64 `nonce` and an ISO 8601 UTC `timestamp`. The helper binds the
nonce into the signed quote's `extraData`. The verifier rejects a quote whose
`extraData` differs from the report nonce or whose timestamp is outside
`--max-age`, five minutes by default. Without the provisioned AK or a working
TPM, no quote is emitted and the report cannot reach `verified: true`. The
verifier rejects software reports. No shell or interpreter is used in the image.

### Verifying a report

`scripts/verify-attestation.py` runs on the verifier host, never on the node.
It compares a report with pinned release values: composefs digest, UKI PE hash,
image digest and PCR 11. It accepts only `tpm2` reports with a signed quote
and a fresh nonce.
The quote's AK must be pinned in the directory passed to `--ak-inventory`.
The script prints a JSON verdict. `--patch-node` writes that verdict to
`status.attestation.verified` with `kubectl`:

```sh
python3 scripts/verify-attestation.py --report report.json \
  --expect-composefs "$COMPOSEFS_DIGEST" \
  --expect-uki-pe "$UKI_PE_SHA256" \
  --expect-image-digest "$IMAGE_DIGEST" \
  --expect-pcr11 "$PCR11" --expect-method tpm2 \
  --ak-inventory "$AK_INVENTORY" \
  --max-age 300 \
  --patch-node mjolnir-1
```

The script exits non-zero when the verdict is false. Supplying no digest
expectations still validates the report shape, the `tpm2` method and the
pinned AK. A software report or a report without a pinned AK gets
`verified: false`. The node never sets `verified`. The CRD schema allows that
field only for the verifier.

The scheduled `.github/workflows/attest.yml` runs this check off the image.
`scripts/verify-fleet-attestation.py` lists MjolnirNode CRDs with kubectl,
reads the `mjolnir.kubestellar.io/attestation` annotation on each node, calls
the verifier with pinned values from repository variables and the AK
inventory from a secret, then patches `status.attestation` with the verdict,
reason and evidence. It fails closed when a node has no report, the verifier
rejects it, or a patch fails.

## Encrypted state and signed PCR 11 policy

`MjolnirState` is a LUKS2 partition created by `systemd-repart` with an empty
first-boot slot. `mjolnir-state-enroll.service` runs in the initrd before
cryptsetup takes the LUKS lock and replaces that slot with a TPM2 enrollment
bound to **PCR 7** (Secure Boot state) and a **signed PCR 11
policy**. It is gated by the `mjolnir.enroll` credential, which provisioning
passes only on the first boot. Enrollment uses `systemd-cryptenroll` and fails closed when the
signature or public key from the signed UKI is absent.

The PCR signing key is generated or injected only in the signing-only
`uki/boot-keys.bst` artifact. `ukify` embeds the `.pcrsig` signature and
`.pcrpkey` public key in each signed UKI; `systemd-stub` exposes them to the
initrd, so a UKI upgrade keeps unsealing the state without re-enrollment. Only
public key material is published. No key is stored in the repository or in the
runtime image's configuration.

The initramfs is built with the dracut `crypt` module and the systemd TPM2
cryptsetup token plugin, whose ELF dependencies pull in `tpm2-tss`. It includes
the build-time `/etc/crypttab`.

The unlock outcome has a stable serial contract. `mjolnir-state-enroll.service`
prints `MjolnirState: PCR policy enrolled` once the TPM2 slot is bound, and
`mjolnir-state-unlocked.service` prints `MjolnirState: unlocked` after
`var-lib-mjolnir.mount`. An `OnFailure=`
drop-in on `systemd-cryptsetup@mjolnir-state.service` starts
`mjolnir-state-unseal-failed.service`, which prints `PCR policy`,
`Failed to unseal` and the distinctive `MjolnirState: PCR policy miss` and
`MjolnirState: PCR unseal failed`. The distinctive needles are what the boot
assertions check: systemd-tpm2-setup logs a generic `Failed to unseal` and
systemd-pcrlock logs `Calculated new PCR policy` on a healthy boot. The
drop-in and the failure unit are also sealed into the
initramfs, because a PCR policy miss fails cryptsetup before switch-root. No
key material changes and the PCR 7 plus signed PCR 11 binding is untouched.
`testsuite/boot/test-boot.sh` boots two isolated OVMF plus swtpm cases against
the signed and unknown-key UKIs and asserts those needles. The harness keeps
each enroll VM alive until the enrollment needle appears, so it cannot mistake
the empty-key slot provisioned by `systemd-repart` for a PCR-bound slot; see
[testsuite/README.md](../testsuite/README.md) for the fixture contract.

## Factory reset

`io.mjolnir.Fleet.FactoryReset` requires a `scope`
(`node-identity`, `etcd-data`, `full`) and an exact confirmation string
`factory-reset:<scope>`. `io.mjolnir.Fleet.ResetPreflight` reports readiness
without changing state; `io.mjolnir.Fleet.SnapshotNow` starts the snapshot unit.

The scoped helper (`mjolnir-helper reset <scope>`) is a fail-closed state
machine. It requires a TPM2-sealed `reset-confirm` credential matching the
scope, discovers the control-plane topology, and only then cordons and drains
the node with `kubectl` before removing an explicit path allowlist:

- `node-identity`: kubelet configs and certs, the state partition's
  `/etc/machine-id` and WiFi profiles (the bind-mount sources, not the mounts).
- `etcd-data`: `/var/lib/etcd`, its persistent backing store, and control-plane
  PKI plus kubeadm kubeconfigs.
- `full`: both of the above, then `mjolnir-factory-reset.target`; systemd-repart
  deletes and recreates the state partition on the reset boot.

On a lone control plane, `etcd-data` and `full` additionally require a second
sealed credential and a snapshot uploaded off-node within the last 24 hours.
On multiple control planes the node's etcd member is removed from the quorum
before its data is wiped. The stock `factory-reset.target` asks for physical
confirmation to clear EFI/TPM, so our target omits those units for headless
operation.

After a reset the controller must re-provision credentials and rotate the
machine-id. The helper drains through `kubectl`, not kured's sentinel, so a
reset does not race a staged bootc update.

## Reproducibility

`just repro` builds `oci/mjolnir.bst` twice from scratch and compares the
BuildStream artifact CAS digest and a hash of the complete OCI layout. Both must
match. This is a weekly CI check.

## Golden image diff

On every push to `testing` and on every pull request, `build.yml` emits a
`/usr` file-list diff against the previously published `:testing` image
(`scripts/image-diff.sh`). Push builds run the script before the push, so the
old image is still the baseline. The diff is written to the job summary and
uploaded as the `mjolnir-image-diff` artifact. Volatile paths (`machine-id`,
`resolv.conf`, logs, `run`, whiteouts) are excluded.
