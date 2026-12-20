"""Session secrecy and pre-body authorization use real sockets and canonical state."""
import http.client
import socket

from http_board import HTTPBoard


class SessionSecurity(HTTPBoard):
    def test_private_resources_require_the_real_cookie(self):
        before = self.snapshot()
        for path in ('/static/board.js', '/static/board.css', '/api/state', '/api/events', '/api/safe',
                     '/api/history?thread=T5', '/api/skills?thread=T5', '/uploads/T5/x.png'):
            self.request(path, auth=False, expected=401)
        self.post_as(self.caller(), '/api/state', None, method='GET',
                     extra_headers={'Cookie': self.cookie.partition('=')[0] + '=wrong'}, expected=401)
        self.assertEqual(self.snapshot(), before)

    def test_login_redirects_are_port_scoped_and_the_page_contains_no_session_secret(self):
        self.assertEqual(self.cookie.partition('=')[0], f'board_session_{self.port}')
        for path in ('/', '/index.html', '/login', '/login?key=old-link'):
            headers, _ = self.request(path, auth=False, expected=303)
            self.assertTrue(headers['Set-Cookie'].startswith(self.cookie + ';'))
            self.assertEqual(headers['Location'], '/')
            for flag in ('HttpOnly', 'SameSite=Strict', 'Path=/'):
                self.assertIn(flag, headers['Set-Cookie'])
        caller = self.caller()
        stale = self.post_as(caller, '/', None, method='GET', expected=303, include_headers=True,
                             extra_headers={'Cookie': self.cookie.partition('=')[0] + '=stale'})
        self.assertTrue(stale['headers']['Set-Cookie'].startswith(self.cookie + ';'))
        _, page = self.request('/')
        self.assertNotIn(self.cookie.partition('=')[2].encode(), page)
        self.assertNotIn(b'board-token', page)
        for path in ('/', '/login'):
            self.post_as(caller, path, None, method='GET', expected=403, extra_headers={'Host': 'evil.example:7820'})

    def test_cookie_authority_cannot_be_replaced_by_an_old_token_or_bad_origin(self):
        body = {'thread': 'T5', 'on': True}
        self.request('/api/pin', body)
        self.assertIn('pinned', self.snapshot()['threads']['T5'])
        before = self.snapshot()
        self.request('/api/pin', body, auth=False, expected=403)
        self.request('/api/pin', body, origin='http://evil.example', expected=403)
        self.post_as(self.caller(), '/api/pin', body, expected=403,
                     extra_headers={'X-Board-Token': self.cookie.partition('=')[2]})
        self.assertEqual(self.snapshot(), before)

    def test_unauthorized_headers_receive_a_response_without_sending_the_declared_body(self):
        before = self.snapshot()
        variants = [('/api/pin', 403, self.origin, f'127.0.0.1:{self.port}', ''),
                    ('/api/send', 403, 'http://evil.example', f'127.0.0.1:{self.port}', self.cookie),
                    ('/api/send', 403, self.origin, 'evil.example:7820', self.cookie),
                    ('/api/send', 413, self.origin, f'127.0.0.1:{self.port}', '')]
        for path, status, origin, host, cookie in variants:
            with socket.create_connection(('127.0.0.1', self.port), timeout=5) as client:
                headers = (f'POST {path} HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n'
                           'Content-Type: application/json\r\nContent-Length: 52428800\r\n'
                           + (f'Cookie: {cookie}\r\n' if cookie else '') + '\r\n')
                client.sendall(headers.encode('ascii'))
                with http.client.HTTPResponse(client) as response:
                    response.begin()
                    self.assertEqual(response.status, status)
                    self.assertTrue(response.read())
        self.assertEqual(self.snapshot(), before)
