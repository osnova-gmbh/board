"""Compatibility shim: moved to :mod:`board.plugins.builtin.morning_report` (same module object, aliased in ``sys.modules``)."""
from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("board.plugins.builtin.morning_report")
