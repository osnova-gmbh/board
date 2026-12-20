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
