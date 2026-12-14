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


if __name__ == "__main__":
    unittest.main()
