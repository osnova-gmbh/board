"""Exercise the production HTTP server and render isolated desktop/phone fixtures."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(ROOT / 'tests'))
from http_board import HTTPBoard  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    case = HTTPBoard()
    result = {}
    try:
        case.setUp()
        _, html = case.request('/')
        _, state_bytes = case.request('/api/state')
        state = json.loads(state_bytes)
        if b'<html' not in html.lower() or 'threads' not in state:
            raise RuntimeError('Production HTML/state response missing expected content')
        result.update(server_pid=case.server_pid, port=case.port,
                      root_http_status=200, state_http_status=200,
                      state_threads=len(state['threads']), isolated_board_data=True)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('BOARD_CHROMIUM'))
            try:
                page = browser.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                captures = []
                for name, width, height in (('desktop', 1440, 900), ('phone', 390, 850)):
                    page.set_viewport_size({'width': width, 'height': height})
                    response = page.goto(case.origin, wait_until='domcontentloaded')
                    if response is None or response.status != 200:
                        raise RuntimeError('Browser did not load the production page with HTTP 200')
                    expect(page.locator('#rows tr[data-t="T5"]')).to_be_visible()
                    page.evaluate('document.fonts.ready.then(() => true)')
                    screenshot = args.out / f'live-{name}.png'
                    page.screenshot(path=str(screenshot), full_page=True)
                    captures.append({'viewport': name, 'width': width, 'height': height,
                                     'http_status': response.status, 'screenshot': screenshot.name})
                if errors:
                    raise RuntimeError(f'Browser page errors: {errors}')
                result.update(chromium_version=browser.version, captures=captures, page_errors=errors)
            finally:
                browser.close()
    finally:
        clean = case.doCleanups()
        result['fixture_cleanup_succeeded'] = clean
        if hasattr(case, 'proc'):
            result['server_exit_code'] = case.proc.poll()
        print(json.dumps(result, indent=2), flush=True)
        if not clean:
            raise RuntimeError('Production server fixture cleanup failed')


if __name__ == '__main__':
    main()
