"""Folder discovery and defaults are served by production HTTP from persisted threads."""
import json
import os

from http_board import HTTPBoard, ROOT


class RecentFolders(HTTPBoard):
    def prepare_environment(self, env):
        self.configured = self.data / 'configured'
        self.configured.mkdir()
        settings = {'default_folder': str(self.configured)} if 'configured_default' in self._testMethodName else {}
        (self.data / 'settings.json').write_text(json.dumps(settings), encoding='utf-8')

    def prepare_seed(self, seed):
        template = seed['threads']['T5']
        seed['threads'] = {'ORCH': seed['threads']['ORCH']}
        if 'orders_and_filters' not in self._testMethodName:
            return
        self.a, self.b = self.data / 'a', self.data / 'b'
        wt, cwt = self.data / '.worktrees/feature', self.data / '.claude/worktrees/other'
        for folder in (self.a, self.b, wt, cwt):
            folder.mkdir(parents=True)
        rows = [(str(self.a), '01'), (str(self.b), '05'),
                (str(self.a).upper() if os.name == 'nt' else str(self.a), '04'),
                (str(self.data / 'gone'), '08'), (r'\\server\share', '07'),
                (str(wt), '10'), (str(cwt), '11')]
        for index, (cwd, day) in enumerate(rows):
            tid = f'T{index + 10}'
            seed['threads'][tid] = {**template, 'id': tid, 'cwd': cwd, 'updated': f'2026-12-{day}T00:00:00Z'}
        seed['threads']['T99'] = {'id': 'T99', 'updated': '2026-12-09T00:00:00Z'}

    def folders(self):
        before = self.snapshot()
        result = json.loads(self.request('/api/folders')[1])
        self.assertEqual(self.snapshot(), before, 'folder discovery changed canonical state')
        return result

    def test_http_orders_and_filters_real_folders_and_uses_the_most_recent_default(self):
        result = self.folders()
        self.assertEqual([os.path.normcase(p) for p in result['folders']],
                         [os.path.normcase(str(self.b)), os.path.normcase(str(self.a))])
        self.assertEqual(result['default'], str(self.b))

    def test_no_history_uses_the_existing_configured_default(self):
        self.assertEqual(self.folders(), {'folders': [], 'default': str(self.configured)})

    def test_no_history_or_setting_uses_the_folder_above_board(self):
        self.assertEqual(self.folders(), {'folders': [], 'default': str(ROOT.parent)})


class FreshVpsFolders(HTTPBoard):
    """Fresh VPS folder discovery via codex_dirs / default_folder and scoped ?browse=<path>."""

    def prepare_environment(self, env):
        self.work_root = self.data / 'work'
        self.project_a = self.work_root / 'alpha'
        self.project_b = self.work_root / 'beta'
        self.nested = self.project_a / 'sub'
        self.outside = self.data / 'outside-secret'
        for folder in (self.project_a, self.project_b, self.nested, self.outside, self.work_root / '.git'):
            folder.mkdir(parents=True)
        self.missing_root = self.data / 'missing-work-root'
        if 'unconfigured' in self._testMethodName:
            settings = {}
        else:
            settings = {
                'codex_dirs': [str(self.missing_root), str(self.work_root), str(self.work_root)],
                'default_folder': str(self.work_root),
            }
        (self.data / 'settings.json').write_text(json.dumps(settings), encoding='utf-8')

    def prepare_seed(self, seed):
        seed['threads'] = {'ORCH': seed['threads']['ORCH']}

    def _get(self, path, *, expected=200):
        _, raw = self.request(path, expected=expected)
        return json.loads(raw)

    def test_fresh_vps_returns_configured_codex_dirs_and_default_without_thread_history(self):
        result = self._get('/api/folders')
        self.assertEqual([os.path.normcase(p) for p in result['folders']],
                         [os.path.normcase(str(self.work_root))])
        self.assertEqual(os.path.normcase(result['default']), os.path.normcase(str(self.work_root)))

    def test_scoped_browse_lists_allowed_subdirectories_and_parent(self):
        from urllib.parse import quote
        result = self._get('/api/folders?browse=' + quote(str(self.work_root), safe=''))
        self.assertEqual(result['parent'], None)
        self.assertEqual([e['name'] for e in result['entries']], ['alpha', 'beta'])

        sub = self._get('/api/folders?browse=' + quote(str(self.project_a), safe=''))
        self.assertEqual(os.path.normcase(sub['parent']), os.path.normcase(str(self.work_root.resolve())))
        self.assertEqual([e['name'] for e in sub['entries']], ['sub'])

    def test_scoped_browse_rejects_traversal_outside_and_invalid_paths(self):
        from urllib.parse import quote
        for bad in (
            str(self.outside),
            str(self.work_root / '..' / 'outside-secret'),
            str(self.work_root) + '/..',
        ):
            err = self._get('/api/folders?browse=' + quote(bad, safe=''), expected=403)
            self.assertIn('error', err)

        for malformed in ('relative/path', r'\\server\share', str(self.work_root / 'does-not-exist')):
            err = self._get('/api/folders?browse=' + quote(malformed, safe=''), expected=400)
            self.assertIn('error', err)

    def test_unconfigured_vps_browse_fails_closed_with_403(self):
        from urllib.parse import quote
        err = self._get('/api/folders?browse=' + quote(str(self.work_root), safe=''), expected=403)
        self.assertIn('no allowed work roots', err['error'])
