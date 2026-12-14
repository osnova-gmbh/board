"""Compatibility import for :mod:`board.authority.peers`."""
import sys as _sys
from .authority import peers as _implementation
from .authority.peers import *  # noqa: F403
from .authority.peers import (
    _jobs as _jobs,
    _jobs_lock as _jobs_lock,
    _linux_mark as _linux_mark,
    _linux_parent as _linux_parent,
    _linux_tcp_owner as _linux_tcp_owner,
    _mark as _mark,
    _seen as _seen,
    _seen_lock as _seen_lock,
    _token as _token,
    _win_job_of as _win_job_of,
    _win_processes as _win_processes,
    _win_started as _win_started,
    _win_tcp_owner as _win_tcp_owner,
)

_sys.modules[__name__] = _implementation
