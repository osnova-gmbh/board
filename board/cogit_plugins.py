"""Compatibility shim: the cogit.plugins bridge moved to :mod:`board.plugins.cogit`.

``board.cogit_plugins`` is the very same module object as ``board.plugins.cogit`` (aliased in ``sys.modules``), so code
and tests that patch ``cogit_plugins.<name>`` keep patching the live bridge.
"""
from __future__ import annotations

import importlib
import sys

sys.modules[__name__] = importlib.import_module("board.plugins.cogit")
