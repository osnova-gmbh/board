"""Compatibility import for :mod:`board.authority.grants`."""
import sys as _sys
from .authority import grants as _implementation
from .authority.grants import *  # noqa: F403
from .authority.grants import (
    _flat as _flat,
    _gave_once as _gave_once,
    _give as _give,
    _held_back as _held_back,
    _key as _key,
    _mark as _mark,
    _mine as _mine,
    _only_a_look as _only_a_look,
    _puts_off as _puts_off,
    _said_in as _said_in,
    _says_yes as _says_yes,
    _spent as _spent,
    _step as _step,
    _taken_on as _taken_on,
    _their_button as _their_button,
    _tidy as _tidy,
    _user as _user,
)

_sys.modules[__name__] = _implementation
