# Mjolnir mini installer

`mjolnir-install` is a small static Go binary that runs in the live ISO. It
pulls a **digest-pinned** bootc image and installs it to a local disk with
`bootc install to-disk`. It follows the knuckle model: all external commands
are executed as argv through a runner, so there is no shell, no SSH and no
interpreter in the image.

## Build

The module has zero dependencies. Build the binary for the ISO with:

```sh
cd installer
CGO_ENABLED=0 go build -trimpath -o /opt/mjolnir-install .
```

The ISO recipe expects the resulting `/opt/mjolnir-install`.

## Flags

| Flag | Meaning |
| --- | --- |
| `--config <file>` | Headless JSON config; replaces prompts for the values it sets. |
| `--image <ref>` | Digest-pinned image reference, `<ref>@sha256:<64 hex>`. Overrides config. |
| `--disk <path>` | Target block device. Overrides config. |
| `--role <role>` | `control-plane` or `worker`. Overrides config and credentials. |
| `--encrypt` | Bind the root filesystem to TPM2 with LUKS (`--block-setup tpm2-luks`). |
| `--credentials-dir <dir>` | Additional directory of systemd credentials (lower precedence than `$CREDENTIALS_DIRECTORY`). |
| `--yes` | Unattended: never prompt; an explicit eligible disk is required. |
| `--dry-run` | Print the exact argv for every command, with secrets redacted; perform no writes. |
| `--version` | Print the installer version. |

The installer does not accept kernel-argument flags: the signed UKI owns the
kernel command line and the installer never modifies it.

## Config JSON

Flat JSON as consumed by `--config`:

```json
{
  "image": "ghcr.io/huntedraven7/mjolnir@sha256:<64 lowercase hex>",
  "disk": "/dev/vda",
  "role": "worker",
  "hostname": "mjolnir-1",
  "ssid": "my-network",
  "psk": "<64 hex chars>",
  "registryUser": "",
  "registryToken": "",
  "filesystem": "btrfs",
  "encrypted": false,
  "reboot": false
}
```

`filesystem` defaults to `btrfs`. `image` has no default: it must be supplied by
the config or `--image`, and must end in `@sha256:` followed by 64 lowercase
hex digits. Mutable tags are rejected.

## Credentials

Secrets are delivered as systemd credentials, never baked into the ISO or its
config. Lookup is first-match-wins in this order:

1. `$CREDENTIALS_DIRECTORY` (the installer unit's imported credentials)
2. `--credentials-dir <dir>`
3. `/run/credentials/mjolnir-installer.service/`
4. `/run/credentials/@system/`

For a name present as a credential, **the credential overrides the config
value**. Recognized names:

`role`, `wifi-ssid`, `wifi-psk`, `registry-user`, `registry-token`,
`join-token`, `ca-cert-hash`, `control-plane-endpoint`,
`varlink-httpd.tls.trust`, `mjolnir.network-config`, `mjolnir.image-digest`,
`mjolnir.ak-public.pem`, `postgres-password`, `console-jwt-secret`,
`console-bootstrap-token`.

Credentials are **never stored in this repository**. Generate them on the
provisioning host with `scripts/make-credentials.py`, keep the output directory
outside the repo (or gitignored), and pass it to the live ISO. Credential files
are 0600 inside a 0700 directory.

### Validation

- `role` must be `control-plane` or `worker`.
- A `worker` must also provide `join-token` (`<6 lowercase>.<16 lowercase>`),
  `ca-cert-hash` (`sha256:<64 hex>`) and `control-plane-endpoint`
  (`host:port`, valid port).
- `wifi-ssid` and `wifi-psk` must be set together; the PSK is exactly 64 hex
  characters. The live ISO writes a NetworkManager keyfile with mode 0600.
- `mjolnir.image-digest`, when present, must be `sha256:<64 hex>`.
- Credential values are never printed or logged. The registry token is piped
  to `podman login --password-stdin`, never passed as an argv entry.

## Safety gates

- Disks are enumerated with `lsblk -P`. A disk is eligible only if it is a
  whole disk (`TYPE=disk`), not removable (`RM=0`), unmounted, not the device
  named on the kernel command line (including `root=UUID=`/`PARTUUID=`
  symlinks), and at least 20 GiB.
- `--yes` requires an explicit disk (`--disk` or config `disk`) that is on the
  eligible list. Without `--yes`, interactive selection requires typing the
  exact disk path before anything is erased.
- `wipefs`, `podman pull` and `bootc install to-disk --wipe --composefs-backend
  --filesystem btrfs --bootloader systemd` run in that order with argv only.
  `--block-setup tpm2-luks` is added for `--encrypt`/`"encrypted": true`.
- Post-install verification requires a vfat ESP containing `EFI/BOOT/BOOT*.EFI`
  and `EFI/Linux/*.efi`, plus the requested root filesystem. Failure is
  reported; success is not announced until verification passes.

## First-boot credential staging

After verification the installer mounts the installed ESP and stages first-boot
credentials under `/loader/credentials/`:

- Operator-prepared `*.cred` files are copied verbatim (they are already
  TPM2-sealed to the signed PCR policy).
- Plaintext credential files are encrypted with
  `systemd-creds encrypt --name=<name> --with-key=tpm2 --tpm2-public-key=<pcrpkey>`.
  `pcrpkey` is extracted from the installed signed UKI with
  `objcopy -O binary -j .pcrpkey`. Values supplied only in JSON for `role`,
  `wifi-ssid`, `wifi-psk` and `hostname` are staged the same way.
- `mjolnir.enroll` is deliberately **not** staged: it is a one-shot kernel
  credential for TPM enrollment and must never persist on the ESP.
- Any staging failure (mount, `objcopy`, `systemd-creds`, copy) aborts the
  install with an error; it is never silently ignored.

The ISO's `mjolnir-installer.service` starts
`/opt/mjolnir-install --yes --config /etc/mjolnir-installer.json`, imports
optional credentials with `ImportCredential=` (not `LoadCredential=`, which
fails on absent files), and logs to both the journal and the console.
