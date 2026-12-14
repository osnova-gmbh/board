"""Compatibility entry point for gates/policy_hook.py."""
import pathlib as _pathlib

_source = _pathlib.Path(__file__).resolve().parent / "gates" / "policy_hook.py"
__file__ = str(_source)
exec(compile(_source.read_bytes(), __file__, "exec"), globals())  # noqa: S102 - retain script globals and isolated execution
