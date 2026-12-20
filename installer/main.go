// SPDX-License-Identifier: Apache-2.0
// mjolnir-install provisions a digest-pinned Mjolnir bootc image onto a local
// disk from the live ISO. Every external command is executed as argv through a
// runner: there is no shell. Secrets come from systemd credentials, never from
// the command line, and are never logged.
package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
)

const version = "1.0.0"

// ---------------------------------------------------------------- config ---

type config struct {
	Image         string `json:"image"`
	Disk          string `json:"disk"`
	Role          string `json:"role"`
	Hostname      string `json:"hostname"`
	SSID          string `json:"ssid"`
	PSK           string `json:"psk"`
	RegistryUser  string `json:"registryUser"`
	RegistryToken string `json:"registryToken"`
	Filesystem    string `json:"filesystem"`
	Encrypted     bool   `json:"encrypted"`
	Reboot        bool   `json:"reboot"`

	Yes bool `json:"-"`
	Dry bool `json:"-"`
}

func loadConfig(path string) (*config, error) {
	c := &config{Filesystem: "btrfs"}
	if path == "" {
		return c, nil
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(b, c); err != nil {
		return nil, err
	}
	if c.Filesystem == "" {
		c.Filesystem = "btrfs"
	}
	return c, nil
}

// ----------------------------------------------------------- credentials ---

// credentials holds the systemd credentials visible to this process. "plain"
// maps a name to the file holding its plaintext value; "sealed" maps a name to
// an operator-prepared, already-encrypted ".cred" file staged verbatim.
type credentials struct {
	values map[string]string
	plain  map[string]string
	sealed map[string]string
}

func (c *credentials) value(name string) string {
	if c == nil {
		return ""
	}
	return c.values[name]
}

func credentialDirs(extra string) []string {
	dirs := []string{}
	if d := os.Getenv("CREDENTIALS_DIRECTORY"); d != "" {
		dirs = append(dirs, d)
	}
	if extra != "" {
		dirs = append(dirs, extra)
	}
	return append(dirs, "/run/credentials/mjolnir-installer.service", "/run/credentials/@system")
}

// loadCredentials scans the directories in precedence order; the first
// directory containing a name wins, matching systemd's own lookup.
func loadCredentials(dirs []string) *credentials {
	c := &credentials{
		values: map[string]string{},
		plain:  map[string]string{},
		sealed: map[string]string{},
	}
	for _, dir := range dirs {
		entries, err := os.ReadDir(dir)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if e.IsDir() {
				continue
			}
			name := e.Name()
			path := filepath.Join(dir, name)
			if strings.HasSuffix(name, ".cred") {
				name = strings.TrimSuffix(name, ".cred")
				if _, seen := c.sealed[name]; !seen {
					c.sealed[name] = path
				}
				continue
			}
			if _, seen := c.plain[name]; seen {
				continue
			}
			b, err := os.ReadFile(path)
			if err != nil {
				continue
			}
			c.plain[name] = path
			c.values[name] = strings.TrimSpace(string(b))
		}
	}
	return c
}

// applyCredentials gives credentials precedence over config values for all
// secrets and provisioning fields. Explicit command-line flags are applied
// afterwards and therefore still win.
func (c *config) applyCredentials(cr *credentials) {
	if v := cr.value("role"); v != "" {
		c.Role = v
	}
	if v := cr.value("wifi-ssid"); v != "" {
		c.SSID = v
	}
	if v := cr.value("wifi-psk"); v != "" {
		c.PSK = v
	}
	if v := cr.value("registry-user"); v != "" {
		c.RegistryUser = v
	}
	if v := cr.value("registry-token"); v != "" {
		c.RegistryToken = v
	}
}

// ------------------------------------------------------------ validation ---

var (
	imageRe     = regexp.MustCompile(`^[^@\s]+@sha256:[a-f0-9]{64}$`)
	digestRe    = regexp.MustCompile(`^sha256:[a-f0-9]{64}$`)
	joinTokenRe = regexp.MustCompile(`^[a-z0-9]{6}\.[a-z0-9]{16}$`)
	pskRe       = regexp.MustCompile(`^[0-9a-fA-F]{64}$`)
)

// mjolnir.network-config is a first-boot network credential written by
// scripts/make-credentials.py. It is read from the credential directories and
// staged through the generic plaintext path; it is never synthesized from JSON.
const networkConfigCredential = "mjolnir.network-config"

// validNetworkConfig mirrors scripts/make-credentials.py's canonical_network_config:
// a lone "DHCP=yes", or ADDRESS/DNS with an optional GATEWAY, all of the same
// address family, with no zone ids or unknown/duplicate keys.
func validNetworkConfig(s string) bool {
	fields := map[string]string{}
	for _, line := range strings.Split(s, "\n") {
		entry := strings.TrimSpace(line)
		if entry == "" || strings.HasPrefix(entry, "#") {
			continue
		}
		key, value, ok := strings.Cut(entry, "=")
		if !ok {
			return false
		}
		key, value = strings.TrimSpace(key), strings.TrimSpace(value)
		switch key {
		case "DHCP", "ADDRESS", "GATEWAY", "DNS":
		default:
			return false
		}
		if _, dup := fields[key]; dup {
			return false
		}
		fields[key] = value
	}
	if dhcp, present := fields["DHCP"]; present {
		return dhcp == "yes" && len(fields) == 1
	}
	address, ok := fields["ADDRESS"]
	if !ok {
		return false
	}
	dnsText, ok := fields["DNS"]
	if !ok {
		return false
	}
	for _, name := range []string{"ADDRESS", "GATEWAY", "DNS"} {
		if strings.Contains(fields[name], "%") {
			return false
		}
	}
	if !strings.Contains(address, "/") {
		return false
	}
	prefix, err := netip.ParsePrefix(address)
	if err != nil {
		return false
	}
	dns, err := netip.ParseAddr(dnsText)
	if err != nil {
		return false
	}
	gatewayText, hasGateway := fields["GATEWAY"]
	var gateway netip.Addr
	if hasGateway {
		gateway, err = netip.ParseAddr(gatewayText)
		if err != nil {
			return false
		}
	}
	ipv4 := prefix.Addr().Is4()
	if dns.Is4() != ipv4 || (hasGateway && gateway.Is4() != ipv4) {
		return false
	}
	return true
}

func validEndpoint(s string) bool {
	host, port, err := net.SplitHostPort(s)
	if err != nil || host == "" || strings.ContainsAny(host, " \t/") {
		return false
	}
	n, err := strconv.Atoi(port)
	return err == nil && n >= 1 && n <= 65535
}

func validate(c *config, cr *credentials) error {
	if c.Image == "" {
		return errors.New("image is required (--image or config image)")
	}
	if !imageRe.MatchString(c.Image) {
		return errors.New("image must be digest-pinned: <ref>@sha256:<64 hex>")
	}
	switch c.Role {
	case "control-plane":
	case "worker":
		if !joinTokenRe.MatchString(cr.value("join-token")) {
			return errors.New("worker requires a join-token of <6 lowercase>.<16 lowercase>")
		}
		if !digestRe.MatchString(cr.value("ca-cert-hash")) {
			return errors.New("worker requires ca-cert-hash sha256:<64 hex>")
		}
		if !validEndpoint(cr.value("control-plane-endpoint")) {
			return errors.New("worker requires control-plane-endpoint host:port with a valid port")
		}
	default:
		return fmt.Errorf("role must be control-plane or worker, got %q", c.Role)
	}
	if (c.SSID == "") != (c.PSK == "") {
		return errors.New("wifi ssid and psk must both be set or both be empty")
	}
	if c.PSK != "" && !pskRe.MatchString(c.PSK) {
		return errors.New("wifi psk must be 64 hex characters")
	}
	if d := cr.value("mjolnir.image-digest"); d != "" && !digestRe.MatchString(d) {
		return errors.New("mjolnir.image-digest must be sha256:<64 hex>")
	}
	if v := cr.value(networkConfigCredential); v != "" && !validNetworkConfig(v) {
		return errors.New("mjolnir.network-config must be DHCP=yes alone, or ADDRESS=<ip/prefix> with DNS=<ip> and optional GATEWAY=<ip> of the same family, without zone ids, unknown or duplicate keys")
	}
	if c.Yes && c.Disk == "" {
		return errors.New("--yes requires an explicit disk via --disk or config disk")
	}
	return nil
}

// ----------------------------------------------------------------- runner ---

type runner interface {
	run(name string, args ...string) error
	runStdin(input, name string, args ...string) error
	output(name string, args ...string) (string, error)
}

type realRunner struct{}

func (realRunner) run(name string, args ...string) error {
	cmd := exec.Command(name, args...)
	cmd.Stdin = os.Stdin
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	return cmd.Run()
}

func (realRunner) runStdin(input, name string, args ...string) error {
	cmd := exec.Command(name, args...)
	cmd.Stdin = strings.NewReader(input)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	return cmd.Run()
}

func (realRunner) output(name string, args ...string) (string, error) {
	out, err := exec.Command(name, args...).Output()
	return strings.TrimSpace(string(out)), err
}

// dryRunner prints the exact argv it would execute, with known secret values
// redacted. Read-only queries (lsblk) still go to the real runner so disk
// selection can be shown accurately; nothing is ever written in dry mode.
type dryRunner struct {
	real   runner
	redact func(string) string
}

func (d dryRunner) argv(name string, args []string) string {
	parts := []string{d.redact(name)}
	for _, a := range args {
		parts = append(parts, d.redact(a))
	}
	return strings.Join(parts, " ")
}

func (d dryRunner) run(name string, args ...string) error {
	fmt.Printf("[dry-run] %s\n", d.argv(name, args))
	return nil
}

func (d dryRunner) runStdin(input, name string, args ...string) error {
	fmt.Printf("[dry-run] %s (stdin: %s)\n", d.argv(name, args), d.redact(strings.TrimSpace(input)))
	return nil
}

func (d dryRunner) output(name string, args ...string) (string, error) {
	return d.real.output(name, args...)
}

var secretCredentialNames = []string{
	"wifi-ssid", "wifi-psk", "registry-user", "registry-token",
	"join-token", "ca-cert-hash", "control-plane-endpoint",
	"mjolnir.image-digest", "mjolnir.ak-public.pem", "varlink-httpd.tls.trust",
	"postgres-password", "console-jwt-secret", "console-bootstrap-token",
}

func makeRedactor(c *config, cr *credentials) func(string) string {
	values := []string{c.RegistryUser, c.RegistryToken, c.SSID, c.PSK}
	for _, name := range secretCredentialNames {
		values = append(values, cr.value(name))
	}
	pairs := []string{}
	for _, v := range values {
		if v != "" {
			pairs = append(pairs, v, "***REDACTED***")
		}
	}
	if len(pairs) == 0 {
		return func(s string) string { return s }
	}
	return strings.NewReplacer(pairs...).Replace
}

// ------------------------------------------------------------------ disks ---

type diskInfo struct {
	Path  string
	Size  string
	Model string
}

var lsblkPair = regexp.MustCompile(`([A-Z]+)="((?:[^"\\]|\\.)*)"`)

func unescape(s string) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] == '\\' && i+1 < len(s) {
			i++
			switch s[i] {
			case 'n':
				b.WriteByte('\n')
			case 't':
				b.WriteByte('\t')
			default:
				b.WriteByte(s[i])
			}
			continue
		}
		b.WriteByte(s[i])
	}
	return b.String()
}

func parseLsblk(line string) map[string]string {
	fields := map[string]string{}
	for _, m := range lsblkPair.FindAllStringSubmatch(line, -1) {
		fields[m[1]] = unescape(m[2])
	}
	return fields
}

var sizeRe = regexp.MustCompile(`^([0-9]+(?:\.[0-9]+)?)([KMGTPE])$`)

func diskSizeBytes(size string) (float64, bool) {
	m := sizeRe.FindStringSubmatch(strings.TrimSpace(size))
	if m == nil {
		return 0, false
	}
	n, err := strconv.ParseFloat(m[1], 64)
	if err != nil {
		return 0, false
	}
	units := map[string]float64{
		"K": 1 << 10, "M": 1 << 20, "G": 1 << 30,
		"T": 1 << 40, "P": 1 << 50, "E": 1 << 60,
	}
	factor, ok := units[strings.ToUpper(m[2])]
	if !ok {
		return 0, false
	}
	return n * factor, true
}

const minDiskBytes = 20 * 1024 * 1024 * 1024 // 20 GiB

func canonical(path string) string {
	if resolved, err := filepath.EvalSymlinks(path); err == nil {
		return resolved
	}
	return path
}

// bootDevices resolves the devices named on the kernel command line. They are
// never eligible targets: a boot stick or the live root must not be erased.
func bootDevices() map[string]bool {
	set := map[string]bool{}
	b, err := os.ReadFile("/proc/cmdline")
	if err != nil {
		return set
	}
	for _, tok := range strings.Fields(string(b)) {
		var v string
		switch {
		case strings.HasPrefix(tok, "root="):
			v = strings.TrimPrefix(tok, "root=")
		case strings.HasPrefix(tok, "resume="):
			v = strings.TrimPrefix(tok, "resume=")
		case strings.HasPrefix(tok, "/dev/"):
			v = tok
		default:
			continue
		}
		v = strings.NewReplacer(
			"UUID=", "/dev/disk/by-uuid/",
			"PARTUUID=", "/dev/disk/by-partuuid/",
			"LABEL=", "/dev/disk/by-label/",
		).Replace(v)
		if strings.HasPrefix(v, "/dev/") {
			set[canonical(v)] = true
		}
	}
	return set
}

func disks(r runner) ([]diskInfo, error) {
	out, err := r.output("lsblk", "-P", "-o", "PATH,SIZE,TYPE,RM,MOUNTPOINT,MODEL")
	if err != nil {
		return nil, err
	}
	boot := bootDevices()
	var result []diskInfo
	for _, line := range strings.Split(out, "\n") {
		f := parseLsblk(line)
		if f["TYPE"] != "disk" || f["RM"] == "1" || f["MOUNTPOINT"] != "" {
			continue
		}
		path := f["PATH"]
		if path == "" || boot[canonical(path)] {
			continue
		}
		n, ok := diskSizeBytes(f["SIZE"])
		if !ok || n < minDiskBytes {
			continue
		}
		result = append(result, diskInfo{Path: path, Size: f["SIZE"], Model: f["MODEL"]})
	}
	sort.Slice(result, func(i, j int) bool { return result[i].Path < result[j].Path })
	return result, nil
}

func describeDisk(d diskInfo) string {
	if d.Model != "" {
		return fmt.Sprintf("%s %s %s", d.Path, d.Size, d.Model)
	}
	return fmt.Sprintf("%s %s", d.Path, d.Size)
}

func prompt(in *bufio.Reader, label, def string) string {
	if def != "" {
		fmt.Printf("%s [%s]: ", label, def)
	} else {
		fmt.Printf("%s: ", label)
	}
	line, _ := in.ReadString('\n')
	line = strings.TrimSpace(line)
	if line == "" {
		return def
	}
	return line
}

func selectDisk(c *config, r runner) (string, error) {
	if c.Disk != "" {
		if c.Dry {
			return c.Disk, nil
		}
		list, err := disks(r)
		if err != nil {
			return "", err
		}
		for _, d := range list {
			if d.Path == c.Disk {
				return c.Disk, nil
			}
		}
		return "", fmt.Errorf("configured disk %q is not eligible (must be a non-removable, unmounted, non-boot disk >= 20 GiB)", c.Disk)
	}
	if c.Yes {
		return "", errors.New("--yes requires an explicit disk via --disk or config disk")
	}
	list, err := disks(r)
	if err != nil {
		return "", err
	}
	if len(list) == 0 {
		return "", errors.New("no eligible disks: removable, mounted, boot and small disks are excluded")
	}
	fmt.Println("Available disks:")
	for i, d := range list {
		fmt.Printf("  %d) %s\n", i+1, describeDisk(d))
	}
	in := bufio.NewReader(os.Stdin)
	choice := prompt(in, "Select disk number", "1")
	var idx int
	if _, err := fmt.Sscanf(choice, "%d", &idx); err != nil || idx < 1 || idx > len(list) {
		return "", fmt.Errorf("invalid selection %q", choice)
	}
	selected := list[idx-1]
	fmt.Printf("WARNING: %s will be completely erased.\n", selected.Path)
	if confirm := prompt(in, "Type the disk path to confirm", ""); confirm != selected.Path {
		return "", errors.New("disk confirmation did not match; nothing was changed")
	}
	return selected.Path, nil
}

// ------------------------------------------------------------ networking ---

func wifiConnect(r runner, ssid, psk string) error {
	if ssid == "" || psk == "" {
		return nil
	}
	if err := os.MkdirAll("/etc/NetworkManager/system-connections", 0700); err != nil {
		return err
	}
	name := strings.NewReplacer("/", "_", "\\", "_", "..", "_").Replace(ssid)
	path := filepath.Join("/etc/NetworkManager/system-connections", name+".nmconnection")
	body := fmt.Sprintf("[connection]\nid=%s\ntype=wifi\nautoconnect=true\n\n[wifi]\nmode=infrastructure\nssid=%s\n\n[wifi-security]\nkey-mgmt=wpa-psk\npsk=%s\n\n[ipv4]\nmethod=auto\n\n[ipv6]\nmethod=auto\n", ssid, ssid, psk)
	if err := os.WriteFile(path, []byte(body), 0600); err != nil {
		return err
	}
	if err := r.run("nmcli", "connection", "reload"); err != nil {
		return err
	}
	return r.run("nmcli", "connection", "up", ssid)
}

func registryHost(image string) string {
	ref := image
	if i := strings.IndexByte(ref, '@'); i >= 0 {
		ref = ref[:i]
	}
	if i := strings.IndexByte(ref, '/'); i >= 0 {
		return ref[:i]
	}
	return "docker.io"
}

func registryLogin(r runner, image, user, token string) error {
	if user == "" || token == "" {
		return nil
	}
	// The token goes to the child's stdin; an argv entry would leak it in the
	// process table.
	return r.runStdin(token+"\n", "podman", "login", registryHost(image), "-u", user, "--password-stdin")
}

// -------------------------------------------------------------- install ---

func install(c *config, disk string, r runner) error {
	if err := r.run("wipefs", "--all", "--force", disk); err != nil {
		fmt.Fprintf(os.Stderr, "warning: wipefs %s: %v (continuing; bootc install will wipe)\n", disk, err)
	}
	if err := r.run("podman", "pull", c.Image); err != nil {
		return fmt.Errorf("pull image: %w", err)
	}
	// The signed UKI owns the kernel command line; never modify it here.
	args := []string{
		"run", "--rm", "--privileged", "--pid=host",
		"-v", "/dev:/dev",
		"--tmpfs", "/run/udev",
		"-v", "/var/lib/containers:/var/lib/containers",
		c.Image,
		"bootc", "install", "to-disk",
		"--composefs-backend", "--wipe",
		"--filesystem", c.Filesystem,
		"--bootloader", "systemd",
	}
	if c.Encrypted {
		args = append(args, "--block-setup", "tpm2-luks")
	}
	args = append(args, disk)
	if err := r.run("podman", args...); err != nil {
		return fmt.Errorf("bootc install: %w", err)
	}
	return nil
}

// partitions maps each filesystem type found on the disk to its first
// partition. lsblk -P prints flat KEY="value" rows, so no tree walk is needed.
func partitions(r runner, disk string) (map[string]string, error) {
	out, err := r.output("lsblk", "-P", "-o", "PATH,TYPE,FSTYPE", disk)
	if err != nil {
		return nil, err
	}
	result := map[string]string{}
	for _, line := range strings.Split(out, "\n") {
		f := parseLsblk(line)
		if f["TYPE"] != "part" || f["FSTYPE"] == "" || f["PATH"] == "" {
			continue
		}
		if _, seen := result[f["FSTYPE"]]; !seen {
			result[f["FSTYPE"]] = f["PATH"]
		}
	}
	return result, nil
}

func mountESP(r runner, esp string, readOnly bool) (string, func(), error) {
	if esp == "" {
		return "", nil, errors.New("installed disk has no vfat ESP")
	}
	mnt, err := os.MkdirTemp("", "mjolnir-esp-")
	if err != nil {
		return "", nil, err
	}
	args := []string{esp, mnt}
	if readOnly {
		args = []string{"-o", "ro", esp, mnt}
	}
	if err := r.run("mount", args...); err != nil {
		os.RemoveAll(mnt)
		return "", nil, fmt.Errorf("mount ESP %s: %w", esp, err)
	}
	return mnt, func() {
		_ = r.run("umount", mnt)
		_ = os.RemoveAll(mnt)
	}, nil
}

// verifyInstall checks the installed disk before declaring success: a vfat
// ESP with the systemd-boot fallback loader and a signed UKI, plus the root
// filesystem requested in the config.
func verifyInstall(r runner, disk, rootFS string) error {
	parts, err := partitions(r, disk)
	if err != nil {
		return err
	}
	root := parts[rootFS]
	if root == "" {
		return fmt.Errorf("installed disk has no %s root partition", rootFS)
	}
	mnt, unmount, err := mountESP(r, parts["vfat"], true)
	if err != nil {
		return err
	}
	defer unmount()

	loaders, err := filepath.Glob(filepath.Join(mnt, "EFI", "BOOT", "BOOT*.EFI"))
	if err != nil || len(loaders) == 0 {
		return errors.New("no systemd-boot loader in ESP/EFI/BOOT/BOOT*.EFI")
	}
	ukis, err := filepath.Glob(filepath.Join(mnt, "EFI", "Linux", "*.efi"))
	if err != nil || len(ukis) == 0 {
		return errors.New("no signed UKI in ESP/EFI/Linux/*.efi")
	}
	fmt.Printf("Verified %s: root %s, loader %s, UKI %s\n", disk, root, filepath.Base(loaders[0]), filepath.Base(ukis[0]))
	return nil
}

// ------------------------------------------------- first-boot credentials ---

// mjolnir.enroll is a one-shot kernel credential for TPM enrollment. It must
// never be persisted on the ESP, or enrollment would repeat on every boot.
var stageSkip = map[string]bool{"mjolnir.enroll": true}

type stagedCredential struct {
	name  string
	src   string // read from this credential file
	value string // otherwise write this value to stdin
}

func sortedKeys(m map[string]string) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func copyFile(src, dst string, mode os.FileMode) error {
	b, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	return os.WriteFile(dst, b, mode)
}

func stageCredentials(c *config, cr *credentials, disk string, r runner) error {
	if c.Dry {
		fmt.Printf("[dry-run] stage first-boot credentials on ESP of %s\n", disk)
		return nil
	}

	// Values that may only live in JSON are synthesized as credentials so the
	// installed node can import them on first boot.
	staged := []stagedCredential{}
	for _, name := range sortedKeys(cr.plain) {
		if stageSkip[name] {
			continue
		}
		staged = append(staged, stagedCredential{name: name, src: cr.plain[name], value: cr.value(name)})
	}
	synthesized := map[string]string{
		"role":      c.Role,
		"wifi-ssid": c.SSID,
		"wifi-psk":  c.PSK,
		"hostname":  c.Hostname,
	}
	for _, name := range sortedKeys(synthesized) {
		value := synthesized[name]
		if value == "" || stageSkip[name] {
			continue
		}
		if _, present := cr.plain[name]; present {
			continue
		}
		staged = append(staged, stagedCredential{name: name, value: value})
	}

	parts, err := partitions(r, disk)
	if err != nil {
		return err
	}
	mnt, unmount, err := mountESP(r, parts["vfat"], false)
	if err != nil {
		return err
	}
	defer unmount()

	destDir := filepath.Join(mnt, "loader", "credentials")
	if err := os.MkdirAll(destDir, 0700); err != nil {
		return err
	}

	// Operator-prepared .cred files are already sealed to the PCR policy.
	for _, name := range sortedKeys(cr.sealed) {
		if stageSkip[name] {
			continue
		}
		dest := filepath.Join(destDir, name+".cred")
		if err := copyFile(cr.sealed[name], dest, 0600); err != nil {
			return fmt.Errorf("stage %s.cred verbatim: %w", name, err)
		}
		fmt.Printf("Staged %s.cred verbatim\n", name)
	}

	if len(staged) == 0 {
		return nil
	}

	// Seal plaintext credentials to the signed UKI's PCR public key. The key
	// is public material; only the encrypted .cred files leave the installer.
	ukis, err := filepath.Glob(filepath.Join(mnt, "EFI", "Linux", "*.efi"))
	if err != nil || len(ukis) == 0 {
		return errors.New("no installed UKI to extract .pcrpkey from")
	}
	tmp, err := os.MkdirTemp("", "mjolnir-pcr-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	pcrKey := filepath.Join(tmp, "tpm2-pcr-public-key.pem")
	if err := r.run("objcopy", "-O", "binary", "-j", ".pcrpkey", ukis[0], pcrKey); err != nil {
		return fmt.Errorf("extract .pcrpkey: %w", err)
	}

	for _, cred := range staged {
		args := []string{
			"encrypt", "--name=" + cred.name,
			"--with-key=tpm2", "--tpm2-public-key=" + pcrKey,
		}
		dest := filepath.Join(destDir, cred.name+".cred")
		if cred.src != "" {
			args = append(args, cred.src, dest)
			if err := r.run("systemd-creds", args...); err != nil {
				return fmt.Errorf("seal credential %s: %w", cred.name, err)
			}
		} else {
			args = append(args, "-", dest)
			if err := r.runStdin(cred.value+"\n", "systemd-creds", args...); err != nil {
				return fmt.Errorf("seal credential %s: %w", cred.name, err)
			}
		}
		fmt.Printf("Staged %s.cred (TPM2-sealed)\n", cred.name)
	}
	return nil
}

// ------------------------------------------------------------------- run ---

func run(c *config, cr *credentials, r runner) error {
	disk, err := selectDisk(c, r)
	if err != nil {
		return err
	}
	if c.Dry {
		if c.SSID != "" {
			fmt.Printf("[dry-run] configure WiFi for %s\n", c.SSID)
		}
	} else if err := wifiConnect(r, c.SSID, c.PSK); err != nil {
		return fmt.Errorf("wifi: %w", err)
	}
	if err := registryLogin(r, c.Image, c.RegistryUser, c.RegistryToken); err != nil {
		return fmt.Errorf("registry login: %w", err)
	}
	if err := install(c, disk, r); err != nil {
		return err
	}
	if c.Dry {
		fmt.Printf("[dry-run] verify installed disk %s\n", disk)
	} else if err := verifyInstall(r, disk, c.Filesystem); err != nil {
		return fmt.Errorf("post-install verification: %w", err)
	}
	if err := stageCredentials(c, cr, disk, r); err != nil {
		return fmt.Errorf("credential staging: %w", err)
	}
	if c.Hostname != "" {
		fmt.Printf("Hostname %q staged for first-boot provisioning.\n", c.Hostname)
	}
	if c.Reboot {
		return r.run("systemctl", "reboot")
	}
	return nil
}

func die(prefix string, err error) {
	fmt.Fprintf(os.Stderr, "%s: %v\n", prefix, err)
	os.Exit(1)
}

func main() {
	configPath := flag.String("config", "", "headless JSON config file")
	yes := flag.Bool("yes", false, "unattended: require an explicit, eligible disk and never prompt")
	dryRun := flag.Bool("dry-run", false, "print commands without executing them; redact secrets")
	showVersion := flag.Bool("version", false, "print the installer version")
	credentialsDir := flag.String("credentials-dir", "", "extra directory of systemd credentials")
	image := flag.String("image", "", "digest-pinned image reference (<ref>@sha256:<64 hex>)")
	disk := flag.String("disk", "", "target block device")
	role := flag.String("role", "", "node role: control-plane or worker")
	encrypt := flag.Bool("encrypt", false, "bind the root filesystem to TPM2 with LUKS")
	flag.Parse()

	if *showVersion {
		fmt.Println("mjolnir-install " + version)
		return
	}

	c, err := loadConfig(*configPath)
	if err != nil {
		die("config", err)
	}
	cr := loadCredentials(credentialDirs(*credentialsDir))
	c.applyCredentials(cr)
	if *image != "" {
		c.Image = *image
	}
	if *disk != "" {
		c.Disk = *disk
	}
	if *role != "" {
		c.Role = *role
	}
	if *encrypt {
		c.Encrypted = true
	}
	c.Yes = *yes
	c.Dry = *dryRun

	if err := validate(c, cr); err != nil {
		die("invalid configuration", err)
	}

	var r runner = realRunner{}
	if c.Dry {
		r = dryRunner{real: r, redact: makeRedactor(c, cr)}
	}
	if err := run(c, cr, r); err != nil {
		die("install failed", err)
	}
	fmt.Println("Mjolnir installed successfully")
}
