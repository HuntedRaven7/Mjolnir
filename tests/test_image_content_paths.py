#!/usr/bin/env python3
"""Unit tests for image path gates; no image build required."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_image_contents as content


def test_forbidden_path_under_doc_is_flagged() -> None:
    errors = content.check_paths(["usr/share/doc/pkg/examples/demo.py"])
    assert errors, "script under usr/share/doc escaped the path gate"


def test_forbidden_path_under_licenses_is_flagged() -> None:
    errors = content.check_paths(["usr/share/licenses/pkg/python3"])
    assert errors, "interpreter name under usr/share/licenses escaped the path gate"


def test_clean_doc_and_license_paths_pass() -> None:
    paths = ["usr/share/doc/pkg/copyright", "usr/share/licenses/pkg/LICENSE"]
    assert content.check_paths(paths) == []


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"ok {test.__name__}")
    print(f"{len(tests)} image content path tests passed")
