"""Real legacy recovery and SQLite saves while a separate process holds the legacy file."""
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


class Held(HTTPBoard):
    def prepare_environment(self, env):
        env['BOARD_SELF_UPDATE'] = '0'

    def update(self):
        return json.loads(self.request('/api/update')[1])

    def test_legacy_reader_cannot_delay_or_redirect_authoritative_sqlite_saves(self):
        state_file = self.data / 'state.json'
        sentinel = json.dumps({'threads': {'T5': {'title': 'legacy sentinel'}}})
        state_file.write_text(sentinel, encoding='utf-8')
        code = WINDOWS_READER if sys.platform == 'win32' else """
import json,os,sys
with open(sys.argv[1], 'rb'):
    print(json.dumps({'holding': True, 'pid': os.getpid()}), flush=True)
    sys.stdin.read()
"""
        reader = self.process(code, str(state_file))
        identity = json.loads(self.line(reader))
        self.assertTrue(identity['holding'])
        chain = self.evaluate('from board import peers; print(json.dumps(peers.ancestry(int(sys.argv[2]))))', identity['pid'])
        self.assertIn(reader.pid, chain)
        for title in ('first save while held', 'newest save while held'):
            self.request('/api/threads/rename', {'thread': 'T5', 'title': title})
            self.command(op='flush')
            self.assertEqual(self.snapshot()['threads']['T5']['title'], title)
            reloaded = self.evaluate('from board import store; print(json.dumps(store.load()))')
            self.assertEqual(reloaded['threads']['T5']['title'], title)
            self.assertEqual(state_file.read_text(encoding='utf-8'), sentinel)
            self.assertFalse((self.data / 'state.pending.json').exists())
            self.assertEqual(self.update()['saveProblem'], '')
            self.assertNotIn('not saved since', self.command(op='notes')['notes'])
        self.assertFalse([event for event in self.decisions() if event.get('decision') == 'state-not-saved'])
        reader.stdin.close()
        self.assertEqual(reader.wait(timeout=10), 0)
        self.assertEqual(state_file.read_text(encoding='utf-8'), sentinel)
        self.assertFalse((self.data / 'state.pending.json').exists())
