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
import subprocess
import tempfile
import tomllib
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMMIT = "50c90d2e9294930c2a5ee77eb106498f1e2a096e"
SHA256 = "70a5c8cafb195a6d124a9400cf222f1e423ae127d0ef86df21ad08eb834aee5d"
TOOLCHAIN = "1.99.1"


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
    url = f"https://codeload.github.com/openai/codex/zip/{COMMIT}"
    urllib.request.urlretrieve(url, archive)  # fixed HTTPS origin and pinned archive digest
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
    for name in ("codex-cloud-updater-policy.patch", "codex-cloud-observe.patch"):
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=pathlib.Path, help="New build directory; defaults to a fresh folder under .scratch")
    args = parser.parse_args()
    scratch = ROOT / ".scratch"
    scratch.mkdir(exist_ok=True)
    if args.work:
        folder = args.work.resolve()
        folder.mkdir(parents=True, exist_ok=False)
    else:
        folder = pathlib.Path(tempfile.mkdtemp(prefix="codex-cloud-build-", dir=scratch))
    project = source(folder)
    binary = build(project, folder / "target")
    destination = ROOT / ".cloud-clients" / binary.name
    destination.parent.mkdir(exist_ok=True)
    if destination.is_symlink():
        raise ValueError("refusing a linked cloud-client destination")
    temporary = destination.with_suffix(".installing")
    shutil.copy2(binary, temporary)
    temporary.replace(destination)
    print(f"Installed cloud-only client: {destination}")
    print("The local Codex executable and machine requirements file were not changed.")


if __name__ == "__main__":
    main()
