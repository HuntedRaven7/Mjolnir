# Mjolnir testsuite

Adapters for running Mjolnir's cluster-level checks without a shell or SSH user
inside the image. The checks run from the runner host against kind-based
clusters and the mTLS Varlink API.

## Layout

- `features/*.feature` — behave-style descriptions of boot, status and
  impermanence behaviour (documentation of intent, not executable tests).
- `multinode/` — kind-based KubeStellar WDS↔ITS propagation test, run by
  `.github/workflows/multinode.yml` on `testing`.
- `plugin-smoke.sh` — Console plugin smoke check, run by
  `.github/workflows/plugin-test.yml`.
- `boot/test-boot.sh` — install + OVMF boot proof and the two Secure Boot
  swtpm cases, run by the `image` job in `.github/workflows/build.yml` on pull
  requests and pushes.

## Boot verification

The boot test installs the built image with `bootc install to-disk` directly
(no custom installer), extracts the signed `.cmdline` from the installed UKI,
recomputes the composefs digest from the image under test, and boots the disk
under OVMF. It asserts that the installed UKI pins that locally computed
digest, that the booted image opens its Varlink socket, that no systemd unit
failed, and that the separately signed debug UKI pins the same root as a
distinct systemd-boot entry. It does not run `bootc status` or verify a
signature: the `.cmdline` is read from the UKI and the digest is compared
with a digest computed from the local image. See
[docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md).

Run it locally with `sudo just boot-test` after `just build`; it needs root,
KVM, QEMU, OVMF and `objcopy`. The Secure Boot cases additionally need `swtpm`.

## Secure Boot unlock cases

`boot/test-boot.sh` appends two cases after the OVMF check above. The image
stages `systemd-repart` in the initramfs before `cryptsetup.target`, so the
guest's first boot creates `MjolnirState` with its empty-key LUKS2 slot. The
harness no longer provisions the partition on the host. Each case copies the
installed disk and gets its own copy of the enrolled OVMF variable store and
its own swtpm state directory, so a failed unseal in one case cannot leak into
the other. The case VMs receive firstboot settings as SMBIOS systemd credentials
(locale, keymap, timezone, hostname and a throwaway root password) so the
interactive firstboot prompt cannot stall `local-fs.target`. Both cases first
boot `uki-signed.efi` to establish the TPM2 enrollment, then reboot with the
case's update:

| Case | Update installed in the ESP | Required serial evidence |
| --- | --- | --- |
| signed | `uki-signed.efi` | `MjolnirState: unlocked`, no `MjolnirState: PCR unseal failed` |
| unknown | `uki-unknown.efi` | `MjolnirState: PCR policy miss` and `MjolnirState: PCR unseal failed`, no unlock |

The unlock unit also emits `MJOLNIR-UNLOCKED-NEEDLE` as a trailing token:
systemd status messages can overwrite the start of a serial line, so CI reads
that token while the human-readable `MjolnirState: unlocked` line remains the
public contract for downstream consumers.

Each case's first boot must also print `MjolnirState: enrollment starting` and
then `MjolnirState: PCR policy enrolled` from `mjolnir-state-enroll.service`.
That unit runs in the initrd before cryptsetup attaches the state mapping;
the harness passes it a `mjolnir.enroll` SMBIOS credential on the first boot
only, so later boots never rebind the TPM2 slot.
The harness waits for the completion needle before it shuts the enroll VM down:
the unlock needle runs at the same target and would otherwise let the harness
kill `systemd-cryptenroll` mid-flight, leaving the empty-key slot from
`systemd-repart` in place. An empty-key slot unlocks under any UKI, so the
unknown case would never hit a PCR miss at all. The start needle is asserted
first so a unit skipped by its conditions is distinguishable from a
`cryptenroll` failure.

The needles come from image units, not from journal text the guest happens to
emit. `mjolnir-state-unlocked.service` runs at `multi-user.target` when the
decrypted `MjolnirState` mapping exists; `local-fs.target` is reached before
preset wants symlinks take effect under the volatile root. A drop-in for
`systemd-cryptsetup@mjolnir\x2dstate.service`
wires `OnFailure=` to `mjolnir-state-unseal-failed.service`; that unit and the
drop-in are installed in both the rootfs and the initramfs because the PCR miss
fails cryptsetup before switch-root. Both units use
`StandardOutput=journal+console` / `StandardError=journal+console`; a bare
`console` specifier is invalid in systemd and is silently dropped. The signed
cmdline enables journald forwarding to `ttyS0`, so the needles reach the serial
log both before and after switch-root.

### Fixtures

The three fixtures are generated from the same signing artifacts as the image
under test by `just fixtures` (CI runs this before the boot test). Their PCR
signature and measured kernel/initrd/cmdline therefore belong to this build.
The harness reads them from `FIXTURE_DIR`. CI sets that variable to
`fixtures-out/`, where `just fixtures` writes the files. For a local run, export
`FIXTURE_DIR=$PWD/fixtures-out`; otherwise the harness looks in
`${RUNNER_TEMP:-/tmp}/mjolnir-secureboot-fixtures`. The published release assets
are for the downstream Gram harness, not for this gate:

| File | Meaning |
| --- | --- |
| `OVMF_VARS.enrolled.fd` | Variable store with PK/KEK/db holding the test key, Secure Boot enabled; copied fresh per case |
| `uki-signed.efi` | Signed update that satisfies the existing PCR 11 policy |
| `uki-unknown.efi` | Same boot, signed with an unknown PCR signing key |

Env overrides: `FIXTURE_DIR`, `SECUREBOOT_FIXTURE_DIR`, `OVMF_VARS_ENROLLED`,
`UKI_SIGNED`, `UKI_UNKNOWN`, `SIGNED_LOG`, `UNKNOWN_LOG`, `SWTPM`, `BOOT_WAIT`,
`GRACE_SECONDS`, and the needle overrides `UNLOCK_NEEDLE`, `ENROLL_NEEDLE`,
`ENROLL_START_NEEDLE`, `PCR_NEEDLE`, `UNSEAL_FAIL_NEEDLE`. Missing fixtures are
an error by default: `just boot-test` and the `image` CI job fail if
`FIXTURE_DIR` does not hold the three generated files. For a local run that
intentionally wants the SKIP logs, set
`MJOLNIR_ALLOW_MISSING_FIXTURES=1 just boot-test`; CI never sets that opt-out.
The static checks in `tests/test_units.py` still run on every PR regardless.
Both serial logs are uploaded as the `mjolnir-secureboot-serial-logs` artifact.
