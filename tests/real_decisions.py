"""Actual decision, HTTP, persistence and child-run integration; doubles only paid providers."""
import importlib
import json
import os
import sys
import threading
import time
import traceback
from unittest.mock import patch

from fixtures.continuity.stand_in import FAKE, make_python_cli
from test_brakes_behavior import StateCase


class RealDecisionCase(StateCase):
    def setUp(self):
        super().setUp()
        for name in ('runs', 'decider', 'quiet', 'reviews', 'useronly', 'events', 'threads'):
            setattr(self, name, importlib.import_module({'decider': 'board.plugins.core.orchestration.engine', 'reviews': 'board.plugins.core.orchestration.reviews'}.get(name, 'board.' + name)))
        self.before_threads = set(threading.enumerate())
        self.calls = self.data / 'provider' / 'calls.jsonl'
        control = self.data / 'provider.json'
        control.write_text(json.dumps({'dir': str(self.calls.parent)}), encoding='utf-8')
        script = self.data / 'provider.py'
        script.write_text(f'''import importlib.util,time
spec=importlib.util.spec_from_file_location('external_provider',{str(FAKE)!r})
provider=importlib.util.module_from_spec(spec);spec.loader.exec_module(provider)
def hold(text,cwd,say):
    say('provider is processing this turn')
    time.sleep(120)
    return 'Done.'
provider.work=hold
provider.main()
''', encoding='utf-8')
        executable = make_python_cli(self.data / 'bin', script, name='claude')
        self.enterContext(patch.dict(os.environ, BOARD_CLAUDE=executable, FAKE_CLAUDE_CTL=str(control)))
        # External executable selection is configuration, never a replaced launch function.
        self.config.CLAUDE = executable
        self.config.SETTINGS_FILE.write_text(
            json.dumps({'agents': 'claude', 'review_where': 'local', 'continuity': {'enabled': True, 'order': {'review': ['claude']}}}),
            encoding='utf-8',
        )
        self.reply = ''
        self.engine_calls = []
        self.reports = set()
        self.enterContext(patch.object(self.decider, 'ENGINE', self.external_model))
        self.store.save_and_push()
        self.start_server()
        self.addCleanup(self.close_actual_runs)

    def external_model(self, prompt, cwd):
        self.engine_calls.append(prompt)
        return self.reply, {'secs': 0.1, 'usage': {'input_tokens': 1}}

    def close_actual_runs(self):
        self.quiet.RESTARTING.set()
        processes = dict(self.store.procs)
        # Tear down as cancellation, not a provider crash. Killing an otherwise running
        # message makes read_run enter failure/retry handling while the fixture closes.
        for tid in processes:
            self.runs.stop_run(tid)
        for proc in processes.values():
            try:
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    self.runs.kill_tree(proc)
                    proc.wait(timeout=10)
        owned = [thread for thread in threading.enumerate() if thread not in self.before_threads
                 and thread is not threading.current_thread()
                 and getattr(getattr(thread, '_target', None), '__module__', '').startswith('board.')]
        for thread in owned:
            thread.join(timeout=max(10, self.runs.WATCH_EVERY + 5))
            if thread.is_alive():
                frame = sys._current_frames().get(thread.ident)
                stack = ''.join(traceback.format_stack(frame)) if frame is not None else 'stack unavailable'
                self.fail(f'Board thread leaked: {thread.name}\n{stack}')
        self.store.flush()

    def answered(self, *args, **kw):
        msg = super().answered(*args, **kw)
        self.reports.add(msg['id'])
        return msg

    @property
    def started(self):
        running = [msg for msg in self.store.state['messages'] if msg['id'] not in self.reports and msg.get('startedAt')]
        if running:
            deadline = time.monotonic() + 30
            while True:
                rows = [json.loads(line) for line in self.calls.read_text(encoding='utf-8').splitlines()] if self.calls.exists() else []
                if sum(row.get('kind') == 'run' for row in rows) >= len(running):
                    break
                self.assertLess(time.monotonic(), deadline, 'real decision child never reached the external provider')
                time.sleep(0.05)
            self.assertTrue(self.store.procs)
            self.assertTrue(all(proc.poll() is None for proc in self.store.procs.values()))
        return running

    def run_decide(self, msg, tid='T1'):
        self.store.state['threads'][tid]['deciding'] = True
        self.store.save_and_push()
        return self.engine_decisions.decide_next(tid, msg, self.textrules.parse_summary(msg['answer']))

    def tearDown(self):
        # Read through HTTP and a fresh DB connection; never flush to make an absent save pass.
        page = self.api('state')
        saved = importlib.import_module('board.db').SqliteBoardStore(self.data / 'board.db').read_state()
        self.assertIsNotNone(saved)
        for tid in ('T1', 'T2', 'ORCH'):
            expected = self.store.state['threads'][tid]
            for field in ('complete', 'needs', 'options', 'parked'):
                self.assertEqual(saved['threads'][tid].get(field), expected.get(field), (tid, field))
                self.assertEqual(page['threads'][tid].get(field), expected.get(field), (tid, field))
