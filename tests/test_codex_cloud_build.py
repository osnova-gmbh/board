"""The cloud-client build may normalize upstream workspace versions, never external dependency pins."""
import importlib.util
import pathlib
import tempfile
import tomllib
import unittest

HERE = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("cloud_builder", HERE / "tools" / "build_codex_cloud_client.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


class LockedDependencies(unittest.TestCase):
    def prepare(self, folder, external_name="dependency"):
        folder = pathlib.Path(folder)
        (folder / "Cargo.toml").write_text('[workspace.package]\nversion = "0.177.4"\n', encoding="utf-8")
        text = f'''version = 4
[[package]]
name = "codex-exec"
version = "0.0.0"
[[package]]
name = "{external_name}"
version = "0.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "must-stay-exactly-the-same"
'''
        (folder / "Cargo.lock").write_text(text, encoding="utf-8")
        return folder

    def test_normalization_preserves_external_versions_sources_and_checksums(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = self.prepare(tmp)
            builder.normalize_workspace_versions(folder)
            text = (folder / "Cargo.lock").read_text(encoding="utf-8")
            packages = tomllib.loads(text)["package"]
            self.assertEqual(packages[0]["version"], "0.177.4")
            self.assertEqual((packages[1]["version"], packages[1]["checksum"]), ("0.0.0", "must-stay-exactly-the-same"))
            builder.normalize_workspace_versions(folder)
            self.assertEqual((folder / "Cargo.lock").read_text(encoding="utf-8"), text)

    def test_an_ambiguous_external_package_is_rejected_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = self.prepare(tmp, "codex-exec")
            before = (folder / "Cargo.lock").read_bytes()
            with self.assertRaisesRegex(ValueError, "external dependencies"):
                builder.normalize_workspace_versions(folder)
            self.assertEqual((folder / "Cargo.lock").read_bytes(), before)


class BuildFolders(unittest.TestCase):
    """ensure_installed runs for real on a temp root; only the network/Rust steps write small stand-in files."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.calls = 0
        self.fail = False
        names = ("rust_missing_reason", "source", "build")
        saved = [getattr(builder, n) for n in names]
        self.addCleanup(lambda: [setattr(builder, n, v) for n, v in zip(names, saved, strict=True)])
        builder.rust_missing_reason = lambda: ""

        def source(folder):
            self.calls += 1
            locked = folder / "src" / "locked.rs"
            locked.parent.mkdir()
            locked.write_text("x", encoding="utf-8")
            locked.chmod(0o444)
            return folder / "src"

        def build(project, target):
            if self.fail:
                raise RuntimeError("cargo failed")
            (target / "debug").mkdir(parents=True)
            exe = target / "debug" / builder.CLIENT_NAME
            exe.write_bytes(b"binary")
            return exe

        builder.source, builder.build = source, build

    def folders(self):
        scratch = self.root / ".scratch"
        return sorted(p.name for p in scratch.glob(builder.BUILD_PREFIX + "*")) if scratch.exists() else []

    def test_repeated_launches_leave_no_build_folder_and_reuse_the_install(self):
        (self.root / ".scratch" / "codex-cloud-build-not-ours").mkdir(parents=True)
        first = builder.ensure_installed(self.root)
        second = builder.ensure_installed(self.root)
        self.assertEqual((first["status"], second["status"]), ("installed", "already-installed"))
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.folders(), ["codex-cloud-build-not-ours"])

    def test_failed_build_is_cleaned_and_not_retried_every_launch(self):
        self.fail = True
        with self.assertRaises(RuntimeError):
            builder.ensure_installed(self.root)
        self.assertEqual(self.folders(), [])
        again = builder.ensure_installed(self.root)
        self.assertEqual(again["status"], "failed")
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.folders(), [])
        self.fail = False
        (self.root / ".cloud-clients" / builder.CLIENT_NAME).with_suffix(".failed").unlink()
        self.assertEqual(builder.ensure_installed(self.root)["status"], "installed")
        self.assertEqual(self.folders(), [])


if __name__ == "__main__":
    unittest.main()
