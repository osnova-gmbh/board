"""Actual symbolic-link containment probes for the passive privacy-v6 bootstrap."""
import importlib.util
import os
from pathlib import Path
import tempfile
from typing import Any

import pytest

BOOTSTRAP = Path(__file__).resolve().parent.parent / "privacy-bootstrap-v6" / "run.py"
REJECTIONS = (ValueError, AssertionError, RuntimeError, ImportError)


def load_bootstrap() -> Any:
    spec = importlib.util.spec_from_file_location("privacy_bootstrap_v6_symlink_probe", BOOTSTRAP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_symlink_file_and_directory_escapes_are_rejected_and_the_canary_is_untouched() -> None:
    boot = load_bootstrap()
    with tempfile.TemporaryDirectory() as directory:
        # Match the bootstrap caller contract: Windows TEMP may use a short-name alias,
        # while contained() resolves each target before comparing it with the package root.
        base = Path(directory).resolve(strict=True)
        safe = base / "safe"
        safe.mkdir()
        (safe / "ok.txt").write_bytes(b"ordinary\n")
        boot.contained(safe, "ok.txt")
        assert len(boot.inventory(safe)) == 1
        linkroot = base / "links"
        linkroot.mkdir()
        outside = base / "outside"
        outside.mkdir()
        canary = outside / "canary.txt"
        canary.write_bytes(b"untouched canary\n")
        try:
            os.symlink(canary, linkroot / "symlink-file")
            os.symlink(outside, linkroot / "symlink-dir", target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip("this Windows account cannot create symbolic links (error 1314); the Ubuntu shards run this probe")
            raise
        with pytest.raises(REJECTIONS):
            boot.contained(linkroot, "symlink-file")
        with pytest.raises(REJECTIONS):
            boot.contained(linkroot, "symlink-dir/canary.txt")
        with pytest.raises(REJECTIONS):
            boot.inventory(linkroot)
        assert canary.read_bytes() == b"untouched canary\n"
