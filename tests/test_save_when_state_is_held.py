"""Real legacy recovery, authoritative SQLite and Windows file-sharing/retry behavior."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from http_board import HTTPBoard, ROOT


class Recovery(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='board-recovery-')))
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('BOARD_')}
        self.env.update(BOARD_DATA=str(self.folder), BOARD_POLICY='strict',
                        BOARD_SETTINGS=str(self.folder / 'settings.json'),
                        BOARD_AUTHORITY=str(self.folder / 'authority.md'))

    def write(self, name, title, order):
        path = self.folder / name
        path.write_text(json.dumps({'threads': {'T1': {'id': 'T1', 'title': title}}, 'messages': [], 'permissions': []}), encoding='utf-8')
        os.utime(path, (1700000000 + order, 1700000000 + order))
        return path

    def run_store(self, code):
        result = subprocess.run([sys.executable, '-B', '-I', '-c',
                                 'import sys,json; sys.path.insert(0,sys.argv[1]); ' + code, str(ROOT)],
                                env=self.env, capture_output=True, text=True, encoding='utf-8', timeout=30, check=True)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_newest_complete_legacy_copy_wins_and_ties_prefer_main(self):
        for newest in ('state.json', 'state.pending.json', 'state.tmp'):
            with self.subTest(newest=newest):
                for name in ('state.json', 'state.pending.json', 'state.tmp'):
                    self.write(name, name, 30 if name == newest else 10)
                self.assertEqual(self.run_store('from board import store; print(json.dumps(store.load()))')['threads']['T1']['title'], newest)
        for name in ('state.json', 'state.pending.json', 'state.tmp'):
            self.write(name, name, 40)
        self.assertEqual(self.run_store('from board import store; print(json.dumps(store.load()))')['threads']['T1']['title'], 'state.json')

    def test_cut_off_newer_copies_do_not_discard_valid_recovery(self):
        self.write('state.json', 'old', 10)
        self.write('state.pending.json', 'pending', 20)
        truncated = self.write('state.tmp', 'truncated', 30)
        truncated.write_text('{"threads": {"T1": ', encoding='utf-8')
        os.utime(truncated, (1700000030, 1700000030))
        self.assertEqual(self.run_store('from board import store; print(json.dumps(store.load()))')['threads']['T1']['title'], 'pending')
        pending = self.folder / 'state.pending.json'
        pending.write_text('{"threads":', encoding='utf-8')
        self.assertEqual(self.run_store('from board import store; print(json.dumps(store.load()))')['threads']['T1']['title'], 'old')

    def test_canonical_database_wins_over_newer_compatibility_copies(self):
        self.write('state.json', 'cache', 10)
        saved = self.run_store('from board import store; store.state["threads"]["T1"]["title"]="database"; '
                               'store.save_and_push(); print(json.dumps(store.load()))')
        self.assertEqual(saved['threads']['T1']['title'], 'database')
        for name in ('state.json', 'state.pending.json', 'state.tmp'):
            self.write(name, 'uncommitted compatibility copy', 100)
        self.assertEqual(self.run_store('from board import store; print(json.dumps(store.load()))')['threads']['T1']['title'], 'database')


WINDOWS_READER = r'''
import ctypes, json, os, sys
from ctypes import wintypes
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.CreateFileW.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
kernel.CreateFileW.restype = wintypes.HANDLE
kernel.CloseHandle.argtypes = [wintypes.HANDLE]
handle = kernel.CreateFileW(sys.argv[1], 0x80000000, 3, None, 3, 0x80, None)
if handle == ctypes.c_void_p(-1).value:
    raise ctypes.WinError(ctypes.get_last_error())
try:
    print(json.dumps({'holding': True, 'pid': os.getpid()}), flush=True)
    sys.stdin.read()
finally:
    kernel.CloseHandle(handle)
'''


@unittest.skipUnless(sys.platform == 'win32', 'Windows share-delete semantics; portable recovery cases run on every OS')
class Held(HTTPBoard):
    def prepare_environment(self, env):
        env['BOARD_SELF_UPDATE'] = '0'

    def until(self, read, condition):
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            value = read()
            if condition(value):
                return value
            time.sleep(0.1)
        self.fail(f'save recovery did not reach expected state: {value}')

    def update(self):
        return json.loads(self.request('/api/update')[1])

    def test_real_reader_preserves_saves_warns_and_recovers_automatically(self):
        state_file = self.data / 'state.json'
        reader = self.process(WINDOWS_READER, str(state_file))
        identity = json.loads(self.line(reader))
        self.assertTrue(identity['holding'])
        chain = self.evaluate('from board import peers; print(json.dumps(peers.ancestry(int(sys.argv[2]))))', identity['pid'])
        self.assertIn(reader.pid, chain)
        self.request('/api/threads/rename', {'thread': 'T5', 'title': 'first save while held'})
        self.command(op='flush')
        self.assertEqual(json.loads(state_file.read_text(encoding='utf-8'))['threads']['T5']['title'], 'the work')
        pending = self.data / 'state.pending.json'
        self.assertEqual(json.loads(pending.read_text(encoding='utf-8'))['threads']['T5']['title'], 'first save while held')
        self.assertEqual(self.update()['saveProblem'], '')
        # A second real HTTP save replaces the recovery copy, without a fake sleep
        # counter or overriding the filesystem, persistence, clock or holder lookup.
        self.request('/api/threads/rename', {'thread': 'T5', 'title': 'newest save while held'})
        self.assertEqual(json.loads(pending.read_text(encoding='utf-8'))['threads']['T5']['title'], 'newest save while held')
        self.assertEqual(self.snapshot()['threads']['T5']['title'], 'newest save while held')
        reloaded = self.evaluate('from board import store; print(json.dumps(store.load()))')
        self.assertEqual(reloaded['threads']['T5']['title'], 'newest save while held')
        problem = self.until(self.update, lambda status: bool(status['saveProblem']))['saveProblem']
        self.assertIn(str(identity['pid']), problem)
        self.assertIn('not saved since', problem)
        self.assertIn(problem, self.command(op='notes')['notes'])
        self.assertEqual(sum(event.get('decision') == 'state-not-saved' for event in self.decisions()), 1)
        reader.stdin.close()
        self.assertEqual(reader.wait(timeout=10), 0)
        self.until(self.update, lambda status: not status['saveProblem'])
        self.assertFalse(pending.exists())
        self.assertEqual(json.loads(state_file.read_text(encoding='utf-8'))['threads']['T5']['title'], 'newest save while held')
        self.assertEqual(sum(event.get('decision') == 'state-saved-again' for event in self.decisions()), 1)
