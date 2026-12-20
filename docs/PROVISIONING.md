# Provisioning

Mjolnir has no shell, no SSH daemon and no console login. A node is configured
entirely through **systemd credentials**, which the provisioning system passes
to the kernel (for example via `systemd.set_credential=...` on the command line
or through an Ignition-style initrd stage).

Credentials are read by `mjolnir-helper` from
`/run/credentials/@system/<name>` (system credentials) or from a unit's
`$CREDENTIALS_DIRECTORY`. They never live in the image or in the repository.

## Live ISO installer

The optional UEFI live ISO installs a node headlessly from a flat JSON config.
It consumes the credentials described here and stages operator-prepared
companion credentials on the installed ESP for the first boot. See
[docs/INSTALLER.md](INSTALLER.md) for the build and boot steps, credential
precedence, disk safety and post-install verification; this document remains
canonical for credential names, value formats and the generation workflow —
it is not duplicated there.

Companion `.cred` files are copied verbatim to `/loader/credentials/` on the
installed ESP, and plaintext credentials are encrypted there with
`systemd-creds encrypt` against the public key extracted from the installed
signed UKI. The six first-boot names — `role`, `join-token`, `ca-cert-hash`,
`control-plane-endpoint`, `wifi-ssid` and `wifi-psk` — are imported from that
directory by the corresponding units. Generate and inventory them as described
below; `mjolnir.enroll` is deliberately never staged because enrollment is
one-shot.

Use `scripts/make-credentials.py` to build the directory on the provisioning
host; it validates the values, writes files as 0600 in a 0700 directory, and
prints only the credential *names*:

```sh
python3 scripts/make-credentials.py --out ./cred --role worker \
  --join-token "$TOKEN" --ca-cert-hash "sha256:$HASH" \
  --endpoint control-plane.example:6443 \
  --wifi-ssid homelab --wifi-psk "$PSK" \
  --journal-forward-socket collector.example:19532 \
  --network-config ./network.conf \
  --auto-upgrade true \
  --tls-ca ./client-ca.pem --image-digest "$IMAGE_DIGEST"
```

The six first-boot credentials are written with the unprefixed names the helper
reads: `role`, `join-token`, `ca-cert-hash`, `control-plane-endpoint`,
`wifi-ssid` and `wifi-psk`. Only the attestation credentials
`mjolnir.image-digest` and `mjolnir.ak-public.pem` keep the `mjolnir.` prefix,
because the verifier helper reads those exact names.

Mount the resulting directory where the provisioning system expects it (for
example `/run/credentials/@system/`). Never commit it: add it to `.gitignore` or
keep it outside the repository.

For snapshots add `--snapshot-url https://... [--snapshot-token TOKEN]` to the
same invocation. The URL must be HTTPS; both values are written as 0600 files.

### Sealed reset credentials

Factory reset requires encrypted credentials delivered as systemd credentials
(`/run/credentials/@system/reset-confirm.cred` and `reset-lone-cp.cred`). They
are sealed to the signed PCR 11 policy so they are readable only by a trusted
boot. Create them off-node with the public key extracted from the signed UKI
(the public half is not a secret), then place the `.cred` files in the
provisioning credential directory:

```sh
objcopy -O binary -j .pcrpkey mjolnir.efi tpm2-pcr-public-key.pem
printf 'factory-reset:etcd-data' | \
  systemd-creds encrypt --name=reset-confirm --with-key=tpm2 \
    --tpm2-public-key=tpm2-pcr-public-key.pem - \
    reset-confirm.cred
printf 'lone-cp-etcd-wipe-v1' | \
  systemd-creds encrypt --name=reset-lone-cp --with-key=tpm2 \
    --tpm2-public-key=tpm2-pcr-public-key.pem - \
    reset-lone-cp.cred
```

Use the confirmation string for the scope you intend to allow. The helper
checks the decrypted value before any file is removed. Without both files the
reset units fail closed.

### Journal forwarding credential

`make-credentials.py --journal-forward-socket <address>` writes the address to
`journal.forward_to_socket`. `mjolnir-journal-forward.service` loads that
credential before journald starts and runs `mjolnir-helper journal-forward`.
The helper writes `/run/systemd/journald.conf.d/20-mjolnir-forward.conf` with
`ForwardToSocket=<address>`. The address stays in the credential directory;
no socket address or key material is stored in the image.

### Wired network credential

`make-credentials.py --network-config <file>` validates the file and writes it
as `mjolnir.network-config`. Use one of these forms:

```text
DHCP=yes
```

```text
ADDRESS=192.0.2.10/24
GATEWAY=192.0.2.1
DNS=192.0.2.53
```

`GATEWAY` is optional. `DNS` is required with `ADDRESS`. `DHCP=yes` cannot be
combined with static fields. `mjolnir-wifi.service` runs
`mjolnir-helper network-config` before `systemd-networkd.service`. The helper
writes `/run/systemd/network/10-mjolnir.network`. Invalid content stops the
helper before any file is written.

### Staged update opt-in credential

`make-credentials.py --auto-upgrade true` writes `mjolnir.auto-upgrade`.
`mjolnir-auto-upgrade.service` reads it before `timers.target` starts and
creates the wants symlink for `mjolnir-upgrade.timer`. Set the credential to
`false`, or leave it out, to keep the weekly timer disabled. The helper keeps
the symlink in sync with the credential on every boot.

### TPM2 attestation key (AK)

Node-side `TPM2_Quote` emission needs an attestation key inside the target
node's TPM. The image carries no key material and no provisioning tools, so the
AK is created off-node, on a provisioning host with direct access to that
node's TPM:

```sh
# One-time, against the target node's TPM, using the owner hierarchy.
tpm2_createprimary -C o -c primary.ctx
tpm2_createak -C primary.ctx -c ak.ctx -u ak-public.pem -n ak.name \
  -G rsa -g sha256 -s rsassa -f pem
tpm2_evictcontrol -C o -c ak.ctx 0x81000002
```

Copy `ak-public.pem` into the provisioning credential directory as
`mjolnir.ak-public.pem` (0600); the node uses it only to populate the
attestation report. `0x81000002` is the persistent handle the compiled
`mjolnir-fleet` helper uses; it is a TPM object handle, not a device path. The
AK private key never leaves the TPM. Record `ak-public.pem` in the verifier's
inventory first, then delete `primary.ctx`, `ak.ctx` and `ak-public.pem` from
the provisioning host. Pin the report's `akPublicKeyPem` to that recorded key —
the verifier otherwise trusts the public key carried in the report. Rotate by
evicting the old handle and repeating the steps; reports signed by the old AK
stop verifying once its public key leaves the inventory. A node without the
persistent AK or its public key credential still publishes PCR evidence but no
quote, so it cannot reach `verified: true`.

## Required credentials

| Name | Used by | Meaning |
| --- | --- | --- |
| `role` | init, join | `control-plane` or `worker` |
| `join-token` | join | kubeadm bootstrap token |
| `ca-cert-hash` | join | `sha256:<hash>` of the cluster CA |
| `control-plane-endpoint` | join | `host:6443` of the control plane |
| `wifi-ssid` | wifi | WiFi network name (station mode) |
| `wifi-psk` | wifi | 64-character hex WPA2/WPA3 PSK |
| `varlink-httpd.tls.trust` | varlink-httpd | PEM CA used to verify mTLS clients |
| `journal.forward_to_socket` | journal-forward | optional socket address for off-node journal export |
| `mjolnir.network-config` | network-config | optional networkd settings: `DHCP=yes`, or `ADDRESS=`, optional `GATEWAY=`, and `DNS=` |
| `mjolnir.auto-upgrade` | auto-upgrade | `true` enables the weekly staged update timer; `false` or absent leaves it off |
| `mjolnir.boot-report` | boot report | opt-in: print `bootc status` JSON on the serial console |
| `mjolnir.image-digest` | attestation | image digest (`sha256:<64 hex>`) from the signed release manifest; required for `verified: true` |
| `mjolnir.ak-public.pem` | attestation | PEM public key of the off-node provisioned AK; required for a `TPM2_Quote` |
| `registry-user`, `registry-token` | provisioning | optional GHCR credentials for the image pull |
| `etcd-snapshot-url`, `etcd-snapshot-token` | etcd snapshot | HTTPS destination and bearer token for off-node snapshots |
| `reset-confirm`, `reset-lone-cp` | reset services | TPM2-sealed confirmations, created off-node as `.cred` files |

The opt-in debug UKI lives at `/boot/mjolnir-debug/` in the image. To add it as
a second systemd-boot entry, copy `mjolnir-debug-<kver>.efi` to `/EFI/Linux/`
on the ESP and `mjolnir-debug.conf` to `/loader/entries/`. It is signed with a
DEBUG key that is not enrolled in firmware, so it is only usable with Secure
Boot disabled or with that key explicitly enrolled. It pins the same composefs
root as the default UKI.

`wifi-*` credentials are optional; without them the node uses wired networking
only. `mjolnir.network-config` is optional too. Without it the helper leaves
networkd configuration unchanged. `join-*` credentials are required on workers
and ignored on the control plane.

## First boot sequence

1. `mjolnir-wifi.service` runs `mjolnir-helper network-config`. The helper writes one networkd `.network` file from `mjolnir.network-config` when that credential is present. The same unit writes a NetworkManager keyfile from the WiFi credentials.
2. `systemd-networkd` obtains an address; `network-online.target` is reached.
3. `containerd.service` and `kubelet.service` start.
4. On the control plane, `mjolnir-init.service` runs `kubeadm init`.
5. `mjolnir-apply.service` waits for `/healthz`, then applies Cilium and
   KubeStellar manifests from `/usr/share/mjolnir/manifests`.
6. On workers, `mjolnir-join.service` runs `kubeadm join` with the token.
7. `varlink-httpd.socket` accepts mTLS connections on port 1031.

## Debugging a node that never joins

A node with no cluster connection still has to explain why. Two mechanisms work
before Kubernetes starts:

- The signed UKI carries `console=ttyS0,115200` and
  `systemd.journald.forward_to_console=1`. Journald writes warning-level and
  higher entries to the serial console. The kargs live in `kargs.d` and are
  baked into the signed `.cmdline`, so you cannot change them at boot time.
- When you supply `journal.forward_to_socket`, `mjolnir-journal-forward.service` writes a journald drop-in before journald starts. Off-node export then works even if the node never joins the cluster. Without the credential, only the serial console above is available.

The serial console carries warnings only, which limits traffic on slow ports.
When the socket credential is present, the journal drop-in also sends entries
off node. No address or key is stored in the image or in this repository.

## Management

Once the cluster is up:

- **Workloads and cluster state**: `kubectl` from an operator machine using
  `/etc/kubernetes/admin.conf` from the control plane.
- **Node state**: Varlink over HTTPS. Discover the available interfaces with:

```sh
curl --cacert ca.pem --cert client.pem --key client-key.pem \
  https://<node>:1031/services
```

The bridge also serves OpenAPI 3.1 descriptions at
`/openapi/{service}/{interface}`, so typed clients can be generated outside the
image. See the [Varlink bridge README](https://github.com/systemd/varlink-http-bridge)
for client configuration and the `--auth` options we deliberately do not use.

## Updates

`bootc upgrade --download-only` stages a new image and writes
`/run/reboot-required`. The **kured** DaemonSet (applied at bootstrap from
`plugins/console/manifests/kured.yaml`) watches that sentinel, cordons and
drains the node, reboots it with SIGRTMIN+5, and uncordons it on return.
Hold reboots cluster-wide with the kured lock annotation:

```sh
kubectl -n kube-system annotate ds kured \
  weave.works/kured-node-lock='{"nodeID":"manual"}' --overwrite
kubectl -n kube-system annotate ds kured weave.works/kured-node-lock-
```
