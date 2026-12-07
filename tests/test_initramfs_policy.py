#!/usr/bin/env python3
"""Unit tests for the initramfs interpreter gate; no image build required."""

from __future__ import annotations

import compression.zstd
import gzip
import lzma
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import interpreter_policy as policy


def newc(path: str, payload: bytes = b"", mode: int = 0o100644) -> bytes:
    fields = [
        b"070701", b"00000001", f"{mode:08x}".encode(), b"00000000",
        b"00000000", b"00000001", b"00000000", f"{len(payload):08x}".encode(),
        b"00000000", b"00000000", b"00000000", b"00000000",
        f"{len(path) + 1:08x}".encode(), b"00000000",
    ]
    out = b"".join(fields) + path.encode() + b"\0"
    out += b"\0" * ((-len(out)) % 4)
    out += payload
    out += b"\0" * ((-len(out)) % 4)
    return out


def cpio(entries: list[bytes]) -> bytes:
    return b"".join(entries) + newc("TRAILER!!!", mode=0)


def initramfs(entries: list[bytes], microcode: bool = False) -> bytes:
    prefix = cpio([newc("kernel/x86/microcode/ucode.bin", b"ucode")]) if microcode else b""
    # dracut pads the microcode archive before the compressed one.
    return prefix + (b"\0" * 64 if microcode else b"") + compression.zstd.compress(cpio(entries))


def check(blob: bytes):
    members = policy.iter_initramfs_members(blob)
    return policy.check_initramfs(members)


def test_clean_initramfs_passes() -> None:
    blob = initramfs([
        newc("usr/bin/mjolnir-helper", b"\x7fELFcompiled", mode=0o100755),
        newc("etc/hostname", b"mjolnir\n"),
    ])
    assert check(blob) == []


def test_shell_and_hook_script_fail() -> None:
    blob = initramfs([
        newc("usr/bin/bash", b"\x7fELFcompiled", mode=0o100755),
        newc("bin/sh", b"bash", mode=0o120777),
        newc("usr/lib/dracut/hooks/initqueue/50mount.sh", b"#!/bin/sh\nmount /dev/root\n"),
    ])
    errors = check(blob)
    assert len(errors) == 3, errors
    assert any("/usr/bin/bash" in e and "interpreter binary" in e for e in errors)
    assert any("/bin/sh" in e for e in errors)
    assert any("50mount.sh" in e and "#!/bin/sh" in e for e in errors)


def test_microcode_prefix_is_walked() -> None:
    blob = initramfs([newc("bin/sh", b"bash", mode=0o120777)], microcode=True)
    assert any("/bin/sh" in e for e in check(blob))


def test_no_allowlist_escape_hatch() -> None:
    assert "initramfs" not in policy.SECTIONS
    blob = initramfs([newc("usr/bin/bash", b"\x7fELF", mode=0o100755)])
    assert check(blob)


def test_initramfs_discovered_by_content_at_any_path() -> None:
    blob = initramfs([newc("usr/bin/sh", b"bash", mode=0o120777)])
    assert policy.looks_like_initramfs(blob)
    assert any("/usr/bin/sh" in e for e in check(blob))


def test_gzip_and_xz_frames_are_walked() -> None:
    archive = cpio([newc("bin/sh", b"bash", mode=0o120777)])
    for blob in (gzip.compress(archive), lzma.compress(archive)):
        assert policy.looks_like_initramfs(blob)
        assert any("/bin/sh" in e for e in check(blob)), "compressed shell escaped the gate"


def test_compressed_non_initramfs_is_not_walked() -> None:
    blob = compression.zstd.compress(b"an ordinary compressed file" * 8)
    assert not policy.looks_like_initramfs(blob)


def test_non_cpio_frame_fails_loudly() -> None:
    blob = b"\x00" * 8 + compression.zstd.compress(b"not a cpio archive")
    try:
        policy.iter_initramfs_members(blob)
    except ValueError:
        return
    raise AssertionError("compressed non-cpio frame did not raise")


def test_doc_and_license_shebang_is_not_exempt() -> None:
    files = [
        ("usr/share/doc/pkg/start", b"#!/bin/sh\necho hi\n"),
        ("usr/share/licenses/pkg/lint", b"#!/usr/bin/perl\nprint 1;\n"),
    ]
    errors = policy.check_content(files, policy.load_allowlist())
    assert len(errors) == 2, errors


def test_malformed_initramfs_fails_loudly() -> None:
    try:
        policy.iter_initramfs_members(b"not an initramfs")
    except ValueError:
        return
    raise AssertionError("malformed initramfs did not raise")


def test_initramfs_tpm_prerequisites_present() -> None:
    from test_tpm_support import TPM_TOKEN_PLUGIN, TSS_LIBS, check_initramfs_tpm

    entries = [
        newc(f"usr/lib/cryptsetup/{TPM_TOKEN_PLUGIN}", b"\x7fELFplugin"),
        *[newc(f"usr/lib/x86_64-linux-gnu/{lib}", b"\x7fELFlib") for lib in TSS_LIBS],
        newc("usr/lib/tmpfiles.d/cryptsetup.conf", b"d /run/cryptsetup 0700 root root -\n"),
    ]
    errors = check_initramfs_tpm(policy.iter_initramfs_members(initramfs(entries)))
    assert errors == [], errors


def test_initramfs_tpm_prerequisites_missing() -> None:
    from test_tpm_support import TPM_TOKEN_PLUGIN, TSS_LIBS, check_initramfs_tpm

    base = [
        newc(f"usr/lib/cryptsetup/{TPM_TOKEN_PLUGIN}", b"\x7fELFplugin"),
        *[newc(f"usr/lib/x86_64-linux-gnu/{lib}", b"\x7fELFlib") for lib in TSS_LIBS],
        newc("usr/lib/tmpfiles.d/cryptsetup.conf", b"d /run/cryptsetup 0700 root root -\n"),
    ]
    cases = [
        ([e for e in base if TPM_TOKEN_PLUGIN.encode() not in e], TPM_TOKEN_PLUGIN),
        ([e for e in base if b"libtss2-tcti-device.so.0" not in e], "libtss2-tcti-device.so.0"),
        ([e for e in base if b"tmpfiles.d/cryptsetup.conf" not in e], "/run/cryptsetup"),
    ]
    for entries, needle in cases:
        errors = check_initramfs_tpm(policy.iter_initramfs_members(initramfs(entries)))
        assert any(needle in e for e in errors), (needle, errors)


def test_image_content_check_walks_initramfs_tpm_artifacts() -> None:
    import test_image_contents as image_contents
    from test_tpm_support import TPM_TOKEN_PLUGIN, TSS_LIBS

    entries = [
        newc(f"usr/lib/cryptsetup/{TPM_TOKEN_PLUGIN}", b"\x7fELF"),
        *[newc(f"usr/lib/x86_64-linux-gnu/{lib}", b"\x7fELF") for lib in TSS_LIBS],
        newc("usr/lib/tmpfiles.d/cryptsetup.conf", b"d /run/cryptsetup 0700 root root -\n"),
    ]
    blob = {"data": initramfs(entries)}
    original = image_contents.image_files

    def fake_image_files(image, on_file=None):
        if on_file:
            on_file("usr/lib/modules/6.1/initramfs.img", blob["data"])
        return (["usr/lib/modules/6.1/initramfs.img"], [])

    image_contents.image_files = fake_image_files
    try:
        errors = image_contents.check("fake:latest")
        tpm_errors = [e for e in errors if "initramfs" in e]
        assert tpm_errors == [], tpm_errors
        blob["data"] = initramfs(entries[:-1])
        errors = image_contents.check("fake:latest")
        assert any("/run/cryptsetup" in e for e in errors), errors
    finally:
        image_contents.image_files = original


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok {test.__name__}")
    print(f"{len(tests)} initramfs policy tests passed")
