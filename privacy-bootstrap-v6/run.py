"""Authenticate a complete portable manifest and contain every target before payload reads."""
import hashlib
from collections.abc import Mapping
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from types import MappingProxyType
from typing import Any, NamedTuple
import argparse
import importlib.abc
import importlib.util
import sys
from types import ModuleType


class VerifiedPackage(NamedTuple):
    records: list[dict[str, Any]]
    payloads: Mapping[str, bytes]


def require(value: object, code: str) -> None:
    if not value:
        raise ValueError(code)


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, child in pairs:
        require(key not in value, "MANIFEST_DUPLICATE_KEY")
        value[key] = child
    return value


def relative_name(value: Any) -> str:
    require(isinstance(value, str) and bool(value), "MANIFEST_PATH")
    require(not any(ord(char) < 32 for char in value), "MANIFEST_PATH")
    require("\\" not in value and ":" not in value and not PureWindowsPath(value).drive, "MANIFEST_PATH")
    require(not PurePosixPath(value).is_absolute(), "MANIFEST_PATH")
    parts = value.split("/")
    require(all(part not in ("", ".", "..") and not part.endswith((".", " ")) for part in parts), "MANIFEST_PATH")
    reserved = {"CON", "PRN", "AUX", "NUL", *("COM" + str(i) for i in range(1, 10)), *("LPT" + str(i) for i in range(1, 10))}
    require(all(part.split(".")[0].upper() not in reserved for part in parts), "MANIFEST_PATH")
    require(PurePosixPath(value).as_posix() == value, "MANIFEST_PATH")
    return value


def linked(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(getattr(metadata, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def package_root(root: Path) -> Path:
    require(not linked(root.lstat()) and root.is_dir(), "MANIFEST_ROOT")
    return root.resolve(strict=True)


def contained(root: Path, name: str) -> Path:
    name = relative_name(name)
    target = root
    for index, part in enumerate(name.split("/")):
        target = target / part
        try:
            metadata = target.lstat()
        except OSError:
            raise ValueError("MANIFEST_MISSING") from None
        require(not linked(metadata), "MANIFEST_LINK")
        require(stat.S_ISDIR(metadata.st_mode) if index < len(name.split("/")) - 1 else stat.S_ISREG(metadata.st_mode), "MANIFEST_FILE_TYPE")
        if stat.S_ISREG(metadata.st_mode):
            require(metadata.st_nlink == 1, "MANIFEST_HARDLINK")
    resolved = target.resolve(strict=True)
    require(resolved.is_relative_to(root), "MANIFEST_ESCAPE")
    return target


def read_contained(root: Path, name: str) -> bytes:
    target = contained(root, name)
    before = target.lstat()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(target, flags)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        require(stat.S_ISREG(opened.st_mode) and opened.st_nlink == before.st_nlink == 1 and
                (opened.st_dev, opened.st_ino) == (before.st_dev, before.st_ino), "MANIFEST_CHANGED")
        require(contained(root, name) == target, "MANIFEST_CHANGED")
        data = stream.read()
        after = target.lstat()
        require((opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_nlink) ==
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_nlink), "MANIFEST_CHANGED")
        return data


def inventory(root: Path) -> set[str]:
    files: set[str] = set()

    def visit(directory: Path) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                # Windows DirEntry.stat may report zero for st_nlink; fetch handle-backed metadata.
                metadata = path.lstat()
                require(not linked(metadata), "MANIFEST_LINK")
                if stat.S_ISDIR(metadata.st_mode):
                    visit(path)
                else:
                    require(stat.S_ISREG(metadata.st_mode), "MANIFEST_FILE_TYPE")
                    require(metadata.st_nlink == 1, "MANIFEST_HARDLINK")
                    files.add(path.relative_to(root).as_posix())
    visit(root)
    return files


def verified_package(root: Path, manifest_name: str, expected_sha256: str | None) -> VerifiedPackage:
    """Plan and contain the whole inventory before reading any listed payload."""
    require(isinstance(expected_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", expected_sha256), "MANIFEST_AUTH_REQUIRED")
    root = package_root(root)
    manifest_name = relative_name(manifest_name)
    data = read_contained(root, manifest_name)
    require(hashlib.sha256(data).hexdigest() == expected_sha256, "MANIFEST_AUTH")
    records = json.loads(data, object_pairs_hook=unique_keys)
    require(isinstance(records, list), "MANIFEST_FORMAT")
    names: set[str] = set()
    folded: set[str] = set()
    targets: set[Path] = set()
    for row in records:
        require(isinstance(row, dict) and set(row) == {"path", "bytes", "sha256"}, "MANIFEST_FORMAT")
        name = relative_name(row["path"])
        require(name.casefold() != manifest_name.casefold() and name.casefold() not in folded, "MANIFEST_DUPLICATE")
        require(isinstance(row["bytes"], int) and not isinstance(row["bytes"], bool) and row["bytes"] >= 0, "MANIFEST_FORMAT")
        require(isinstance(row["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", row["sha256"]), "MANIFEST_FORMAT")
        target = contained(root, name)
        require(target not in targets, "MANIFEST_DUPLICATE")
        names.add(name)
        folded.add(name.casefold())
        targets.add(target)
    require(inventory(root) == names | {manifest_name}, "MANIFEST_UNLISTED_OR_MISSING")
    payloads = {manifest_name: data}
    for row in records:
        payload = read_contained(root, row["path"])
        require(len(payload) == row["bytes"] and hashlib.sha256(payload).hexdigest() == row["sha256"], "MANIFEST_PAYLOAD_HASH")
        payloads[row["path"]] = payload
    return VerifiedPackage(records, MappingProxyType(payloads))


def validate_manifest(root: Path, manifest_name: str, expected_sha256: str | None) -> list[dict[str, Any]]:
    return verified_package(root, manifest_name, expected_sha256).records


class SnapshotLoader(importlib.abc.InspectLoader):
    """The stdlib executes code compiled solely from an immutable authenticated payload."""

    def __init__(self, source: bytes, filename: str):
        self.source = source
        self.filename = filename

    def get_source(self, fullname: str) -> str:
        return self.source.decode("utf-8")

    def get_code(self, fullname: str) -> Any:
        return compile(self.source, self.filename, "exec")


class AuthenticatedModules:
    """Authenticate every payload before executing any module; execute retained bytes once."""

    NAMES = frozenset({"privacy_paths", "protocol_trial", "manifest_checks", "finalize_evidence", "validate_evidence"})

    def __init__(self, root: Path, digest: str):
        self.root = root
        self.snapshot = verified_package(root, "manifest.privacy-v6.json", digest)
        require(all(name + ".py" in self.snapshot.payloads for name in self.NAMES), "MODULE_MISSING")
        self.modules: dict[str, ModuleType] = {}

    def load(self, name: str) -> ModuleType:
        require(name in self.NAMES, "MODULE_NOT_ALLOWED")
        if name in self.modules:
            return self.modules[name]
        identity = "authenticated_privacy_v6_" + str(id(self)) + "_" + name
        filename = str(self.root / (name + ".py"))
        loader = SnapshotLoader(self.snapshot.payloads[name + ".py"], filename)
        spec = importlib.util.spec_from_loader(identity, loader, origin=filename)
        if spec is None:
            raise RuntimeError("MODULE_SPEC")
        module = importlib.util.module_from_spec(spec)
        module.__file__ = filename
        module.__dict__["__verified_peer__"] = self.load
        module.__dict__["__verified_payloads__"] = self.snapshot.payloads
        self.modules[name] = module
        sys.modules[identity] = module
        try:
            loader.exec_module(module)
        except BaseException:
            self.modules.pop(name, None)
            sys.modules.pop(identity, None)
            raise
        return module


def main() -> None:
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description="Authenticate and run only passive privacy-v6 helpers")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--retained-data", type=Path)
    parser.add_argument("--data-manifest")
    parser.add_argument("--data-sha256")
    args = parser.parse_args()
    if any((args.retained_data, args.data_manifest, args.data_sha256)) and not all((args.retained_data, args.data_manifest, args.data_sha256)):
        parser.error("retained data needs its root, manifest name and trusted digest together")
    registry = AuthenticatedModules(Path(__file__).resolve().parent.parent / "privacy-v6", args.expected_sha256)
    validator = registry.load("validate_evidence")
    validator.scan_snapshot(registry.snapshot)
    if args.retained_data:
        validator.main(args.retained_data, args.data_manifest, expected_sha256=args.data_sha256)
    print("PASS: authenticated passive privacy-v6 snapshot; files=" + str(len(registry.snapshot.payloads)))


if __name__ == "__main__":
    main()
