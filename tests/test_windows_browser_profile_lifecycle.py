"""Real Windows browser trees release disposable profiles before render returns or raises."""
import contextlib
import json
import os
import pathlib
import queue
import subprocess
import sys
import tempfile
from unittest import mock

import pytest

import browser_fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only: native process jobs and profile file sharing")
BROWSERS = [path for path in (
    pathlib.Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    pathlib.Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
) if path.is_file()]


@pytest.fixture(params=BROWSERS or [None], ids=lambda path: path.stem if path else "missing-browser")
def browser(request):
    assert request.param is not None, "Install Chrome or Edge to run native Windows lifecycle checks"
    return str(request.param)


def args(browser, profile):
    return [browser, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={profile}"]


@contextlib.contextmanager
def observed_cleanup(*, profiles=None):
    """Keep real process handles across termination; PID absence alone could mean reuse."""
    original = browser_fixture._WindowsBrowserJob.stop
    original_start = browser_fixture._WindowsBrowserJob.start
    counts = []
    launched = []

    def start(job, browser):
        launched.append(browser)
        original_start(job, browser)

    def stop(job, profile, *args, **kwargs):
        if profiles is not None:
            profiles.append(profile)
        assert (profile / "Local State").is_file(), "browser must create a real on-disk profile"
        handles = job.process_handles()
        counts.append(len(handles))
        try:
            original(job, profile, *args, **kwargs)
            assert all(job.api.WaitForSingleObject(handle, 0) == 0 for handle in handles)
            assert job.process_handles() == [], "no owned process may remain"
            assert job.profile_released(profile), "profile must allow exclusive file access"
            assert kwargs["browser"].poll() == 0, "real browsers must complete normal shutdown before forced fallback"
        finally:
            for handle in handles:
                job.api.CloseHandle(handle)

    with (mock.patch.object(browser_fixture._WindowsBrowserJob, "start", start),
          mock.patch.object(browser_fixture._WindowsBrowserJob, "stop", stop)):
        yield counts
    assert counts and all(count > 1 for count in counts), "exercise actual browser child processes"
    assert all(browser.returncode is not None and browser._handle.closed for browser in launched)


def test_repeated_success_releases_profile_and_processes(browser):
    with observed_cleanup() as counts:
        for _ in range(3):
            with tempfile.TemporaryDirectory(prefix="board-browser-lifecycle-") as directory:
                page = pathlib.Path(directory) / "page.html"
                page.write_text('<html><title>W123</title><body>real measurement</body></html>', encoding="utf-8")
                launch = args(browser, page.parent / "profile")
                result = browser_fixture.render(page, launch)
                assert result.args == launch
                assert result.returncode == 0 and result.stderr == ""
                assert "<title>W123</title>" in result.stdout
            assert not pathlib.Path(directory).exists()
    assert len(counts) == 3


def test_timeout_cleans_each_retry_before_profile_removal(browser):
    ready = []

    @contextlib.contextmanager
    def no_measurement(page, *, report):
        with REAL_SERVE(page, report=report) as (url, result):
            get = result.get

            def wait_for_measurement(*args, **kwargs):
                assert get(*args, **kwargs) == "page loaded"
                ready.append(url)
                raise queue.Empty

            with mock.patch.object(result, "get", wait_for_measurement):
                yield url, result

    with observed_cleanup() as counts:
        with tempfile.TemporaryDirectory(prefix="board-browser-timeout-") as directory:
            page = pathlib.Path(directory) / "page.html"
            page.write_text('<html><title>never reports</title><script>fetch("result", '
                            '{method:"POST",body:"page loaded"})</script></html>', encoding="utf-8")
            with mock.patch.object(browser_fixture, "serve", no_measurement), pytest.raises(queue.Empty):
                browser_fixture.render(page, args(browser, page.parent / "profile"), timeout=10)
        assert not pathlib.Path(directory).exists()
    assert len(counts) == 2
    assert len(ready) == 2, "both actual loopback pages must load before their measurement times out"


@contextlib.contextmanager
def failed_measurement(page, *, report):
    # Inject a consumer exception only after the actual HTTP result arrived.
    with REAL_SERVE(page, report=report) as (url, result):
        get = result.get

        def fail(*args, **kwargs):
            get(*args, **kwargs)
            raise RuntimeError("measurement consumer failed")

        with mock.patch.object(result, "get", fail):
            yield url, result


REAL_SERVE = browser_fixture.serve


@pytest.mark.parametrize("cleanup_failure", [False, True], ids=["exception", "exception-and-cleanup-error"])
def test_exception_releases_profile_and_preserves_diagnostics(browser, cleanup_failure):
    with tempfile.TemporaryDirectory(prefix="board-browser-exception-") as directory:
        page = pathlib.Path(directory) / "page.html"
        page.write_text("<html><title>W123</title></html>", encoding="utf-8")
        with observed_cleanup():
            stop = browser_fixture._WindowsBrowserJob.stop

            def cleanup(job, profile, *args, **kwargs):
                stop(job, profile, *args, **kwargs)
                if cleanup_failure:
                    raise OSError("cleanup diagnostic")

            with (mock.patch.object(browser_fixture, "serve", failed_measurement),
                  mock.patch.object(browser_fixture._WindowsBrowserJob, "stop", cleanup)):
                if cleanup_failure:
                    with pytest.raises(ExceptionGroup) as error:
                        browser_fixture.render(page, args(browser, page.parent / "profile"))
                    assert [str(e) for e in error.value.exceptions] == ["measurement consumer failed", "cleanup diagnostic"]
                else:
                    with pytest.raises(RuntimeError, match="measurement consumer failed"):
                        browser_fixture.render(page, args(browser, page.parent / "profile"))
    assert not pathlib.Path(directory).exists()


def test_another_browser_and_its_profile_are_untouched(browser):
    with tempfile.TemporaryDirectory(prefix="board-browser-neighbor-") as directory:
        page = pathlib.Path(directory) / "page.html"
        page.write_text("<html><title>W123</title></html>", encoding="utf-8")
        neighbor = page.parent / "neighbor"
        with browser_fixture.serve(page, report=True) as (url, result):
            with browser_fixture._browser([*args(browser, neighbor), url], neighbor) as other:
                assert "<title>W123</title>" in result.get(timeout=15)
                with observed_cleanup():
                    browser_fixture.render(page, args(browser, page.parent / "profile"))
                assert other.poll() is None
                assert (neighbor / "Local State").is_file()
    assert not pathlib.Path(directory).exists()


def test_launch_failure_and_profile_ownership_checks(browser):
    with tempfile.TemporaryDirectory(prefix="board-browser-ownership-") as directory:
        page = pathlib.Path(directory) / "page.html"
        page.write_text("<html><title>W123</title></html>", encoding="utf-8")
        with pytest.raises(FileNotFoundError):
            browser_fixture.render(page, args(str(page.parent / "missing.exe"), page.parent / "profile"))
        with pytest.raises(ValueError, match="inside the fixture directory"):
            browser_fixture.render(page, args(browser, page.parent.parent / "unowned-profile"))
        profile = page.parent / "existing"
        profile.mkdir()
        marker = profile / "keep.txt"
        marker.write_text("already exists", encoding="utf-8")
        with pytest.raises(ValueError, match="new temporary profile"):
            browser_fixture.render(page, args(browser, profile))
        assert marker.read_text(encoding="utf-8") == "already exists"
    assert not pathlib.Path(directory).exists()


def test_shutdown_transport_error_still_waits_for_real_exit(browser):
    close = browser_fixture._request_browser_close

    def lost_acknowledgement(profile):
        close(profile)
        raise OSError("shutdown transport closed after acknowledgement")

    with observed_cleanup():
        with tempfile.TemporaryDirectory(prefix="board-browser-transport-") as directory:
            page = pathlib.Path(directory) / "page.html"
            page.write_text("<html><title>W123</title></html>", encoding="utf-8")
            with mock.patch.object(browser_fixture, "_request_browser_close", lost_acknowledgement):
                result = browser_fixture.render(page, args(browser, page.parent / "profile"))
            assert "<title>W123</title>" in result.stdout
        assert not pathlib.Path(directory).exists()


REPLAY_CONTROL = r'''
import contextlib
import json
import pathlib
import queue
import sys
from unittest import mock

sys.path.insert(0, str(pathlib.Path.cwd() / "tests"))
import browser_fixture
from test_windows_browser_profile_lifecycle import observed_cleanup
from test_idle_working_rows import RowLine, page_replay

browser, mode, report = sys.argv[1:]
page_replay.BROWSER = browser
profiles, receipts = [], []
real_render, real_serve = browser_fixture.render, browser_fixture.serve

@contextlib.contextmanager
def unavailable_measurement(page, *, report):
    with real_serve(page, report=report) as (url, result):
        get = result.get
        def fail(*args, **kwargs):
            html = get(*args, **kwargs)
            assert "<title>R" in html and "parser fix" in html, "the actual replay must draw before fault injection"
            receipts.append(url)
            if mode == "timeout":
                raise queue.Empty
            raise RuntimeError("idle-row measurement consumer failed")
        with mock.patch.object(result, "get", fail):
            yield url, result

def timed_render(page, args):
    return real_render(page, args, timeout=30)   # also the profile-release deadline: Windows can take over 10 s to let go under load

with observed_cleanup(profiles=profiles) as counts:
    if mode == "repeat":
        for _ in range(2):
            RowLine("test_the_page_shows_in_review_by").test_the_page_shows_in_review_by()
            RowLine("test_no_review_line_when_the_review_is_closed").test_no_review_line_when_the_review_is_closed()
        assert len(counts) == 4
    else:
        with (mock.patch.object(browser_fixture, "serve", unavailable_measurement),
              mock.patch.object(browser_fixture, "render", timed_render)):
            try:
                RowLine("test_no_review_line_when_the_review_is_closed").test_no_review_line_when_the_review_is_closed()
            except queue.Empty:
                assert mode == "timeout"
            except RuntimeError as error:
                assert mode == "exception" and str(error) == "idle-row measurement consumer failed"
            else:
                raise AssertionError("the real caller must propagate its measurement failure")
        expected = 2 if mode == "timeout" else 1
        assert len(counts) == len(receipts) == expected
assert profiles and all(not profile.parent.exists() for profile in profiles), "the caller must remove its own temporary directory"
pathlib.Path(report).write_text(json.dumps({"mode": mode, "browser": browser, "owned_tree_sizes": counts,
    "http_receipts": len(receipts), "profiles_removed": len(profiles)}), encoding="utf-8")
'''


@pytest.mark.parametrize("mode", ["repeat", "exception", "timeout"])
def test_idle_row_replay_releases_its_real_browser(browser, mode):
    # Its module creates a fresh BOARD_DATA and imports board modules; keep that setup isolated.
    root = pathlib.Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="board-replay-lifecycle-") as directory:
        data = pathlib.Path(directory)
        report = data / "result.json"
        env = {**os.environ, "TEMP": directory, "TMP": directory, "TMPDIR": directory, "BOARD_POLICY": "strict"}
        job = browser_fixture._WindowsBrowserJob()
        process = None
        try:
            process = subprocess.Popen([sys.executable, "-c", REPLAY_CONTROL, browser, mode, str(report)],
                                       cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, encoding="utf-8", creationflags=0x4)
            job.start(process)
            stdout, stderr = process.communicate(timeout=300)
            assert process.returncode == 0, stdout + stderr
            result = json.loads(report.read_text(encoding="utf-8"))
            assert result["profiles_removed"] == (4 if mode == "repeat" else 2 if mode == "timeout" else 1)
        finally:
            try:
                if process:
                    job.stop(data, browser=process)
            finally:
                job.close()
                if process:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)
                    process._handle.Close()
    assert not data.exists()
