"""Review assessment measures actual owned Git worktrees and actual report history."""
import importlib
import json
import subprocess

from test_brakes_behavior import StateCase

DONE = 'Wired it in, all 12 tests pass.\nDONE: parser fixed\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes'


class AssessmentBoard(StateCase):
    def setUp(self):
        super().setUp()
        self.reviewgate = importlib.import_module('board.plugins.core.orchestration.reviewgate')
        self.own = importlib.import_module('board.ownbranches')
        self.repo = self.data / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('initial\n', encoding='utf-8')
        self.git(self.repo, 'add', 'README.md')
        self.git(self.repo, 'commit', '-m', 'initial')
        self.worktree = self.data / 'owned-worktree'
        self.git(self.repo, 'worktree', 'add', '-b', 'task-T1', str(self.worktree))
        self.own.record('T1', f'git worktree add -b task-T1 "{self.worktree}"')
        self.t = self.store.state['threads']['T1']
        self.t.update(cwd=str(self.repo), worktreePath=str(self.worktree), branch='task-T1', engine='claude')
        self.paths = []

    def git(self, cwd, *args):
        return subprocess.check_output(['git', *self.config.GIT_SAFE, '-c', 'user.name=test',
                                       '-c', 'user.email=test@example.invalid', '-C', str(cwd), *args],
                                      text=True, stderr=subprocess.DEVNULL).strip()

    def change(self, per_file, added=''):
        for path in self.paths:
            (self.worktree / path).unlink()
        self.paths = list(per_file)
        for name, count in per_file.items():
            path = self.worktree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(added + ('\n' if added else '') + 'value = 1\n' * (count - bool(added)), encoding='utf-8')

    def report(self, text=DONE):
        return self.answered(answer=text)

    def assess(self, **kw):
        self.store.save_and_push()
        saved = importlib.import_module('board.db').SqliteBoardStore(self.data / 'board.db').read_state()
        self.assertEqual(saved['threads']['T1']['worktreePath'], str(self.worktree))
        return self.reviewgate.assess('T1', {**self.t, **kw})


class Assessment(AssessmentBoard):
    def test_small_green_change_needs_no_review(self):
        self.report()
        self.change({'board/parse.py': 20, 'tests/test_parse.py': 20})
        a = self.assess()
        self.assertEqual((a['size'], a['green'], a['sensitive'], a['reviews']), ('small', True, False, []))
        self.assertTrue(self.worktree.samefile(a['measure']['where']))
        self.assertIsNone(self.reviewgate.gate('T1', self.t).get('review'))

    def test_non_repository_is_small(self):
        self.report()
        self.assertEqual(self.assess(cwd=str(self.data / 'missing'), worktreePath='', branch='')['reviews'], [])

    def test_medium_change_requires_deep_quality_review(self):
        self.report()
        self.change({f'a{i}.py': 50 for i in range(6)})
        self.assertEqual(self.assess()['reviews'], [('quality', 'deep')])

    def test_measured_diff_overrules_declared_size(self):
        self.report()
        self.change({'a.py': 5})
        for size in ('medium', 'large', 'hierarchical'):
            a = self.assess(size=size)
            self.assertEqual((a['size'], a['reviews']), ('small', []))
        self.change({f'a{i}.py': 70 for i in range(30)})
        a = self.assess(size='small')
        self.assertEqual((a['size'], a['reviews']), ('large', [('quality', 'deep')]))

    def test_size_hint_applies_only_without_measurable_diff(self):
        self.report('Changed web/app.py and web/routes.py; all tests pass.\nDONE: x\nLEFT: nothing\nGOAL REACHED: yes')
        no_repo = dict(cwd=str(self.data / 'missing'), worktreePath='', branch='')
        self.assertEqual(self.assess(size='large', **no_repo)['reviews'], [('quality', 'deep')])
        self.assertEqual(self.assess(**no_repo)['reviews'], [])

    def test_docs_tests_and_data_need_no_quality_review(self):
        self.report()
        for paths in (['README.md', 'docs/guide.md'], ['tests/test_parse.py', 'web/app.test.ts'],
                      ['data/rows.csv', 'results/summary.json', 'out/plot.png'], ['CHANGELOG', 'notes.txt']):
            with self.subTest(paths=paths):
                self.change(dict.fromkeys(paths, 1000))
                a = self.assess()
                self.assertEqual((a['code_files'], a['reviews']), (0, []), a['why'])

    def test_only_code_lines_count_toward_review_threshold(self):
        self.report()
        sizes = {'board/parse.py': 40, 'tests/test_parse.py': 700, 'README.md': 160}
        self.change(sizes)
        a = self.assess()
        self.assertEqual((a['code_files'], a['code_lines'], a['reviews']), (1, 40, []))
        self.change({**sizes, 'board/parse.py': 151})
        self.assertEqual(self.assess()['reviews'], [('quality', 'deep')])

    def test_report_without_code_needs_no_review(self):
        self.report('Wrote the comparison of the three vendors to results.md; checked every figure.\nDONE: report written\nLEFT: nothing\nGOAL REACHED: yes')
        self.assertEqual(self.assess(size='large')['reviews'], [])
        self.assertEqual(set(self.reviewgate.gate('T1', {**self.t, 'size': 'large'})), {'assessment'})

    def test_failed_or_unrun_checks_require_deep_review(self):
        self.change({'parse.py': 10})
        for report in ('2 tests failed, the rest pass.', 'Not tested yet: no test runner here.', 'CI is red build'):
            self.report(report + '\nDONE: x\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes')
            a = self.assess()
            self.assertFalse(a['green'])
            self.assertEqual(a['reviews'], [('quality', 'deep')])

    def test_errors_in_data_are_not_failing_tests(self):
        self.report('Classified 4,000 invoices: 198 errors in the supplier field, listed in errors.csv. Tests pass.\nDONE: x')
        self.assertTrue(self.assess()['green'])

    def test_zero_failed_is_green(self):
        self.report('All 40 passed, 0 failed.\nDONE: x\nLEFT: nothing')
        self.assertTrue(self.assess()['green'])

    def test_real_sensitive_code_adds_quality_and_security_reviews(self):
        self.report()
        for path, code, risk in (('board/auth.py', '', 'secrets'), ('x.py', 'subprocess.run(cmd, shell=True)', 'outside-text'),
                                 ('x.py', "server.bind(('0.0.0.0', 80))", 'network'), ('x.py', 'shutil.rmtree(folder)', 'deletion'),
                                 ('x.py', "API_TOKEN = os.environ['API_TOKEN']", 'secrets')):
            with self.subTest(path=path, code=code):
                self.change({path: 3}, code)
                a = self.assess()
                self.assertEqual(a['reviews'], [('quality', 'deep'), ('security', 'deep')])
                self.assertEqual(a['risks'], [risk])

    def test_prose_without_measurable_change_is_no_risk(self):
        self.store.state['messages'].append({'id': 'user-goal', 'thread': 'T1', 'text': 'Add a sign-in page with password reset.',
                                             'at': self.store.now(), 'state': 'answered'})
        self.report('Explained how the session token and the cookie work; nothing changed. Tests pass.\nDONE: x')
        a = self.assess()
        self.assertEqual((a['sensitive'], a['reviews']), (False, []))

    def test_orchestrator_review_and_probe_threads_are_not_gated(self):
        self.report()
        self.change({'auth.py': 2000})
        self.assertEqual(self.reviewgate.gate('ORCH', self.t), {})
        for kind in ('review', 'probe'):
            self.assertEqual(self.reviewgate.gate('T1', {**self.t, 'kind': kind}), {})

    def test_actual_setting_file_disables_gate(self):
        self.report()
        self.change({'auth.py': 2000})
        self.config.SETTINGS_FILE.write_text(json.dumps({'review_gate': False}), encoding='utf-8')
        self.assertFalse(self.config.setting('review_gate', True))
        self.assertEqual(self.reviewgate.gate('T1', self.t), {})

    def test_bare_words_in_real_code_are_not_risk_categories(self):
        self.report()
        for code in ("author = 'x'", "html = escape(text)", "self.session.commit()", "import subprocess",
                     "# delete the old row", "port = 8080", "msg.delete()", "token_count = 3", "upload_progress = 0",
                     "cookie = jar.get('c')", "session = Session()", "key = event.key == 'Escape'",
                     "note = 'never delete a token or a session cookie'", "# rm -rf build/ before you start"):
            with self.subTest(code=code):
                self.change({'board/parse.py': 3}, code)
                a = self.assess()
                self.assertFalse(a['sensitive'], a['why'])
                self.assertEqual(a['reviews'], [])

    def test_sensitive_examples_in_real_prose_files_do_not_raise_risk(self):
        self.report()
        self.change({'docs/ops.md': 3}, "API_KEY = 'x'; rm -rf data; server.bind(('0.0.0.0', 80))")
        a = self.assess()
        self.assertEqual(a['risks'], [])
        self.assertEqual(a['reviews'], [])

    def test_each_security_risk_is_detected_in_real_worktree_content(self):
        self.report()
        cases = {'authority': [(['board/grants.py'], ''),
                       (['x.py'], 'if user_only(step):'),
                       (['x.py'], "msg['from_orch'] = True"),
                       (['x.py'], 'def may_send(agent, target):')],
         'outside-text': [(['board/ciwatch.py'], ''),
                          (['x.py'], 'cmd = ["gh", "run", "view", rid, "--log-failed"]'),
                          (['x.py'], "if pr['isCrossRepository']:"),
                          (['x.py'], 'data = request.json'),
                          (['x.py'], 'eval(body)')],
         'artifact-integrity': [(['src/download.ts'], ''), (['x.py'], 'artifact_path = fetch_one(id)')],
         'confidential-data': [(['data/customers.csv'], ''),
                               (['t1/build.py'], "name = codecs.decode(x, 'rot13')"),
                               (['x.py'], "iban = 'DE89 3704 0044 0532 0130 00'")],
         'secrets': [(['.env'], ''),
                     (['x.py'], 'check_password(user, pw)'),
                     (['x.py'], "API_KEY = os.environ['K']"),
                     (['x.py'], "headers['Authorization'] = bearer"),
                     (['x.py'], 'access_token = get()')],
         'network': [(['docker-compose.yml'], ''),
                     (['x.py'], "server.bind(('0.0.0.0', 80))"),
                     (['x.py'], 'sock.listen(5)'),
                     (['x.py'], 'Access-Control-Allow-Origin: *'),
                     (['x.py'], 'if path == "/api/send":')],
         'deletion': [(['x.py'], 'shutil.rmtree(folder)'),
                      (['x.py'], 'DROP TABLE users'),
                      (['x.py'], 'git push --force'),
                      (['x.ps1'], 'Remove-Item -Recurse $dir'),
                      (['x.sh'], 'git worktree remove $wt')]}
        for risk, examples in cases.items():
            for paths, added in examples:
                with self.subTest(risk=risk, paths=paths, added=added):
                    self.change(dict.fromkeys(paths, 3), added)
                    self.assertIn(risk, self.assess()['risks'])
        self.assertEqual({risk for risk, *_ in self.reviewgate.RISKS}, set(cases))

    def test_absence_of_check_evidence_requires_review(self):
        self.report('Wired it into the CLI.\nDONE: wired it in\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes')
        self.change({'parse.py': 10})
        a = self.assess()
        self.assertFalse(a['green'])
        self.assertEqual(a['reviews'], [('quality', 'deep')])
        self.assertIn('checks unknown', a['why'])

    def test_positive_check_reports_are_green(self):
        self.change({'parse.py': 10})
        for report in ('ruff and mypy are clean.', 'The full suite passed.', 'CI is green.', 'pytest: 40 passed'):
            with self.subTest(report=report):
                self.report(report + '\nDONE: x\nLEFT: nothing')
                self.assertTrue(self.assess()['green'])
