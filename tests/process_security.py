"""Native security context for a disposable Board's process-inspection fault test."""
import os
import sys
from contextlib import contextmanager


def disable_debug_privilege():
    """Use a normal inspector token: SeDebugPrivilege bypasses a target process DACL.

    This changes only the calling disposable process, never the pytest parent or
    user account. Return actual token observations; no process-query API is replaced.
    """
    if sys.platform != 'win32':
        return {'platform': sys.platform}
    import ctypes
    from ctypes import wintypes

    class Luid(ctypes.Structure):
        _fields_ = [('low', wintypes.DWORD), ('high', wintypes.LONG)]

    class Entry(ctypes.Structure):
        _fields_ = [('luid', Luid), ('attributes', wintypes.DWORD)]

    class Privileges(ctypes.Structure):
        _fields_ = [('count', wintypes.DWORD), ('entries', Entry * 1)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.POINTER(Luid)]
    advapi.AdjustTokenPrivileges.argtypes = [wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(Privileges),
                                            wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x28, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        wanted = Luid()
        if not advapi.LookupPrivilegeValueW(None, 'SeDebugPrivilege', ctypes.byref(wanted)):
            raise ctypes.WinError(ctypes.get_last_error())

        def attributes():
            size = wintypes.DWORD()
            advapi.GetTokenInformation(token, 3, None, 0, ctypes.byref(size))
            if not size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            data = ctypes.create_string_buffer(size.value)
            if not advapi.GetTokenInformation(token, 3, data, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            count = wintypes.DWORD.from_buffer(data).value
            entries = (Entry * count).from_buffer(data, ctypes.sizeof(wintypes.DWORD))
            return next((entry.attributes for entry in entries if entry.luid.low == wanted.low
                         and entry.luid.high == wanted.high), None)

        before = attributes()
        change = Privileges(1, (Entry * 1)(Entry(wanted, 0)))
        ctypes.set_last_error(0)
        if not advapi.AdjustTokenPrivileges(token, False, ctypes.byref(change), 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        error = ctypes.get_last_error()
        if error not in (0, 1300):  # absent from an already unprivileged token
            raise ctypes.WinError(error)
        after = attributes()
        if after is not None and after & 2:
            raise RuntimeError('SeDebugPrivilege remained enabled')
        return {'platform': sys.platform, 'debug_present': before is not None,
                'debug_was_enabled': bool((before or 0) & 2), 'debug_enabled': False}
    finally:
        kernel.CloseHandle(token)


@contextmanager
def suspended_process(pid):
    """Suspend one owned disposable server, always resuming it before cleanup."""
    if pid <= 0 or pid == os.getpid():
        raise ValueError('only a disposable child may be suspended')
    if sys.platform != 'win32':
        import signal
        os.kill(pid, signal.SIGSTOP)
        try:
            yield
        finally:
            os.kill(pid, signal.SIGCONT)
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    native = ctypes.WinDLL('ntdll')
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    native.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    native.NtSuspendProcess.restype = wintypes.LONG
    native.NtResumeProcess.argtypes = [wintypes.HANDLE]
    native.NtResumeProcess.restype = wintypes.LONG
    handle = kernel.OpenProcess(0x800, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        status = native.NtSuspendProcess(handle)
        if status < 0:
            raise OSError('NtSuspendProcess failed', status)
        try:
            yield
        finally:
            status = native.NtResumeProcess(handle)
            if status < 0:
                raise OSError('NtResumeProcess failed', status)
    finally:
        kernel.CloseHandle(handle)


def reap_fixture_children():
    """Kill and reap actual children of this disposable Linux subreaper only."""
    if not sys.platform.startswith('linux'):
        return
    import signal
    import time
    from pathlib import Path

    def children():
        result = []
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
                if int(fields[1]) == os.getpid():
                    result.append(int(entry.name))
            except (OSError, ValueError, IndexError):
                pass
        return result

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        owned = children()
        if not owned:
            return
        for pid in owned:
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
        time.sleep(.02)
    assert not children(), 'fixture children survived native cleanup'
