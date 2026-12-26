import hashlib
"""The cloud-client build may normalize upstream workspace versions, never external dependency pins."""
import importlib.util
import pathlib
import subprocess
import sys
import textwrap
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

    def test_missing_or_inputs_only_stamp_requires_rebuild(self):
        client = pathlib.Path(builder.ensure_installed(self.root)["path"])
        stamp = client.with_suffix(".stamp")
        stamp.unlink()
        self.assertFalse(builder.is_installed(self.root))
        stamp.write_bytes(builder.expected_stamp().encode())
        self.assertFalse(builder.is_installed(self.root))
        self.assertEqual(builder.ensure_installed(self.root)["status"], "installed")

    def test_same_size_replacement_requires_rebuild(self):
        client = pathlib.Path(builder.ensure_installed(self.root)["path"])
        client.write_bytes(b"edited")
        self.assertFalse(builder.is_installed(self.root))
        self.assertEqual(builder.ensure_installed(self.root)["status"], "installed")
        self.assertEqual(client.read_bytes(), b"binary")
        self.assertTrue(builder.is_installed(self.root))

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


class BuildCommand(unittest.TestCase):
    """Run main in a real process with tiny source/Rust fixtures instead of downloading and compiling Codex."""

    def run_command(self, root, *, fail=False, work=None):
        script = textwrap.dedent("""
            import importlib.util
            import pathlib
            import subprocess
            import sys
            spec = importlib.util.spec_from_file_location("builder", sys.argv.pop(1))
            builder = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(builder)
            fail = sys.argv.pop(1) == "fail"

            def source(folder):
                locked = folder / "locked.rs"
                locked.write_text("source fixture", encoding="utf-8")
                locked.chmod(0o444)
                return folder

            def build(project, target):
                subprocess.run([sys.executable, "-I", "-c", "import sys; sys.exit(23 if " + str(fail) + " else 0)"], check=True)
                target.mkdir()
                binary = target / builder.CLIENT_NAME
                binary.write_bytes(b"fixture binary")
                return binary

            builder.rust_missing_reason = lambda: ""
            builder.source = source
            builder.build = build
            builder.main()
        """)
        args = [sys.executable, "-I", "-c", script, str(HERE / "tools" / "build_codex_cloud_client.py"),
                "fail" if fail else "success", "--dest-root", str(root), "--if-missing"]
        if work is not None:
            args += ["--work", str(work)]
        return subprocess.run(args, capture_output=True, text=True, timeout=30)

    def assert_no_success_report(self, result):
        self.assertNotIn("Installed cloud-only client:", result.stdout)
        self.assertNotIn("already installed:", result.stdout)
        self.assertNotIn("were not changed", result.stdout)

    def test_failed_process_and_cached_failure_exit_nonzero_and_clean_only_owned_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            foreign = root / ".scratch" / "codex-cloud-build-foreign"
            foreign.mkdir(parents=True)
            (foreign / "keep").write_bytes(b"keep")
            first = self.run_command(root, fail=True)
            self.assertEqual(first.returncode, 1, first.stderr)
            self.assertIn("exit status 23", first.stderr)
            self.assert_no_success_report(first)
            self.assertEqual(list((root / ".scratch").iterdir()), [foreign])
            destination = root / ".cloud-clients" / builder.CLIENT_NAME
            marker = destination.with_suffix(".failed")
            recorded = marker.read_bytes()
            self.assertFalse(destination.exists())
            second = self.run_command(root)
            self.assertEqual(second.returncode, 1, second.stdout + second.stderr)
            self.assertIn("previous build of these inputs failed", second.stderr)
            self.assert_no_success_report(second)
            self.assertEqual(marker.read_bytes(), recorded)
            self.assertFalse(destination.exists())
            self.assertEqual(list((root / ".scratch").iterdir()), [foreign])
            self.assertEqual((foreign / "keep").read_bytes(), b"keep")

    def test_success_installs_then_reuses_client_with_zero_exit_and_no_build_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            first = self.run_command(root)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("Installed cloud-only client:", first.stdout)
            self.assertEqual(first.stderr, "")
            destination = root / ".cloud-clients" / builder.CLIENT_NAME
            self.assertEqual(destination.read_bytes(), b"fixture binary")
            self.assertEqual(destination.with_suffix(".stamp").read_text().strip(), f"{builder.expected_stamp()} {hashlib.sha256(destination.read_bytes()).hexdigest()}")
            second = self.run_command(root, fail=True)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn("already installed:", second.stdout)
            self.assertEqual(second.stderr, "")
            self.assertEqual(list((root / ".scratch").iterdir()), [])
            self.assertFalse(destination.with_suffix(".failed").exists())

    def test_explicit_work_folder_survives_failed_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            work = root / "retained-work"
            result = self.run_command(root, fail=True, work=work)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assert_no_success_report(result)
            self.assertEqual((work / "locked.rs").read_text(), "source fixture")
            # Restore fixture permissions so TemporaryDirectory also cleans up on Windows.
            (work / "locked.rs").chmod(0o666)
            self.assertFalse((root / ".cloud-clients" / builder.CLIENT_NAME).with_suffix(".failed").exists())


if __name__ == "__main__":
    unittest.main()
