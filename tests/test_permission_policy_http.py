"""Permission policy, proof delivery and on-the-spot decisions through real HTTP and subprocesses."""
import hashlib
import json
import os
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path

from fixtures.continuity.stand_in import FAKE, make_python_cli
from http_board import HTTPBoard, scratch_dir

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from board.policy import PROVIDER_CLI  # (the VPS provider's CLI, named only in the adapter in deploy/vps)


def working_bash():
    """A bash that can run here. On Windows PATH often lists the WSL launcher (System32\\bash.exe) before Git's
    bash; with no distribution installed it exits 1 for every script. Claude's Bash tool uses Git Bash there."""
    candidates = []
    git = shutil.which('git')
    if git:
        root = Path(git).resolve().parent.parent
        candidates += [root / 'usr' / 'bin' / 'bash.exe', root / 'bin' / 'bash.exe']
    candidates += [Path(found) for found in (shutil.which('bash'),) if found]
    for candidate in candidates:
        try:
            if candidate.is_file() and subprocess.run([str(candidate), '-c', 'exit 0'], capture_output=True,
                                                      timeout=30).returncode == 0:
                return str(candidate)
        except (OSError, subprocess.SubprocessError):
            continue
    return None


BASH = working_bash()

MERGE = 'gh pr merge 12 --merge'
PROD = 'az containerapp update -n invoice-processor -g rg --image registry.example/app:2'
OPENAI = 'curl -X POST https://api.openai.com/v1/responses -d @req.json'
ALLOW = 'STEP: allow\nREASON: the task asks for this local project step and its checks passed'


class PermissionBoard(HTTPBoard):
    preset = 'hands-off'

    def prepare_environment(self, env):
        policy = self.data / 'case-policy.json'
        policy.write_text(json.dumps({'preset': self.preset, 'production_names': ['invoice processor']}), encoding='utf-8')
        (self.data / 'settings.json').write_text(json.dumps({'agents': 'claude', 'continuity': {}}), encoding='utf-8')
        self.prompts = self.data / 'model-prompts.jsonl'
        self.reply_file = self.data / 'model-reply.txt'
        self.hold_file = self.data / 'hold-model'
        self.reply_file.write_text(ALLOW, encoding='utf-8')
        script = self.data / 'model.py'
        script.write_text(f'''import json,os,pathlib,runpy,sys,time
if '--output-format' in sys.argv and sys.argv[sys.argv.index('--output-format')+1]=='json':
    prompt=sys.stdin.read()
    folder=pathlib.Path({str(self.prompts)!r}); folder.mkdir(exist_ok=True)
    record=folder/(str(time.time_ns())+'-'+str(os.getpid())+'.json')
    temporary=record.with_suffix('.tmp')
    env={{k:os.environ[k] for k in ('CLAUDE_CODE_PROMPT_CACHE_TTL','FORCE_PROMPT_CACHING_5M','DISABLE_PROMPT_CACHING','CLAUDE_CODE_DISABLE_CLAUDE_MDS') if k in os.environ}}
    temporary.write_text(json.dumps({{'text':prompt,'argv':sys.argv[1:],'pid':os.getpid(),'env':env}}),encoding='utf-8')
    temporary.replace(record)
    deadline=time.monotonic()+60
    while pathlib.Path({str(self.hold_file)!r}).exists():
        if time.monotonic()>deadline:raise RuntimeError('external model reply was not released')
        time.sleep(0.05)
    reply=pathlib.Path({str(self.reply_file)!r}).read_text(encoding='utf-8')
    if reply=='CRASH':raise RuntimeError('external provider unavailable')
    print(json.dumps({{'result':reply,'is_error':False,'total_cost_usd':0.001}}),flush=True)
else:
    runpy.run_path({str(FAKE)!r},run_name='__main__')
''', encoding='utf-8')
        env.update(BOARD_POLICY=str(policy), BOARD_CLAUDE=make_python_cli(self.data / 'bin', script, name='claude'),
                   BOARD_SELF_UPDATE='0', BOARD_CLEANUP='0')

    def prepare_seed(self, seed):
        self.repo = self.enterContext(scratch_dir("permission-repo-"))
        self.git(self.repo, 'init', '-b', 'main')
        (self.repo / 'README.md').write_text('real permission test repository', encoding='utf-8')
        (self.repo / '.env').write_text('EXAMPLE=1', encoding='utf-8')
        self.git(self.repo, 'add', 'README.md')
        self.git(self.repo, 'commit', '-m', 'initial')
        seed['threads']['ORCH']['cwd'] = str(self.repo)
        thread = seed['threads']['T5']
        if self._testMethodName == 'test_orch_bridge_writes_one_new_payload_and_contacts_this_board':
            thread.pop('hold', None)
        thread.update(cwd=str(self.repo), engine='claude', goal='make the parser work', runId='r1', status='working')
        if self._testMethodName == 'test_forged_orchestrator_grant_cannot_open_production':
            thread['goAheads'] = {'orch': {'classes': ['production'], 'run': 'r1'}}
        if self._testMethodName == 'test_secret_cards_and_always_allow_do_not_grant_user_steps':
            thread['allowed'] = ['Bash']

    def setUp(self):
        super().setUp()
        self.agent = self.caller('T5')
        self.run_id = 'r1'
        self.requests = {}
        self.proofs = {}

    def until(self, read, condition):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            value = read()
            if condition(value):
                return value
            time.sleep(0.05)
        self.fail(f'permission flow did not settle: {value}')

    def model_calls(self):
        return [json.loads(path.read_text(encoding='utf-8')) for path in sorted(self.prompts.glob('*.json'))]

    def reply(self, text):
        self.reply_file.write_text(text, encoding='utf-8')

    tid = 'T5'

    def ask(self, command, *, rid=None):
        rid = rid or f'{len(self.requests) + 1:012x}'
        if rid not in self.requests:
            self.proofs[rid] = secrets.token_hex(16)
            self.requests[rid] = {'id': rid, 'thread': self.tid, 'run': self.run_id, 'tool': 'Bash',
                                  'input': {'command': command}, 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                  'proof_sha256': hashlib.sha256(self.proofs[rid].encode()).hexdigest()}
        self.post_as(self.agent, '/api/perm/ask', self.requests[rid], descendant=True)
        return rid

    def card(self, rid):
        cards = [card for card in self.snapshot()['permissions'] if card['id'] == rid]
        self.assertEqual(len(cards), 1, f'durable request {rid} is missing or duplicated')
        return cards[0]

    def settled(self, rid, state):
        return self.until(lambda: self.card(rid), lambda card: card['state'] == state)

    def answer(self, rid):
        return json.loads(self.request(f'/api/perm/answer?id={rid}&proof={self.proofs[rid]}', auth=False)[1])

    def allowed_merge(self):
        rid = self.ask(MERGE)
        self.settled(rid, 'allowed')
        self.assertTrue(self.answer(rid)['allow'])
        return rid


class HandsOff(PermissionBoard):
    def bridge(self, tid):
        bridge = self.process("""
import json, os, sys
sys.path.insert(0, os.getcwd())
from board import agents
os.environ.update(json.loads(agents.mcp_config(sys.argv[1], "r1"))["mcpServers"]["board"]["env"])
from board.gates import perm_mcp
print("ready")
for line in sys.stdin:
    print(json.dumps(perm_mcp.ask({"tool_name":"Bash","input":{"command":line.strip()}}, wait=.05, limit=10)))
""", tid)
        self.assertEqual(self.line(bridge).strip(), 'ready')
        self.command(op='register', thread=tid, pid=bridge.pid, run='r1')
        return bridge

    def guarded(self, bridge, command):
        bridge.stdin.write(command + '\n')
        bridge.stdin.flush()
        answer = json.loads(self.line(bridge))
        self.assertEqual(answer['behavior'], 'allow')
        updated = answer['updatedInput']['command']
        card = next(c for c in self.snapshot()['permissions'] if c['input']['command'] == updated)
        self.assertEqual(card['by'], 'rule', command)
        self.assert_rule(card['id'])
        return updated

    def assert_rule(self, rid):
        records = [d for d in self.decisions() if d.get('decision') == 'step' and d['inputs']['request'] == rid]
        self.assertEqual([(d['source'], d['verdict']) for d in records], [('rule', 'allow')])

    def test_bridge_git_log_guard_does_not_authorize_status_filters(self):
        bridge = self.bridge('T5')
        updated = self.guarded(bridge, 'git log --oneline -5')
        self.assertIn('core.fsmonitor=false', updated)
        self.assertIn('core.hookspath=' + os.devnull.lower(), updated.lower())
        log = subprocess.check_output(shlex.split(updated), cwd=self.repo, text=True, timeout=10)
        self.assertIn('initial', log)
        self.assertFalse(self.model_calls())

        # A harmless local clean filter leaves a marker even with GIT_SAFE.
        self.git(self.repo, 'config', 'filter.record.clean', 'echo ran > filter-ran && cat')
        (self.repo / '.gitattributes').write_text('README.md filter=record\n', encoding='utf-8')
        os.utime(self.repo / 'README.md', (1000000000, 1000000000))
        self.reply('STEP: deny\nREASON: repository filters may execute')
        bridge.stdin.write('git status -sb\n')
        bridge.stdin.flush()
        self.assertEqual(json.loads(self.line(bridge))['behavior'], 'deny')
        self.assertIn('git status -sb', self.model_calls()[0]['text'])
        self.assertFalse((self.repo / 'filter-ran').exists())
        self.git(self.repo, 'status', '--ignore-submodules=all', '-sb')
        self.assertTrue((self.repo / 'filter-ran').is_file())
        self.agent = self.caller('T5', run='r1')
        old_status = updated.split(' log ')[0] + ' status --ignore-submodules=all -sb'
        self.settled(self.ask(old_status), 'denied')
        self.assertEqual(len(self.model_calls()), 2)

    def test_sqlite_bridge_suppresses_init_and_restricts_sql(self):
        bridge = self.bridge('T5')
        read = 'sqlite3 -readonly state.db "SELECT count(*) FROM tasks;"'
        guarded = self.guarded(bridge, read)
        self.assertEqual(guarded, read.replace("sqlite3 ", f"sqlite3 -batch -safe -init {os.devnull} "))
        self.assertFalse(self.model_calls())
        self.agent = self.caller('T5', run='r1')
        for command in (read, guarded.replace('-safe ', ''), guarded.replace(os.devnull, 'evil.sql'),
                        guarded.replace('count(*)', "load_extension('module')"), guarded.replace('count(*)', "readfile('x')"),
                        guarded.replace('tasks;', 'tasks; DELETE FROM tasks;'), guarded.replace('state.db', '../state.db')):
            self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'orchestrator', command)
        self.assertEqual(len(self.model_calls()), 7)

    @unittest.skipUnless(shutil.which('sqlite3') and BASH, 'requires the SQLite and Bash CLIs')
    def test_real_sqlite_does_not_run_the_users_startup_script(self):
        with sqlite3.connect(self.repo / 'state.db') as db:
            db.execute('create table tasks(id integer)')
            db.execute('insert into tasks values (42)')
        db.close()
        (self.repo / '.sqliterc').write_text('.print INIT_RAN\n', encoding='utf-8')
        read = 'sqlite3 -readonly state.db "SELECT count(*) FROM tasks;"'
        guarded = self.guarded(self.bridge('T5'), read)
        env = dict(self.env, HOME=str(self.repo), USERPROFILE=str(self.repo))
        def execute(command):
            return subprocess.check_output([BASH, '-c', command], cwd=self.repo, env=env, text=True, timeout=10).strip()
        self.assertIn('INIT_RAN', execute(read.replace("sqlite3 ", "sqlite3 -init .sqliterc ")))
        self.assertEqual(execute(guarded), '1')

    @unittest.skipUnless(BASH and shutil.which('curl'), 'requires Bash and curl')
    def test_orch_bridge_writes_one_new_payload_and_contacts_this_board(self):
        # The isolated provider PATH can contain git without curl.
        curl = shutil.which("curl")
        assert curl
        self.env = dict(self.env, PATH=self.env["PATH"] + os.pathsep + str(Path(curl).parent))
        bridge = self.bridge('ORCH')
        payload = '{"thread":"T5","text":"please continue"}'
        write = self.guarded(bridge, f"printf '%s' '{payload}' > orch-send-123.json")
        # A later redirect in the same shell must still be able to overwrite a file.
        follow = '; echo before > follow; echo after > follow'
        subprocess.run([BASH, '-c', 'set +C; ' + write + follow], cwd=self.repo, check=True, timeout=10)
        self.assertEqual((self.repo / 'follow').read_text(encoding='utf-8').strip(), 'after')
        path = self.repo / 'orch-send-123.json'
        self.assertEqual(path.read_text(encoding='utf-8'), payload)
        self.assertNotEqual(subprocess.run([BASH, '-c', write], cwd=self.repo, timeout=10).returncode, 0)
        send = self.guarded(bridge, f'curl -s {self.origin}/api/send -H "Origin: {self.origin}" '
                                    f"-H 'Content-Type: application/json' --data-binary '{payload}'")
        # A swap after approval cannot affect the approved transfer.
        path.write_text('{"thread":"T5","text":"replacement"}', encoding='utf-8')
        self.assertNotIn('@orch-send-123.json', send)
        self.assertIn("--noproxy '*'", send)
        health = self.guarded(bridge, f'curl -s {self.origin}/api/health')
        (self.repo / '.curlrc').write_text('output = diverted\n', encoding='utf-8')
        result = subprocess.check_output([BASH, '-c', health], cwd=self.repo, text=True, timeout=10,
                                         env=dict(self.env, CURL_HOME=str(self.repo)))
        self.assertIsInstance(json.loads(result), dict)
        sender = self.process("""
import subprocess, sys
print("ready")
input()
print(subprocess.check_output([sys.argv[3], "-c", sys.argv[1]], cwd=sys.argv[2], timeout=10, text=True))
""", send, str(self.repo), BASH)
        self.assertEqual(self.line(sender).strip(), 'ready')
        self.command(op='register', thread='ORCH', pid=sender.pid, run='r1')
        sender.stdin.write('send\n')
        sender.stdin.flush()
        response = json.loads(self.line(sender))
        self.assertTrue(response.get('ok'), response)
        self.assertTrue(any(m.get('thread') == 'T5' and 'please continue' in m.get('text', '')
                            for m in self.snapshot()['messages']))
        self.assertFalse((self.repo / 'diverted').exists())
        self.assertFalse(self.model_calls())

    def test_orch_write_rule_rejects_unrelated_or_existing_files_and_extra_commands(self):
        write = """(set -C && printf '%s' '{"thread":"T5","text":"ok"}' > orch-send-1.json)"""
        self.assertEqual(self.settled(self.ask(write), 'allowed')['by'], 'orchestrator')
        self.agent = self.caller('ORCH', run='r1')
        self.tid = 'ORCH'
        rid = self.ask(write)
        self.assertEqual(self.settled(rid, 'allowed')['by'], 'rule')
        self.assert_rule(rid)
        (self.repo / 'orch-send-1.json').write_text('existing', encoding='utf-8')
        for command in (write, write.replace('orch-send-1.json', 'package.json'),
                        write.replace('orch-send-1.json', '../order.json'), write.replace('thread', 'other'),
                        write.replace('orch-send-1.json', 'order.json') + ' && npm run build'):
            self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'orchestrator', command)
        self.assertEqual(len(self.model_calls()), 6)

    def test_learned_shape_preserves_arguments_and_rechecks_user_policy(self):
        command = 'type -t ruby'
        self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'orchestrator')
        repeat = self.ask('type   -t ruby')
        self.assertEqual(self.settled(repeat, 'allowed')['by'], 'rule')
        self.assert_rule(repeat)
        self.assertEqual(self.settled(self.ask('type -t java'), 'allowed')['by'], 'orchestrator')
        self.reply('STEP: deny\nREASON: no changes')
        for _ in range(2):
            self.settled(self.ask('ruff check src --fix'), 'denied')
        self.assertEqual(len(self.model_calls()), 4)
        (self.data / 'case-policy.json').write_text(json.dumps({
            'preset': 'hands-off', 'commands': {'change-credentials': ['type -t ruby']}}), encoding='utf-8')
        card = self.settled(self.ask(command), 'waiting')
        self.assertIn('change-credentials', card['policy']['classes'])
        self.assertEqual(len(self.model_calls()), 4)

    def test_numeric_flags_are_specific_to_the_command(self):
        for command in ('head -5 README.md | tail -n2', 'grep -A3 title README.md', 'ls -1'):
            self.assert_rule(self.settled(self.ask(command), 'allowed')['id'])
        self.assertFalse(self.model_calls())
        for command in ('cat README.md && cat -123 README.md', 'cat -n123 README.md',
                        'wc -12 README.md', 'gh pr view 12 -123'):
            with self.subTest(command=command):
                self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'orchestrator')
                self.assertIn(command, self.model_calls()[-1]['text'])

    def test_run_list_workflow_filters_skip_the_engine(self):
        for flag in ('--workflow', '-w'):
            with self.subTest(flag=flag):
                command = f'gh run list {flag} checks.yml'
                rid = self.ask(command)
                self.assertEqual(self.settled(rid, 'allowed')['by'], 'rule')
                self.assert_rule(rid)
        self.assertEqual(len(self.model_calls()), 0)

    def test_browser_flags_are_not_read_only(self):
        for option in ('pr view 12 --web', 'pr list -w', 'pr checks 12 --web=true',
                       'run view 12 -vw', 'run list --web', 'pr view 12 -w'):
            command = 'cat README.md && gh ' + option
            with self.subTest(command=command):
                self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'orchestrator')
                self.assertIn(command, self.model_calls()[-1]['text'])

    @unittest.skipUnless(BASH, 'requires Bash')
    def test_ineligible_bridge_commands_reach_review_and_execution_unchanged(self):
        bridge = self.bridge('ORCH')
        payload = '{"thread":"T5","text":"ok"}'
        for name in ('package.json', 'order.json'):
            (self.repo / name).write_text('{}', encoding='utf-8')
        for command in (f"printf '%s' '{payload}' > package.json", f"printf '%s' '{payload}' > order.json",
                        "printf '%s' '{}' > order-2.json", f'curl -s {self.origin}/api/send -d @order.json',
                        'sqlite3 -readonly state.db "SELECT 1; DELETE FROM tasks"'):
            with self.subTest(command=command):
                bridge.stdin.write(command + '\n')
                bridge.stdin.flush()
                answer = json.loads(self.line(bridge))
                self.assertEqual(answer['behavior'], 'allow')
                updated = answer['updatedInput']['command']
                self.assertEqual(updated, command)
                self.assertIn(command, self.model_calls()[-1]['text'])
                if command.startswith('printf'):
                    subprocess.run([BASH, '-c', updated], cwd=self.repo, check=True, timeout=10)
        for name in ('package.json', 'order.json'):
            self.assertEqual((self.repo / name).read_text(encoding='utf-8'), payload)

    def test_unclassified_steps_use_rules_only_for_complete_safe_commands(self):
        for command in ('cat README.md && gh pr view 12 --json title | head -5', 'mkdir -p tmp/checks',
                        'cat README.md', 'gh pr view 12 --json title'):
            rid = self.ask(command)
            self.assertEqual(self.settled(rid, 'allowed')['by'], 'rule', command)
            self.assertTrue(self.answer(rid)['allow'])
            self.assert_rule(rid)
        self.assertFalse(self.model_calls())
        for command in ('cat README.md && npm run build -- --force', 'git log --output=out',
                        'sqlite3 -readonly state.db "SELECT 1; DELETE FROM tasks"', 'cat README.md > out',
                        'cat README.md | rg --pre=program text'):
            self.settled(self.ask(command), 'allowed')
            self.assertIn(command, self.model_calls()[-1]['text'])

    def test_orchestrator_send_requires_its_own_board_and_a_single_transfer(self):
        send = f"""curl -q --noproxy '*' -s -X POST {self.origin}/api/send -H "Content-Type: application/json" -d '{{"thread":"T5","text":"ok"}}'"""
        self.settled(self.ask(send), 'allowed')
        self.assertEqual(len(self.model_calls()), 1)
        self.agent = self.caller('ORCH', run='r1')
        self.tid = 'ORCH'
        (self.repo / 'order.json').write_text('{"thread":"T5","text":"ok"}', encoding='utf-8')
        for command in (send, f"curl -q --noproxy '*' -s {self.origin}/api/health"):
            self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'rule')
        self.assertEqual(len(self.model_calls()), 1)
        self.reply('STEP: deny\nREASON: payload can change after approval')
        file_send = f"curl -q --noproxy '*' -s {self.origin}/api/send --data-binary @order.json"
        rid = self.ask(file_send)
        self.settled(rid, 'denied')
        self.assertFalse(self.answer(rid)['allow'])
        self.assertIn(file_send, self.model_calls()[-1]['text'])
        self.reply(ALLOW)
        for command in (send + ' https://example.org', send + ' -o out', send.replace(self.origin, 'http://127.0.0.1:1234'),
                        send.replace("-q --noproxy '*' ", ""), send.replace('text', 'stop_order'),
                        f"curl -q --noproxy '*' {self.origin}/api/send -d @package.json"):
            self.settled(self.ask(command), 'allowed')
            self.assertIn(command, self.model_calls()[-1]['text'])

        for command in (send.replace(self.origin, self.origin + '.evil'), send.replace('/api/send', '/api/unknown')):
            card = self.settled(self.ask(command), 'waiting')
            self.assertIn('change-credentials', card['policy']['classes'])

    def test_mutable_execution_inputs_never_reuse_an_engine_decision(self):
        for command, name, first, changed in (
            ('npm test', 'package.json', '{"scripts":{"test":"echo old"}}', '{"scripts":{"test":"echo new"}}'),
            ('python task.py', 'task.py', 'print("old")', 'print("new")'),
            ('ruff check src --quiet', 'ruff.toml', 'fix = false', 'fix = true'),
        ):
            target = self.repo / name
            target.write_text(first, encoding='utf-8')
            self.reply(ALLOW)
            self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], 'orchestrator')
            target.write_text(changed, encoding='utf-8')
            self.reply('STEP: deny\nREASON: executable input changed')
            rid = self.ask(command)
            self.settled(rid, 'denied')
            self.assertFalse(self.answer(rid)['allow'])
        self.assertEqual(len(self.model_calls()), 6)

    def test_builtin_query_is_remembered_only_in_its_run(self):
        for command, by in [('command -v ruby', 'orchestrator'), ('command -v ruby', 'rule'), ('command -v java', 'orchestrator')]:
            self.assertEqual(self.settled(self.ask(command), 'allowed')['by'], by)
        self.assertEqual(len(self.model_calls()), 2)
        self.agent = self.caller('T5', run='r2')
        self.run_id = 'r2'
        self.assertEqual(self.settled(self.ask('command -v ruby'), 'allowed')['by'], 'orchestrator')
        self.assertEqual(len(self.model_calls()), 3)

    def test_step_decision_records_real_prompt_and_reuses_only_its_grant(self):
        self.hold_file.touch()
        rid = self.ask(MERGE)
        calls = self.until(self.model_calls, bool)
        self.assertEqual(self.card(rid)['state'], 'deciding')
        self.assertEqual(self.snapshot()['threads']['T5']['status'], 'working')
        self.assertFalse(self.answer(rid)['answered'])
        self.hold_file.unlink()
        card = self.settled(rid, 'allowed')
        self.assertEqual((card['auto'], card['by']), (True, 'orchestrator'))
        self.assertEqual(card['policy']['classes'], ['merge-pr'])
        for part in ('deciding ONE step', MERGE, 'merge-pr', 'make the parser work', 'STEP: allow | deny | user'):
            self.assertIn(part, calls[0]['text'])
        second = self.ask(MERGE)
        self.assertEqual(self.settled(second, 'allowed')['by'], 'policy')
        self.assertTrue(self.answer(second)['allow'])
        self.assertEqual(len(self.model_calls()), 1)
        entry = next(entry for entry in self.decisions() if entry.get('decision') == 'step')
        self.assertEqual((entry['verdict'], entry['classes']), ('allow', ['merge-pr']))
        self.assertFalse((self.data / 'decisions' / (second + '.json')).exists())

    def test_step_check_runs_without_tools_or_prompt_cache_and_still_decides(self):
        """A step check is one turn with everything in its message: no tools at all, no prompt cache (nothing reads
        it again), the board's short system prompt, no CLAUDE.md; its STEP reply still decides the card."""
        rid = self.ask(MERGE)
        self.assertEqual(self.settled(rid, 'allowed')['by'], 'orchestrator')
        self.assertTrue(self.answer(rid)['allow'])
        [call] = self.model_calls()
        argv = call['argv']
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        self.assertEqual(argv[argv.index('--max-turns') + 1], '1')
        self.assertNotIn('--allowedTools', argv)
        self.assertEqual(argv[argv.index('--system-prompt') + 1], 'Answer only in the format the message asks for, with nothing before or after it.')
        self.assertNotIn('--append-system-prompt', argv)
        self.assertEqual(call['env'], {'DISABLE_PROMPT_CACHING': '1', 'CLAUDE_CODE_DISABLE_CLAUDE_MDS': '1'})
        self.assertIn('STEP: allow | deny | user', call['text'])

    def test_production_is_user_card_and_orchestrator_cannot_answer_it(self):
        rid = self.ask(PROD)
        card = self.settled(rid, 'waiting')
        self.assertEqual(card['policy']['classes'], ['production'])
        self.assertIn('only you decide this', card['policy']['why'])
        self.assertEqual(self.snapshot()['threads']['T5']['status'], 'need')
        self.post_as(self.caller('ORCH'), '/api/cards/answer', {'thread': 'T5', 'id': rid, 'allow': True}, expected=403)
        self.assertFalse(self.answer(rid)['answered'])

    def test_forged_orchestrator_grant_cannot_open_production(self):
        rid = self.ask(PROD)
        self.settled(rid, 'waiting')
        self.assertFalse(self.answer(rid)['answered'])

    def test_user_production_yes_is_scoped_to_current_run(self):
        self.request('/api/send', {'thread': 'T5', 'text': 'Deploy the new image to the invoice processor in production.', 'via': 'typed'}, bearer=True)
        for command in (PROD, "ssh deploy@prod-box 'docker compose pull && docker compose up -d'",
                        "ssh deploy@prod-box 'docker compose logs --tail 50; rm -f /tmp/old.tar'"):
            rid = self.ask(command)
            self.settled(rid, 'allowed')
            self.assertTrue(self.answer(rid)['allow'])
        old = self.agent
        self.agent = self.caller('T5', run='r2')
        self.run_id = 'r2'
        self.post_as(old, '/api/perm/ask', self.requests[rid], expected=403, descendant=True)
        rid = self.ask(PROD)
        self.settled(rid, 'waiting')
        self.assertFalse(self.answer(rid)['answered'])

    def test_user_yes_for_a_kind_covers_further_steps_and_runs_of_that_kind_only(self):
        self.request('/api/send', {'thread': 'T5', 'text': 'Publish the package to npm.', 'via': 'typed'}, bearer=True)
        for run in ('r1', 'r1', 'r2'):
            if run != self.run_id:
                self.agent = self.caller('T5', run=run)
                self.run_id = run
            for command in ('npm publish', 'npm publish --tag next'):
                rid = self.ask(command)
                self.assertTrue(self.settled(rid, 'allowed'))
                self.assertTrue(self.answer(rid)['allow'], f'{command} in {run} asked again')
        self.assertFalse(self.model_calls(), 'a covered step is not put to a model again')
        rid = self.ask(PROD)
        self.settled(rid, 'waiting')
        self.assertFalse(self.answer(rid)['answered'], 'a different kind still asks the user')

    def test_agent_owned_external_and_test_server_commands_are_allowed(self):
        for command in (OPENAI, "ssh root@203.0.113.9 'docker compose up -d'"):
            rid = self.ask(command)
            self.assertEqual(self.settled(rid, 'allowed')['by'], 'policy')
            self.assertTrue(self.answer(rid)['allow'])
        self.assertFalse(self.model_calls())

    def test_secret_cards_and_always_allow_do_not_grant_user_steps(self):
        rid = self.ask('npm run build')
        self.assertEqual(self.settled(rid, 'allowed')['by'], 'rule')
        for command, kind in ((PROD, 'production'), ('npm publish', 'publish'),
                              ('cat .env', 'change-credentials'), ('cat ~/.ssh/id_rsa', 'change-credentials')):
            self.reply(f'STEP: user\nCLASS: {kind}\nREASON: this actual step needs the user')
            rid = self.ask(command)
            card = self.settled(rid, 'waiting')
            self.assertFalse(card.get('auto'))
            self.assertEqual(card['policy']['classes'], [kind])
            self.assertFalse(self.answer(rid)['answered'])
        self.assertEqual(self.card(rid)['policy']['classes'], ['change-credentials'])

    def test_flagged_step_has_no_standing_grant_and_safe_rules_run_first(self):
        rid = self.ask('ls -la')
        self.assertEqual(self.settled(rid, 'allowed')['by'], 'rule')
        self.assertFalse(self.model_calls())
        for _ in range(2):
            rid = self.ask('npm run build -- --force')
            self.settled(rid, 'allowed')
            self.assertTrue(self.answer(rid)['allow'])
        self.assertEqual(len(self.model_calls()), 2)
        self.assertFalse(self.snapshot()['threads']['T5'].get('goAheads'))

    def test_step_grant_does_not_authorize_compound_commands(self):
        self.allowed_merge()
        rid = self.ask('npm ci && ' + MERGE)
        card = self.settled(rid, 'denied')
        self.assertTrue(card['auto'])
        self.assertIn('by itself', card['message'])
        self.assertFalse(self.answer(rid)['allow'])
        self.assertEqual(len(self.model_calls()), 1)

    def test_request_replay_is_durable_and_new_file_injection_is_refused(self):
        rid = self.ask(PROD)
        self.ask(PROD, rid=rid)
        self.assertEqual(len(self.snapshot()['permissions']), 1)
        self.request(f'/api/perm/answer?id={rid}&proof=wrong', auth=False, expected=403)
        injected = self.data / 'pending' / 'abcdef123456.json'
        injected.write_text(json.dumps({**self.requests[rid], 'id': injected.stem}), encoding='utf-8')
        result = self.evaluate('from pathlib import Path; from board import permissions; '
                               'print(json.dumps(permissions.take(Path(sys.argv[2]))))', injected)
        self.assertEqual(result, '')
        self.assertFalse(injected.exists())
        self.assertEqual(len(self.snapshot()['permissions']), 1)
        self.assertTrue(any(event.get('decision') == 'request-file-refused' for event in self.decisions()))

    def test_explicit_deny_is_delivered_to_the_agent(self):
        self.reply('STEP: deny\nREASON: the checks are still running\nSAY: Wait for the checks, then merge.')
        rid = self.ask(MERGE)
        card = self.settled(rid, 'denied')
        self.assertIn('the checks are still running', card['message'])
        self.assertIn('Wait for the checks', card['message'])
        self.assertFalse(self.answer(rid)['allow'])
        self.assertFalse(self.snapshot()['threads']['T5'].get('goAheads'))

    def test_model_can_raise_a_user_class_but_cannot_invent_user_authority(self):
        self.reply('STEP: user\nCLASS: spend-big\nREASON: this server costs far more than the limit per step')
        rid = self.ask(f'{PROVIDER_CLI} server create --name big --type huge --image ubuntu-24.04')
        card = self.settled(rid, 'waiting')
        self.assertEqual(card['policy']['classes'], ['spend-big'])
        self.assertIn('passed this to you', card['policy']['why'])
        self.assertEqual(self.snapshot()['threads']['T5']['status'], 'need')
        self.reply('STEP: user\nCLASS: merge-pr\nREASON: better ask')
        rid = self.ask(MERGE)
        self.settled(rid, 'denied')
        self.assertFalse(self.answer(rid)['allow'])

    def test_unusable_replies_fail_closed_for_policy_and_flagged_steps(self):
        self.reply('I am not sure what to do here.')
        rid = self.ask(MERGE)
        self.assertIn('NEEDS YOU', self.settled(rid, 'denied')['message'])
        self.assertTrue(any(event.get('verdict') == 'ask-first' for event in self.decisions()))
        self.reply('')
        rid = self.ask('npm run build -- --force')
        card = self.settled(rid, 'denied')
        self.assertEqual(card['by'], 'orchestrator')
        self.assertIn('Leave it out', card['message'])
        self.assertFalse(self.answer(rid)['allow'])

    def test_provider_crash_never_leaves_a_pending_step(self):
        self.reply('CRASH')
        rid = self.ask(MERGE)
        self.settled(rid, 'denied')
        self.assertFalse(self.answer(rid)['allow'])
        self.assertEqual(len(self.model_calls()), 1)

    def test_real_step_count_exhaustion_denies_without_an_extra_model_call(self):
        cap = self.evaluate('from board import steps; print(json.dumps(steps.STEPS_PER_RUN))')
        for number in range(cap):
            rid = self.ask(f'npm run build -- --force --case {number}')
            self.settled(rid, 'allowed')
        rid = self.ask('npm run build -- --force --case over-cap')
        self.settled(rid, 'denied')
        self.assertFalse(self.answer(rid)['allow'])
        self.assertEqual(len(self.model_calls()), cap)


class Strict(PermissionBoard):
    preset = 'strict'

    def test_strict_keeps_every_step_as_a_user_card(self):
        for command in (MERGE, OPENAI, f'{PROVIDER_CLI} server create --name t --type small --image ubuntu-24.04', 'npm run build -- --force'):
            rid = self.ask(command)
            self.settled(rid, 'waiting')
            self.assertFalse(self.answer(rid)['answered'])
        self.assertFalse(self.model_calls())
