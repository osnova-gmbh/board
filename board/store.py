"""Compatibility import for :mod:`board.core.store`."""
from typing import TYPE_CHECKING as _TYPE_CHECKING
from .core.compat import alias as _alias

if _TYPE_CHECKING:
    from .core.store import *  # noqa: F403
    from .core.store import (
        _after_place as _after_place,
        _alive as _alive,
        _dec_lock as _dec_lock,
        _dirty as _dirty,
        _dump_chunked as _dump_chunked,
        _file_size as _file_size,
        _first_month as _first_month,
        _index as _index,
        _index_for as _index_for,
        _known as _known,
        _live as _live,
        _load_index as _load_index,
        _month as _month,
        _month_of as _month_of,
        _place as _place,
        _ready as _ready,
        _retry as _retry,
        _retry_save as _retry_save,
        _save_soon_now as _save_soon_now,
        _size as _size,
        _snapshot as _snapshot,
        _soon as _soon,
        _soon_lock as _soon_lock,
        _start_lock as _start_lock,
        _write_lock as _write_lock,
        _writer as _writer,
        _writer_loop as _writer_loop,
    )

_alias(__name__, "board.core.store")
