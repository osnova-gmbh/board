"""Documented API delivery of the explicitly authorized correction assessment only."""
import http.cookiejar
import json
import os
import pathlib
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
base = os.environ.get('BOARD_URL', '').strip().rstrip('/')
headers = {}
if base and os.environ.get('BOARD_TOKEN'):
    headers['Authorization'] = 'Bearer ' + os.environ['BOARD_TOKEN']
if not base:
    candidates = []
    if os.environ.get('BOARD_REMOTE_CONFIG'):
        candidates.append(pathlib.Path(os.environ['BOARD_REMOTE_CONFIG']))
    candidates += [pathlib.Path.home() / '.config/board/remote.json', pathlib.Path.home() / '.board/remote.json']
    for path in candidates:
        if path.is_file():
            config = json.loads(path.read_text())
            base = str(config.get('url') or config.get('board_url') or '').strip().rstrip('/')
            if base:
                headers = dict(config.get('headers') or {})
                if config.get('token'):
                    headers.setdefault('Authorization', 'Bearer ' + config['token'])
                break
if not base:
    port = os.environ.get('BOARD_PORT', '').strip()
    roots = [pathlib.Path.cwd()]
    if os.environ.get('BOARD_DATA'):
        roots.insert(0, pathlib.Path(os.environ['BOARD_DATA']))
    for root in roots:
        for path in (root / 'runtime/port', root / 'data/runtime/port'):
            if not port and path.is_file() and path.read_text().strip().isdigit():
                port = path.read_text().strip()
    base = 'http://127.0.0.1:' + (port or '7820')
if not base.startswith(('http://', 'https://')):
    raise ValueError('Documented Board endpoint must use HTTP or HTTPS')
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
print('Documented discovery target:', base)
try:
    session_request = urllib.request.Request(base + '/', headers=headers)  # noqa: S310 -- configured Board HTTP(S), validated above
    with opener.open(session_request, timeout=10) as response:
        response.read()
except (OSError, urllib.error.URLError) as error:
    print('T793 final assessment /api/send inaccessible before session acquisition:', type(error).__name__, str(error))
    if isinstance(error, urllib.error.HTTPError):
        print('HTTP refusal body:', error.read().decode('utf-8', 'replace'))
    print('Final assessment not sent. Failure retained for ORCH; no alternative route attempted.')
else:
    findings = (HERE / 'assessment-message.txt').read_text()
    for target in ('T793',):
        try:
            request = urllib.request.Request(base + '/api/send', method='POST',  # noqa: S310 -- configured Board HTTP(S), validated above
                                             data=json.dumps({'thread': target, 'text': findings}).encode(),
                                             headers={**headers, 'Content-Type': 'application/json', 'Origin': base})
            with opener.open(request, timeout=10) as response:
                print(target, response.status, response.read().decode())
        except (OSError, urllib.error.URLError) as error:
            print(target, 'final assessment /api/send failed:', type(error).__name__, str(error))
            if isinstance(error, urllib.error.HTTPError):
                print('HTTP refusal body:', error.read().decode('utf-8', 'replace'))
