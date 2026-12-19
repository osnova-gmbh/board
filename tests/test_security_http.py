"""Security routes against the real HTTP handler, OS caller identity and persisted store."""
import json
from urllib.parse import unquote

from http_board import HTTPBoard


class SecurityHTTP(HTTPBoard):
    def prepare_seed(self, seed):
        if self._testMethodName == 'test_registered_peer_cannot_compact_or_change_browser_settings':
            seed['threads']['T5'].pop('hold', None)
            seed['threads']['T5']['waitFor'] = {'reason': 'waiting for real dependency'}

    def test_bad_requests_leave_the_authoritative_state_unchanged(self):
        before = self.snapshot()
        for bad in (42, ['T5'], {'id': 'T5'}):
            for route in ('send', 'stop', 'steering', 'revoke'):
                self.request('/api/' + route, {'thread': bad, 'text': 'test'}, expected=400)
            self.request('/api/send', {'thread': 'T5', 'text': bad}, expected=400)
        self.request('/uploads/a%00b', expected=400)
        for days in ('999999999', '0', 'nan', 'inf'):
            self.request('/api/stats/period?days=' + days, expected=400)
        self.assertEqual(self.snapshot(), before)

    def test_browser_login_sets_a_session_cookie(self):
        headers, _ = self.request('/login', expected=303, auth=False)
        self.assertIn('Set-Cookie', headers)
        self.assertIn('HttpOnly', headers['Set-Cookie'])
        self.assertIn('SameSite=Strict', headers['Set-Cookie'])

    def test_registered_agent_processes_cannot_obtain_browser_cookies(self):
        for agent in (self.caller('T5'), self.caller('T6'), self.caller('ORCH')):
            reply = self.post_as(agent, '/login', None, method='GET', include_headers=True, expected=403)
            self.assertNotIn('Set-Cookie', reply['headers'])

    def test_registered_peer_cannot_compact_or_change_browser_settings(self):
        agent = self.caller('T5')
        before = self.snapshot()
        self.post_as(agent, '/api/send', {'thread': 'T5', 'text': '/compact do this'}, expected=403)
        self.post_as(agent, '/api/stats/baseline', {}, expected=403)
        self.post_as(agent, '/api/threads/new', {'cloud': True, 'cwd': str(self.data), 'first_message': 'test'}, expected=403)
        self.assertEqual(self.snapshot(), before)
        self.post_as(agent, '/api/send', {'thread': 'T5', 'text': 'Independent security review'})
        saved = self.snapshot()
        sent = saved['messages'][-1]
        self.assertNotIn('review', sent)
        self.assertEqual(sent['from_thread'], 'T5')
        self.assertIn('waitFor', saved['threads']['T5'])

    def test_user_hold_blocks_registered_peer_delivery(self):
        agent = self.caller('T5')
        before = self.snapshot()
        self.post_as(agent, '/api/send', {'thread': 'T5', 'text': '/compact do this'}, expected=409)
        self.assertEqual(self.snapshot(), before)

    def test_network_paths_are_refused_without_opening_or_launching(self):
        before = self.snapshot()
        for path in ('//server/share', r'\\server\share'):
            self.request('/api/open', {'path': path}, expected=400)
            self.request('/api/threads/new', {'cwd': path, 'first_message': 'hello'}, expected=400)
        self.assertEqual(self.snapshot(), before)

    def test_uploads_have_distinct_names_attachment_headers_and_real_size_limit(self):
        def upload():
            _, raw = self.request('/api/upload?thread=T5&name=test.pdf', b'pdf')
            return json.loads(raw)['url']
        url = upload()
        self.assertNotEqual(url, upload())
        headers, raw = self.request(url)
        self.assertEqual(raw, b'pdf')
        self.assertEqual(headers['Content-Disposition'], 'attachment')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        path = self.data / unquote(url).lstrip('/')
        self.assertEqual(path.read_bytes(), b'pdf')
        with path.open('r+b') as stream:
            stream.truncate(25 * 1024 * 1024 + 1)
        self.request(url, expected=413)
        self.request('/uploads/../settings.json', expected=404)


    def test_agent_cookie_cannot_read_private_routes_or_act_as_browser(self):
        agent = self.caller('T5')
        before = self.snapshot()
        for path in ('/api/state', '/api/policy', '/api/events', '/api/history?thread=T5', '/uploads/x.png'):
            self.post_as(agent, path, None, method='GET', cookie=True, expected=403, descendant=True)
        page = self.post_as(agent, '/', None, method='GET', cookie=True, expected=403, descendant=True)
        self.assertIn('The board answers this program as an agent', page)
        for path, body in (('/api/pin', {'thread': 'T6', 'on': True}),
                           *((p, {}) for p in ('/api/policy', '/api/permission', '/api/status',
                                              '/api/settings', '/api/restart'))):
            self.post_as(agent, path, body, cookie=True, expected=403, descendant=True)
        self.post_as(agent, '/api/send', {'thread': 'T6', 'text': 'native credential is no user authority', 'via': 'typed'},
                     extra_headers={'Authorization': 'Bearer ' + self.env['BOARD_MOBILE_BEARER_TOKEN']},
                     expected=403, descendant=True)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(any(e.get('decision') == 'agent-refused' and e.get('thread') == 'T5'
                            for e in self.decisions()))
        # A separate real browser caller keeps its authority while the agent is busy.
        self.request('/api/pin', {'thread': 'T6', 'on': True})
        self.assertIn('pinned', self.snapshot()['threads']['T6'])
        self.request('/api/state')

    def test_unregistered_user_process_can_obtain_cookie_while_agent_is_busy(self):
        self.caller('T5')
        headers, _ = self.request('/', expected=303, auth=False)
        self.assertIn('Set-Cookie', headers)
