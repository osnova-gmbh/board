"""Final Windows teardown for the real restart fixture; scenario stops remain abrupt."""
import time

from browser_fixture import _WindowsBrowserJob


class RestartJob(_WindowsBrowserJob):
    """Reuse suspended launch and identity-checked job handles, without browser shutdown.

    The fixture retains this private job across server crashes/restarts. Only its
    launches are assigned, before they can spawn; nested runner jobs cannot escape.
    No PID, process name, saved state or directory scan authorizes termination.
    """

    def drain(self, retained=(), timeout=10):
        deadline = time.monotonic() + timeout
        handles = list(retained)
        try:
            handles.extend(self.process_handles())
            self.check(self.api.TerminateJobObject(self.handle, 1))
            while handles:
                for handle in handles:
                    result = self.api.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000)))
                    if result == 0xFFFFFFFF:
                        self.check(False)
                    if result != 0:
                        raise TimeoutError("restart fixture process did not finish releasing its handles")
                for handle in handles:
                    self.check(self.api.CloseHandle(handle))
                handles = []
                # Include descendants born between the first snapshot and termination.
                handles = self.process_handles()
                if handles and time.monotonic() >= deadline:
                    raise TimeoutError("restart fixture job still has processes after termination")
        finally:
            for handle in handles:
                self.api.CloseHandle(handle)
