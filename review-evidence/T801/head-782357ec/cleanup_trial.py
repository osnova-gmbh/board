"""Exercise the actual test cleanup with a delayed real SQLite persistence write."""
import importlib
import pathlib
import sqlite3
import subprocess
import sys
import threading
import unittest
from contextlib import closing
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tests'))
boundary = importlib.import_module('test_readable_tool_boundary')


def data_descriptors(data, fd_root=pathlib.Path('/proc/self/fd')):
    """Linux-only supplemental evidence; other platforms still exercise SQLite and file cleanup."""
    if not fd_root.is_dir():
        return None
    targets = []
    for descriptor in fd_root.iterdir():
        try:
            target = descriptor.resolve(strict=True)
        except FileNotFoundError:
            continue  # A descriptor may close while the OS inventory is read.
        if data == target or data in target.parents:
            targets.append(str(target))
    return targets


def run_case(remove_join):
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    observations = {}

    class DelayedPersistence(boundary.ReadableToolBoundary):
        def setUp(self):
            super().setUp()
            observations['data'] = self.data
            original = self.store._write_snapshot

            def delayed(snapshot):
                is_decision = threading.current_thread().name.endswith('(decide)')
                if is_decision:
                    observations['worker'] = threading.current_thread()
                    entered.set()
                    if not release.wait(5):
                        raise TimeoutError('review controller did not release persistence')
                result = original(snapshot)
                if is_decision:
                    completed.set()
                return result

            self.enterContext(mock.patch.object(self.store, '_write_snapshot', delayed))

            def verify_after_join():
                alive = observations['worker'].is_alive()
                observations['alive_at_cleanup_checkpoint'] = alive
                # The negative control must still terminate safely before temporary-data deletion.
                if alive:
                    release.set()
                    observations['worker'].join(timeout=5)
                self.assertFalse(alive, 'cleanup reached database validation while decision worker still alive')
                self.assertTrue(completed.is_set(), 'real persistence did not finish')
                db_path = self.data / 'board.db'
                with closing(sqlite3.connect(db_path)) as db:
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                disk_state = self.store.board_store().read_state()
                self.assertTrue(any(p.get('state') == 'denied' for p in disk_state['permissions']))
                probe = subprocess.run([sys.executable, '-I', '-c',
                    'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute("PRAGMA integrity_check").fetchone()[0]); c.close()',
                    str(db_path)], capture_output=True, text=True, timeout=5)
                self.assertEqual((probe.returncode, probe.stdout.strip()), (0, 'ok'), probe.stderr)
                self.assertIsNone(data_descriptors(self.data, self.data / 'absent-proc-fd'),
                                  'unsupported descriptor inventory must be explicit')
                descriptors = data_descriptors(self.data)
                if descriptors is None:
                    print('LIMITATION: /proc/self/fd unavailable; descriptor inventory unverified', flush=True)
                else:
                    self.assertEqual(descriptors, [], 'database descriptors remain after join')
                renamed = db_path.with_suffix('.closed-check')
                db_path.rename(renamed)
                renamed.rename(db_path)
                observations['descriptors_checked'] = descriptors is not None
                observations['database_verified'] = True
            self.addCleanup(verify_after_join)

        def test_real_request_runs_decision_prompt_with_complete_task(self):
            super().test_real_request_runs_decision_prompt_with_complete_task()
            self.assertTrue(entered.wait(2))
            self.assertFalse(completed.is_set(), 'negative timing control was not reached')
            self.assertTrue(observations['worker'].is_alive())
            if remove_join:
                self._cleanups[:] = [c for c in self._cleanups if c[0].__name__ != 'finish_decisions']
            timer = threading.Timer(0.3, release.set)
            timer.start()
            observations['timer'] = timer

    case = DelayedPersistence('test_real_request_runs_decision_prompt_with_complete_task')
    result = unittest.TestResult()
    case.run(result)
    observations['timer'].join(timeout=5)
    unittest.TestCase().assertFalse(observations['data'].exists(), 'temporary BOARD_DATA survived cleanup')
    unittest.TestCase().assertFalse(observations['worker'].is_alive(), 'worker survived temporary data removal')
    if remove_join:
        unittest.TestCase().assertEqual((len(result.failures), result.errors), (1, []))
        unittest.TestCase().assertIn('still alive', result.failures[0][1])
        print('NEGATIVE CONTROL: removed join reached cleanup with worker alive; detected; safely drained')
    else:
        unittest.TestCase().assertTrue(result.wasSuccessful(), (result.failures, result.errors))
        unittest.TestCase().assertTrue(observations['database_verified'])
        print('POSITIVE CONTROL: real hook returned before delayed write; cleanup joined worker; SQLite persisted denied request; subprocess integrity ok; closed-file rename ok; temp data removed')
        print('DESCRIPTOR INVENTORY:', 'passed' if observations['descriptors_checked'] else 'unavailable')


if __name__ == '__main__':
    run_case(False)
    run_case(True)
