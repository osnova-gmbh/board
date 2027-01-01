"""Moved to board/security/drivers.py. This name stays the same module object, so no caller or patch breaks."""
import sys

from .security import drivers as _module

sys.modules[__name__] = _module
