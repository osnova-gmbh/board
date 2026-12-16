"""Run the full browser suite; retain test_board initiating exceptions before screenshot handling."""
import datetime
import json
import os
import pathlib
import sys
import traceback

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[4]
OUT = pathlib.Path(__file__).resolve().parent
TARGET = ROOT / 'tests/browser/test_ui_e2e.py'
counts = {'initiating': 0, 'screenshot_handler': 0}


def preserve(stage, error, tb, frame):
    counts[stage] += 1
    record = {'stage': stage, 'utc': datetime.datetime.now(datetime.UTC).isoformat(),
              'file': str(TARGET.relative_to(ROOT)), 'line': frame.f_lineno,
              'sample': frame.f_locals.get('sample'), 'type': type(error).__name__, 'message': str(error),
              'traceback': ''.join(traceback.format_exception(type(error), error, tb))}
    with (OUT / 'exceptions.jsonl').open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    with (OUT / f'{stage}-{counts[stage]}.txt').open('w', encoding='utf-8') as stream:
        stream.write(record['traceback'])
        stream.flush()
        os.fsync(stream.fileno())


def target_trace(frame, event, arg):
    if event == 'line' and frame.f_lineno == 457:
        error = sys.exception()
        if error is not None:
            preserve('initiating', error, error.__traceback__, frame)
    elif event == 'exception' and frame.f_lineno == 458:
        _kind, error, tb = arg
        preserve('screenshot_handler', error, tb, frame)
    return target_trace


def dispatch_trace(frame, event, _arg):
    if event == 'call' and frame.f_code.co_filename == str(TARGET) and frame.f_code.co_name == 'test_board':
        return target_trace
    return None


class Observe:
    @pytest.hookimpl(hookwrapper=True)
    def pytest_pyfunc_call(self, pyfuncitem):
        old = sys.gettrace()
        if pyfuncitem.name == 'test_board':
            sys.settrace(dispatch_trace)
        try:
            yield
        finally:
            sys.settrace(old)


if __name__ == '__main__':
    (OUT / 'exceptions.jsonl').write_text('')
    code = pytest.main([str(ROOT / 'tests/browser/test_ui_e2e.py')+'::test_board', '-vs', '--tb=long', '-p', 'no:cacheprovider'], plugins=[Observe()])
    (OUT / 'result.json').write_text(json.dumps({'head': '94e5aff1d0614b9e1c3c1d743824be5a2b9565f6',
                                              'pytest_exit': int(code), 'captured_exceptions': counts,
                                              'instrumentation': 'Observe test frame at line 457 before unchanged screenshot line 458; no timeout/assertion/source edits',
                                              'isolation': 'upstream server fixture uses tmp_path as BOARD_DATA and an ephemeral loopback port'}, indent=2) + '\n')
    sys.exit(code)
