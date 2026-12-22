"""Review rounds measure real owned commits and persist production verdict state."""
import importlib

from test_review_assessment_real import AssessmentBoard


class ReviewRounds(AssessmentBoard):
    def commit_work(self, lines=300, *, sensitive=False):
        self.change({'auth.py' if sensitive else 'parser.py': lines},
                    added='def authenticate(token): return token == "public"' if sensitive else '')
        self.git(self.worktree, 'add', '.')
        self.git(self.worktree, 'commit', '-m', f'work {lines}')
        return self.report()

    def verdict(self, kind='quality', verdict='ok', must='nothing', seen=None):
        seen = self.reviewgate.snapshot('T1', self.t) if seen is None else seen
        with self.store.lock:
            passed = self.reviewgate.record('T1', self.t, kind, verdict, must, seen)
        self.store.save_and_push()
        saved = importlib.import_module('board.db').SqliteBoardStore(self.data / 'board.db').read_state()
        for field in ('reviewOk', 'reviewFix', 'gateStarts', 'gateAccepted'):
            self.assertEqual(saved['threads']['T1'].get(field), self.t.get(field))
        return passed

    def test_pass_covers_small_real_commits_but_not_substantial_new_code(self):
        self.commit_work()
        self.assertEqual(self.reviewgate.gate('T1', self.t)['review'], 'quality')
        self.assertTrue(self.verdict())
        self.assertNotIn('review', self.reviewgate.gate('T1', self.t))
        self.commit_work(400)
        self.assertNotIn('review', self.reviewgate.gate('T1', self.t))
        self.commit_work(501)
        gate = self.reviewgate.gate('T1', self.t)
        self.assertEqual((gate['review'], gate['mode']), ('quality', 'full'))

    def test_repeated_report_does_not_invalidate_an_unchanged_owned_commit(self):
        self.commit_work()
        self.verdict()
        self.report()
        self.assertNotIn('review', self.reviewgate.gate('T1', self.t))
        (self.worktree / 'parser.py').write_text('value = 2\n' * 300, encoding='utf-8')
        self.git(self.worktree, 'add', '.')
        self.git(self.worktree, 'commit', '-m', 'different parser implementation')
        self.report()
        self.assertEqual(self.reviewgate.gate('T1', self.t)['review'], 'quality')

    def test_actual_must_fix_and_stop_verdicts_do_not_record_a_pass(self):
        self.commit_work()
        self.assertFalse(self.verdict(verdict='concerns', must='the CLI flag is not wired'))
        self.assertNotIn('quality', self.t.get('reviewOk', {}))
        self.assertEqual(self.t['reviewFix']['quality']['must'], 'the CLI flag is not wired')
        self.assertFalse(self.verdict(verdict='stop'))
        self.assertNotIn('quality', self.t.get('reviewOk', {}))
        self.assertTrue(self.verdict(verdict='concerns'))
        self.assertNotIn('quality', self.t.get('reviewFix', {}))
        self.assertNotIn('review', self.reviewgate.gate('T1', self.t))

    def test_real_sensitive_changes_require_quality_then_security(self):
        self.commit_work(sensitive=True)
        self.assertEqual(self.reviewgate.gate('T1', self.t)['review'], 'quality')
        self.verdict()
        gate = self.reviewgate.gate('T1', self.t)
        self.assertEqual((gate['review'], gate['level']), ('security', 'deep'))
        self.verdict('security')
        self.assertEqual(set(self.reviewgate.gate('T1', self.t)), {'assessment'})

    def test_passes_do_not_reset_the_three_start_limit(self):
        self.commit_work(sensitive=True)
        with self.store.lock:
            self.reviewgate.started(self.t, 'quality')
        self.verdict()
        with self.store.lock:
            self.reviewgate.started(self.t, 'security')
        self.verdict('security', 'concerns', 'the session key leaks')
        with self.store.lock:
            self.reviewgate.started(self.t, 'security')
        self.assertEqual(self.reviewgate.starts(self.t), 3)
        self.commit_work(501, sensitive=True)
        gate = self.reviewgate.gate('T1', self.t)
        self.assertIn('3 independent reviews already ran', gate['stop'])
        self.assertEqual(self.reviewgate.starts({'gateRounds': {'quality': 2, 'security': 1}}), 3)
        self.verdict()
        self.assertEqual(self.reviewgate.starts(self.t), 3)

    def test_returned_pass_covers_the_reviewed_commit_and_not_later_real_work(self):
        self.commit_work()
        seen = self.reviewgate.snapshot('T1', self.t)
        self.commit_work(501)
        self.assertTrue(self.verdict(seen=seen))
        self.assertEqual(self.t['reviewOk']['quality']['snapshot_digest'], seen['snapshot_digest'])
        gate = self.reviewgate.gate('T1', self.t)
        self.assertEqual((gate['review'], gate['mode']), ('quality', 'full'))

    def test_ok_without_a_snapshot_cannot_cover_the_real_owned_worktree(self):
        self.commit_work()
        self.assertTrue(self.verdict(seen={}))
        self.assertNotIn('quality', self.t.get('reviewOk', {}))
        self.assertEqual(self.reviewgate.gate('T1', self.t)['review'], 'quality')

    def test_acceptance_covers_only_the_accepted_work_and_first_following_report(self):
        initial = self.commit_work(2000)
        self.t['gateStarts'] = 3
        with self.store.lock:
            accepted = self.reviewgate.accept('T1', self.t, 'orchestrator', 'fine as it is')
        self.assertEqual(accepted, ['quality', 'security'])
        self.assertEqual(self.t['gateAccepted']['quality']['work'], initial['id'])
        self.store.save_and_push()
        saved = importlib.import_module('board.db').SqliteBoardStore(self.data / 'board.db').read_state()
        self.assertEqual(saved['threads']['T1']['gateAccepted'], self.t['gateAccepted'])
        self.assertNotIn('review', self.reviewgate.gate('T1', self.t))
        first = self.commit_work(2100)
        self.assertTrue(self.reviewgate.accepted(self.t, 'quality', first['id']))
        second = self.commit_work(2301)
        self.assertFalse(self.reviewgate.accepted(self.t, 'quality', second['id']))
        self.assertIn('stop', self.reviewgate.gate('T1', self.t))
