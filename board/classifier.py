"""Compatibility import for :mod:`board.authority.classifier`."""
import sys as _sys
from .authority import classifier as _implementation
from .authority.classifier import *  # noqa: F403
from .authority.classifier import (
    _blocks as _blocks,
    _board_says as _board_says,
    _step as _step,
    _text as _text,
)

_sys.modules[__name__] = _implementation
