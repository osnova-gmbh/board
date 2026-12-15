"""Keep bare pytest tests independent of browser dependencies."""
from pathlib import Path


def pytest_ignore_collect(collection_path, config):
    if collection_path.name == "test_ui_e2e.py":
        folder = collection_path.parent
        return not any(Path(arg.split("::")[0]).resolve().is_relative_to(folder) for arg in config.args)
