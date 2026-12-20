# Live ISO installer

Mjolnir ships a headless installer as a static Go binary in a UEFI live ISO.
There is no interactive disk picker and no shell or language interpreter in the
installed image: the installer runs `podman` and `bootc` with argv only, then
verifies what was written. The source of truth is [`installer/`](../installer/),
[`Justfile`](../Justfile) and [`include/versions.yml`](../include/versions.yml);
this page is the operator guide, not a second specification.

## Build and boot the ISO

Prerequisites are the host tools listed in [`installer/build-iso.sh`](../installer/build-iso.sh)
(`go`, `podman`, `mksquashfs`, `xorriso`, `mtools` and systemd-boot EFI files).
The build container and other build prerequisites are described in
[BUILD.md](BUILD.md); `just doctor` checks the host read-only.

```sh
just iso                 # build the live ISO into dist/
```

The ISO builder reads the pinned image and base digest from
[`include/versions.yml`](../include/versions.yml); it never substitutes a
mutable tag. Build the image first (`just build`) when the pin refers to a
locally exported image. To rebuild the installer after changing Go sources,
run `just iso` again — it starts from a clean staging tree.

Boot the resulting ISO on a UEFI x86_64 machine and select the **Mjolnir
Installer** entry in systemd-boot. The installer unit starts at
`multi-user.target` and logs to the journal and every console, so a headless
serial console (`console=ttyS0,115200`) is enough; no keyboard or graphical
console is required. Use `podman` networking as configured in the live root
(wired DHCP by default, or the WiFi credentials below). The signed UKI owns the
kernel command line, so the live boot options cannot become install-time kargs.

## Headless JSON configuration

The live root carries `/etc/mjolnir-installer.json`, and the unit starts the
binary with `--yes --config /etc/mjolnir-installer.json`. Replace or override
that file through your provisioning system; values are flat:

```json
{
  "image": "ghcr.io/huntedraven7/mjolnir@sha256:<PINNED_DIGEST_FROM_VERSIONS_YML>",
  "disk": "/dev/disk/by-id/<target-disk>",
  "role": "control-plane",
  "hostname": "mjolnir-cp-1",
  "ssid": "homelab",
  "psk": "<64-HEX-PSK>",
  "registryUser": "<operator>",
  "registryToken": "<token>",
  "filesystem": "btrfs",
  "encrypted": false,
  "reboot": false
}
```

`image` must be supplied by the config or `--image` and must be pinned by
`sha256:<64 hex>`; there is no default tag baked into the binary. `role` is
`control-plane` or `worker`. A worker additionally needs credentials for the
join token, CA hash and control-plane endpoint. Optional WiFi fields `ssid` and
`psk` must appear together, with a 64-character hex PSK. `encrypted` opts into
TPM2-backed encryption; `reboot` requests a reboot after successful
verification.

Flags: `--config`, `--yes`, `--dry-run`, `--version`, `--credentials-dir`,
`--image`, `--disk`, `--role` and `--encrypt`. For a quick plan without writes:

```sh
/opt/mjolnir-install --dry-run --config /etc/mjolnir-installer.json --disk /dev/disk/by-id/<target-disk>
```

A dry run prints the exact argv it would execute, with every secret value
redacted. Nothing is wiped, pulled, mounted or copied. Run `--version` to
print the installer version without touching any disk.

## Credential precedence

Secrets can come from the JSON config or from systemd credentials; credentials
always win over config values. Lookup order is:

1. `$CREDENTIALS_DIRECTORY` (set by systemd for the unit),
2. `--credentials-dir <dir>`,
3. `/run/credentials/mjolnir-installer.service`,
4. `/run/credentials/@system`.

The names are `role`, `wifi-ssid`, `wifi-psk`, `registry-user`,
`registry-token`, `join-token`, `ca-cert-hash`, `control-plane-endpoint`,
`varlink-httpd.tls.trust`, `mjolnir.network-config`, `mjolnir.image-digest`,
`mjolnir.ak-public.pem`, `postgres-password`, `console-jwt-secret` and
`console-bootstrap-token`. Value formats and how to generate the directory are
documented in [PROVISIONING.md](PROVISIONING.md); do not duplicate them here.

Credential values are never printed or logged. The registry token is passed to
`podman login --password-stdin`, never as an argv element or environment dump.
Optional credentials use `ImportCredential=` in the installer unit so an absent
file does not fail the unit; `LoadCredential=` would.

## Disk safety

An eligible target must be a real disk (`type=disk`), not removable, not
mounted, not the boot disk, and at least 20 GiB. Prefer a stable
`/dev/disk/by-id/...` path over a kernel device name: device names can change
between boots. With `--yes` the disk must be explicitly configured (config
`disk` or `--disk`) and appear on the eligible list; the installer never picks
a disk by itself. An absent or ambiguous disk is an error, not a guess.
`wipefs` is only used when wiping was explicitly requested and never runs in a
dry run.

The install itself is argv-only, with no shell in the image: `podman pull` of
the pinned image, then `podman run --rm --privileged --pid=host -v /dev:/dev
--tmpfs /run/udev -v /var/lib/containers:/var/lib/containers IMAGE bootc
install to-disk --composefs-backend --wipe --filesystem btrfs --bootloader
systemd [--block-setup tpm2-luks] DISK`. There is deliberately **no
`--karg`**: the signed UKI carries its own `.cmdline`, and install-time kargs
would be rejected or would diverge from what was measured.

## First-boot credential staging

After `bootc install to-disk`, the installer mounts the new ESP and prepares the
companion credentials for the first boot:

- operator-prepared `*.cred` files are copied verbatim to
  `/loader/credentials/`;
- plaintext credential files are encrypted in place for that path with
  `systemd-creds encrypt --name=<name> --with-key=tpm2
  --tpm2-public-key=<pcrpkey>`;
- `<pcrpkey>` is extracted from the installed *signed* UKI with
  `objcopy -O binary -j .pcrpkey`, so the sealed credentials match the PCR
  policy of the image that will boot.

The six first-boot units import `role`, `join-token`, `ca-cert-hash`,
`control-plane-endpoint`, `wifi-ssid` and `wifi-psk` via `ImportCredential=`.
`mjolnir.enroll` is never staged: enrollment must stay a one-shot operator
action, not a persistent credential. The installer reports every staging
failure instead of silently continuing; investigate the report before
rebooting, because a missing sealed credential makes the affected unit fail
closed. ESP staging is additive to the credential workflow in
[PROVISIONING.md](PROVISIONING.md) — it does not replace the operator's
credential generation and inventory steps.

## TPM2 and encryption opt-in

Encryption is off by default. Pass `--encrypt` (or set `encrypted: true`) to
add `--block-setup tpm2-luks` to `bootc install to-disk`; the LUKS key is
sealed to the machine's TPM2. Secure Boot key enrollment remains a separate,
manual hardware step documented in [ARCHITECTURE.md](ARCHITECTURE.md) and
[PROVISIONING.md](PROVISIONING.md). Staged TPM2 credentials are sealed to the
signed UKI's `.pcrpkey`, so replacing or resigning the UKI requires restaging
them.

## Verification

After the install, the installer checks the disk layout and boot assets before
reporting success:

- `lsblk` shows a vfat EFI System Partition and a btrfs root;
- the ESP mounts read-only and contains `EFI/BOOT/BOOT*.EFI`;
- `EFI/Linux/*.efi` contains the signed UKI.

A failed check is reported as a failed installation; do not boot a disk whose
verification failed. For a full install-and-boot proof in a VM, use `just
boot-test` (root, KVM and OVMF required). The image itself can be checked with
`just lint` and `just test`; the static installer contract is covered by
`tests/test_installer.py` and runs in `just test-static`.

## Limitations

- UEFI only: no BIOS/MBR or legacy systemd-boot fallback.
- x86_64 first; other architectures are not part of the ISO build yet.
- No interactive TUI or automatic disk selection: configuration and an
  explicit eligible disk are mandatory with `--yes`.
- No in-image key generation, Secure Boot enrollment or attestation AK
  provisioning; those remain operator steps described in
  [PROVISIONING.md](PROVISIONING.md).
- No install-time kargs; kernel options are fixed in the signed UKI.
- The pinned image must be reachable from the live root (local registry mirror
  or network with registry credentials when needed).
- Credentials must be prepared on a provisioning host and kept out of the
  repository; the ISO is not a credential generator.
