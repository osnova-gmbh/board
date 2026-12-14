"""Keep legacy and packaged imports identical while circular imports initialize."""
import importlib
import importlib.util
import pathlib
import sys


def alias(legacy: str, canonical: str) -> None:
    module = sys.modules.get(canonical)
    if module is None:
        package_name, _, leaf = canonical.rpartition(".")
        package = importlib.import_module(package_name)
        if not package.__file__:
            raise ImportError(f"{package_name} has no package folder")
        source = pathlib.Path(package.__file__).with_name(leaf + ".py")
        spec = importlib.util.spec_from_file_location(canonical, source)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {canonical}")
        module = sys.modules[legacy]
        module.__name__ = canonical
        module.__file__ = str(source)
        module.__package__ = package_name
        module.__spec__ = spec
        module.__loader__ = spec.loader
        module.__dict__["__cached__"] = spec.cached
        sys.modules[canonical] = module
        setattr(package, leaf, module)
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(canonical, None)
            if getattr(package, leaf, None) is module:
                delattr(package, leaf)
            raise
    sys.modules[legacy] = module
