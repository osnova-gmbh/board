"""Moved to board/security/actor.py. This name stays the same module object, so no caller or patch breaks."""
import sys

from .security import actor as _module

sys.modules[__name__] = _module
