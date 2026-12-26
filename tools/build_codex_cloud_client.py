"""Build a separate subscription-cloud client; never edit the installed local Codex or its requirements.

OpenAI 0.177.4 treats the disabled desktop updater as an unsupported cloud execution requirement. The reviewed
patch exempts only that false flag from the cloud compatibility check, retaining it for client policy comparison.
Every other execution requirement still fails closed. Source and dependencies are pinned and Rust tests run first.
"""
import argparse
import hashlib
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.request
import zipfile
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMMIT = "50c90d2e9294930c2a5ee77eb106498f1e2a096e"
SHA256 = "70a5c8cafb195a6d124a9400cf222f1e423ae127d0ef86df21ad08eb834aee5d"
TOOLCHAIN = "1.99.1"
CLIENT_NAME = "codex-exec.exe" if os.name == "nt" else "codex-exec"
PATCHES = ("codex-cloud-updater-policy.patch", "codex-cloud-observe.patch")
BUILD_PREFIX = "codex-cloud-build-"
RETRY_AFTER = 6 * 3600  # seconds a failed build for the same inputs is not retried


def remove_tree(folder: pathlib.Path) -> None:
    """Remove a build folder we created, clearing read-only bits (git/cargo files on Windows) so it really goes."""
    def writable(func: Any, path: str, _info: Any) -> None:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(path)
    if sys.version_info >= (3, 12):
        shutil.rmtree(folder, onexc=writable)
    else:
        shutil.rmtree(folder, onerror=writable)


def normalize_workspace_versions(project: pathlib.Path) -> None:
    """The release archive bumps Cargo.toml to 0.177.4 but leaves workspace lock entries at 0.0.0."""
    lock = project / "Cargo.lock"
    before = lock.read_text(encoding="utf-8")
    packages = tomllib.loads(before)["package"]
    names = {p["name"] for p in packages if p["version"] == "0.0.0" and "source" not in p}
    version = tomllib.loads((project / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]["package"]["version"]

    def replace(match: re.Match[str]) -> str:
        return f'name = "{match[1]}"\nversion = "{version}"' if match[1] in names else match[0]

    after = re.sub(r'(?m)^name = "([^"]+)"\nversion = "0\.0\.0"$', replace, before)
    resolved = tomllib.loads(after)["package"]
    if [p for p in packages if "source" in p] != [p for p in resolved if "source" in p]:
        raise ValueError("refusing to alter locked external dependencies")
    lock.write_text(after, encoding="utf-8", newline="\n")


def source(folder: pathlib.Path) -> pathlib.Path:
    archive = folder / "source.zip"
    urllib.request.urlretrieve(f"https://codeload.github.com/openai/codex/zip/{COMMIT}", archive)  # pinned archive digest
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise ValueError("OpenAI source checksum differs; refusing to build")
    with zipfile.ZipFile(archive) as bundle:
        for item in bundle.infolist():
            target = (folder / item.filename).resolve()
            if not target.is_relative_to(folder.resolve()):
                raise ValueError("unsafe source archive path")
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(bundle.read(item))
    project = folder / ("codex-" + COMMIT)
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(folder.resolve())}
    for name in PATCHES:
        patch = ROOT / "patches" / name
        subprocess.run(["git", "apply", "--check", str(patch)], cwd=project, env=env, check=True)
        subprocess.run(["git", "apply", str(patch)], cwd=project, env=env, check=True)
    rust = project / "codex-rs"
    normalize_workspace_versions(rust)
    return rust


def build(project: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    subprocess.run(["rustup", "toolchain", "install", TOOLCHAIN, "--profile", "minimal", "--no-self-update"], check=True)
    env = {**os.environ, "CARGO_TARGET_DIR": str(target.resolve()), "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_INCREMENTAL": "0"}
    base = ["cargo", "+" + TOOLCHAIN]
    subprocess.run([*base, "build", "--locked", "-p", "codex-exec", "--bin", "codex-exec", "-j", "2"],
                   cwd=project, env=env, check=True)
    subprocess.run([*base, "test", "--locked", "-p", "codex-app-server-client", "--lib", "board_cloud_updater_tests", "-j", "2"],
                   cwd=project, env=env, check=True)
    return target / "debug" / ("codex-exec.exe" if os.name == "nt" else "codex-exec")


def rust_missing_reason() -> str:
    """Return a clear message when Rust build tools are unavailable, else ''."""
    missing = [tool for tool in ("rustup", "cargo") if not shutil.which(tool)]
    if not missing:
        return ""
    return (
        f"Rust toolchain ({', '.join(missing)}) was not found on PATH; install Rust (rustup) and run "
        "'python tools/build_codex_cloud_client.py --if-missing', or set BOARD_CODEX_CLOUD / codex_cloud_executable."
    )


def expected_stamp() -> str:
    """Pin stamp across upstream commit, archive digest, and local compatibility patches."""
    h = hashlib.sha256()
    h.update(f"{COMMIT}:{SHA256}:{TOOLCHAIN}".encode())
    for name in PATCHES:
        patch = ROOT / "patches" / name
        h.update(name.encode("utf-8"))
        if patch.is_file():
            h.update(patch.read_bytes())
    return h.hexdigest()


def binary_digest(binary: pathlib.Path) -> str:
    with binary.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_installed(root: pathlib.Path = ROOT) -> bool:
    """Reuse only a regular client matching both build inputs and recorded content."""
    destination = root.resolve() / ".cloud-clients" / CLIENT_NAME
    stamp = destination.with_suffix(".stamp")
    try:
        if any(path.is_symlink() or not path.is_file() for path in (destination, stamp)):
            return False
        inputs, _, digest = stamp.read_bytes().strip().partition(b" ")
        return inputs == expected_stamp().encode() and digest == binary_digest(destination).encode()
    except OSError:
        return False


def ensure_installed(
    root: pathlib.Path = ROOT,
    *,
    work: pathlib.Path | None = None,
    if_missing: bool = True,
    allow_missing_rust: bool = True,
) -> dict[str, Any]:
    """Install .cloud-clients/codex-exec into `root`, skipping or returning cleanly when already present or Rust is absent."""
    target_root = root.resolve()
    destination = target_root / ".cloud-clients" / CLIENT_NAME
    if destination.is_symlink():
        raise ValueError("refusing a linked cloud-client destination")
    if if_missing and is_installed(target_root):
        return {"ok": True, "status": "already-installed", "path": str(destination)}
    why = rust_missing_reason()
    if why:
        if allow_missing_rust:
            return {"ok": False, "status": "rust-missing", "reason": why, "path": str(destination)}
        raise RuntimeError(why)
    failed = destination.with_suffix(".failed")
    stamp = expected_stamp()
    if if_missing and work is None and failed.is_file():
        recorded, _, when = failed.read_text(encoding="utf-8", errors="replace").strip().partition(" ")
        if recorded == stamp and when.isdigit() and time.time() - int(when) < RETRY_AFTER:
            return {"ok": False, "status": "failed", "path": str(destination),
                    "reason": f"previous build of these inputs failed; not retrying before {RETRY_AFTER // 3600}h (delete {failed.name} to force)"}
    scratch = target_root / ".scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    cleanup_work = work is None
    if work is not None:
        folder = work.resolve()
        folder.mkdir(parents=True, exist_ok=False)
    else:
        folder = pathlib.Path(tempfile.mkdtemp(prefix=BUILD_PREFIX, dir=scratch))
    try:
        project = source(folder)
        binary = build(project, folder / "target")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".installing")
        shutil.copy2(binary, temporary)
        digest = binary_digest(temporary)
        temporary.replace(destination)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as record:
            record.write(f"{stamp} {digest}\n".encode())
        pathlib.Path(record.name).replace(destination.with_suffix(".stamp"))
        failed.unlink(missing_ok=True)
        return {"ok": True, "status": "installed", "path": str(destination)}
    except BaseException as exc:
        if cleanup_work and not isinstance(exc, KeyboardInterrupt):
            try:
                failed.parent.mkdir(parents=True, exist_ok=True)
                failed.write_text(f"{stamp} {int(time.time())}\n", encoding="utf-8")
            except OSError:
                pass
        raise
    finally:
        if cleanup_work:
            remove_tree(folder)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=pathlib.Path, help="New build directory; defaults to a fresh folder under .scratch")
    parser.add_argument("--dest-root", type=pathlib.Path, default=ROOT, help="Target Board root holding .cloud-clients")
    parser.add_argument("--if-missing", action="store_true", help="Skip building when a current codex-exec is already installed")
    parser.add_argument("--allow-missing-rust", action="store_true", help="Exit 0 with a notice when rustup/cargo is absent")
    parser.add_argument("--check", action="store_true", help="Report installation/toolchain readiness without building")
    args = parser.parse_args()
    if args.check:
        if is_installed(args.dest_root):
            print(f"Cloud-only client already installed: {args.dest_root.resolve() / '.cloud-clients' / CLIENT_NAME}")
            return
        why = rust_missing_reason()
        if why:
            print(why)
            if not args.allow_missing_rust:
                raise SystemExit(2)
            return
        print(f"Ready to build cloud-only client into: {args.dest_root.resolve() / '.cloud-clients' / CLIENT_NAME}")
        return
    try:
        res = ensure_installed(
            args.dest_root,
            work=args.work,
            if_missing=args.if_missing,
            allow_missing_rust=args.allow_missing_rust,
        )
    except Exception as exc:
        print(f"Failed to build cloud-only client: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if res["status"] == "already-installed":
        print(f"Cloud-only client already installed: {res['path']}")
        return
    if res["status"] == "rust-missing":
        print(res["reason"])
        return
    if not res["ok"]:
        print(f"Failed to build cloud-only client: {res['reason']}", file=sys.stderr)
        raise SystemExit(1)
    print(f"Installed cloud-only client: {res['path']}")
    print("The local Codex executable and machine requirements file were not changed.")


if __name__ == "__main__":
    main()
