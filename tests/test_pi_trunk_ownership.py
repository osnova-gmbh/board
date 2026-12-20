"""Real Pi subprocess + production HTTP handler + separate Git worktrees.

GitHub observations come from an explicitly read-only gh executable fixture;
no merge command is executed. Board evidence lives on disposable disk.
"""
import importlib
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]


def test_pi_trunk_ownership_in_separate_worktrees():
    with tempfile.TemporaryDirectory(prefix="pi-trunk-", dir=ROOT) as folder:
        env = {**os.environ, "BOARD_DATA": folder, "BOARD_POLICY": "strict", "BOARD_PORT": "0",
               "BOARD_SETTINGS": str(Path(folder) / "settings.json"), "BOARD_SESSION": ""}
        result = subprocess.run([sys.executable, __file__, folder], env=env, text=True, capture_output=True, timeout=120)
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout)


def trial(folder):
    sys.path.insert(0, str(ROOT))
    from board import agents, config, ownbranches, peers, permissions, policy, store, web

    base = Path(folder)
    repo = base / "repo"
    feature = base / "feature"
    name = "osnova-gmbh/board"
    branch = "fix/owned-feature"

    def git(where, *args):
        return subprocess.check_output(["git", *config.GIT_SAFE, "-C", str(where), *args], text=True).strip()

    repo.mkdir()
    git(repo, "init", "-b", "staging")
    git(repo, "-c", "user.name=Trial", "-c", "user.email=trial@example.invalid", "commit", "--allow-empty", "-m", "base")
    git(repo, "remote", "add", "origin", "https://github.com/" + name + ".git")
    git(repo, "worktree", "add", "-b", branch, str(feature))
    head = git(feature, "rev-parse", "HEAD")
    assert git(repo, "branch", "--show-current") != git(feature, "branch", "--show-current")
    fixture = base / "github.json"
    view = {"headRefName": branch, "headRefOid": head, "isCrossRepository": False,
            "state": "OPEN", "baseRefName": "staging", "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE",
            "statusCheckRollup": [{"name": "trial", "conclusion": "SUCCESS"}]}
    fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}}))
    bindir = base / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text("#!" + sys.executable + '''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['PI_TRIAL_GITHUB']) as f: data = json.load(f)
with open(os.environ['PI_TRIAL_CALLS'], 'a') as f: f.write(json.dumps(args) + '\\n')
if args[:2] == ['pr', 'view']:
    view = dict(data['view'])
    if 'statusCheckRollup' in args[-1] and 'check_head' in data: view['headRefOid'] = data['check_head']
    print(json.dumps(view))
elif args[:1] == ['api'] and '/compare/' in args[1]: print(json.dumps(data['compare']))
else: sys.exit('read-only trial: forbidden gh invocation ' + repr(args))
''')
    gh.chmod(0o755)
    if os.name == 'nt':
        script = gh.with_name('gh_fixture.py')
        gh.rename(script)
        gh.with_suffix('.cmd').write_text(f'@"{sys.executable}" "{script}" %*\n', encoding='utf-8')
    os.environ.update(PATH=str(bindir) + os.pathsep + os.environ['PATH'], PI_TRIAL_GITHUB=str(fixture),
                      PI_TRIAL_CALLS=str(base / "gh-calls.jsonl"))
    config.LOGS.mkdir(parents=True, exist_ok=True)
    launch = {"ev": "start", "thread": "Ttrial", "run": "r-current", "repo": name, "cwd": str(repo)}
    usage = config.DATA / "usage.jsonl"
    usage.write_text(json.dumps(launch) + "\n")
    # Native Pi RPC events travel through the real runner. The bash tool actually
    # pushes to a disposable bare mirror via a test-only global transport mapping.
    bare = base / 'origin.git'
    git(repo, 'init', '--bare', '-b', 'staging', str(bare))
    global_config = base / 'gitconfig'
    global_config.write_text(f'[url "{bare.as_posix()}"]\n insteadOf = https://github.com/{name}.git\n')
    push_argv = ['git', *config.GIT_SAFE, '-C', str(feature), 'push', 'origin', branch]
    command = shlex.join(push_argv)
    fixture_pi = base / 'pi_rpc.py'
    fixture_pi.write_text("""
import json, os, subprocess, sys
for line in sys.stdin:
    message = json.loads(line)
    if message.get('type') != 'prompt': continue
    argv = json.loads(os.environ['PI_TRIAL_PUSH'])
    command = os.environ['PI_TRIAL_COMMAND']
    mode = os.environ.get('PI_TRIAL_NATIVE_STATUS', 'valid')
    start = {'type': 'tool_execution_start', 'toolCallId': 'push1', 'toolName': 'bash', 'args': {'command': command}}
    print(json.dumps(start), flush=True)
    if mode == 'duplicate': print(json.dumps(start), flush=True)
    result = subprocess.run(argv, capture_output=True, text=True)
    end = {'type': 'tool_execution_end', 'toolCallId': 'push1', 'toolName': 'bash', 'isError': result.returncode != 0,
           'result': {'content': [{'type': 'text', 'text': result.stdout + result.stderr}]}}
    if mode == 'missing-success': end.pop('isError')
    if mode == 'error': end['isError'] = True
    if mode == 'wrong-tool': end['toolName'] = 'read'
    if mode == 'orphan': end['toolCallId'] = 'other-id'
    print(json.dumps(end), flush=True)
    print(json.dumps({'type': 'agent_settled'}), flush=True)
""")
    run_dir = base / 'pi-run'
    (run_dir / 'steer').mkdir(parents=True)
    run_config = run_dir / 'run.json'
    run_config.write_text(json.dumps({'engine': 'pi', 'argv': [sys.executable, str(fixture_pi)], 'cwd': str(repo),
                                      'text': 'push the trial branch', 'steer_dir': str(run_dir / 'steer'), 'stop_file': str(run_dir / 'stop')}))
    def native_receipt(mode='valid'):
        result = subprocess.run([sys.executable, '-I', str(ROOT / 'steer_runner.py'), str(run_config)], capture_output=True,
                                text=True, timeout=15, env={**os.environ, 'GIT_CONFIG_GLOBAL': str(global_config),
                                'GIT_CONFIG_NOSYSTEM': '1', 'PI_TRIAL_PUSH': json.dumps(push_argv), 'PI_TRIAL_COMMAND': command,
                                'PI_TRIAL_NATIVE_STATUS': mode})
        assert result.returncode == 0, result.stderr
        return result.stdout

    receipt = native_receipt()
    events = [json.loads(line) for line in receipt.splitlines()]
    assert git(bare, 'rev-parse', 'refs/heads/' + branch) == head
    log = config.LOGS / "Ttrial-r-current.jsonl"
    log.write_text(receipt)
    tracker = ownbranches.PushTracker('Ttrial')
    for event in events:
        if event.get('type') == 'item.started':
            ownbranches.record('Ttrial', command)
        tracker.see(event)
    assert branch in ownbranches.pushed_of('Ttrial')
    t = dict(id="Ttrial", engine="pi", run="running", runId="r-current", cwd=str(repo),
             pid=os.getpid(), pidStarted=peers.started(os.getpid()), status="working")
    store.state.update(threads={"Ttrial": t}, permissions=[], messages=[])
    assert ownbranches.saved_push_evidence("Ttrial", name, branch, run_id="r-current"), "saved push not recognized"
    assert permissions.trunk_ownership(dict(thread="Ttrial", run="r-current", repo=name, branch=branch))["owned"], "Board ownership absent"
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
    config.PORT = server.server_port
    os.environ["BOARD_PORT"] = str(config.PORT)
    server.RequestHandlerClass = importlib.reload(web).H
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    worker.start()
    try:
        import http.client
        client = http.client.HTTPConnection('127.0.0.1', config.PORT)
        client.request('POST', '/api/perm/trunk-ownership', json.dumps(dict(thread='Ttrial', run='r-current', repo=name, branch=branch)), {'Host': f'127.0.0.1:{config.PORT}', 'Origin': f'http://127.0.0.1:{config.PORT}', 'Content-Type': 'application/json'})
        response = client.getresponse()
        assert response.status == 200, (response.status, response.read())
        assert json.loads(response.read())['owned']
        client.close()
        gate = json.loads(agents.pi_gate("Ttrial", "r-current")["BOARD_PI_GATE"])
        gate['rules']['card_wait'] = '0.05'
        trunk = 'gh pr comment 12 -R ' + name + ' --body "/trunk merge"'
        outcomes = []

        def run(label, expected, cmd=trunk, *, active_gate=None, call_extra=None):
            selected = active_gate or gate
            call = {"tool": "bash", "input": {"command": cmd}, "cwd": str(repo), **(call_extra or {})}
            env = {**os.environ, "BOARD_PI_GATE": json.dumps(selected)}
            result = subprocess.run(selected['argv'], input=json.dumps(call), env=env, text=True,
                                    capture_output=True, timeout=15)
            assert result.returncode == 0, (label, result.stderr)
            out = json.loads(result.stdout)
            assert out['block'] is expected, (label, out, result.stderr)
            outcomes.append({"case": label, **out})

        # Run the staging hook unchanged, with the same disk evidence and worktrees.
        baseline = base / 'baseline'
        baseline.mkdir()
        for path in agents.RUNTIME_FILES:
            target = baseline / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.check_output(['git', *config.GIT_SAFE, '-C', str(ROOT), 'show', 'fb24bb1337ead3f74b3552a90b730f5872ce54a1:' + path]))
        import hashlib
        legacy = json.loads(json.dumps(gate))
        legacy['argv'][-2] = str(baseline / 'pi_gate.py')
        legacy['argv'][-1] = hashlib.sha256((baseline / 'pi_gate.py').read_bytes()).hexdigest()
        legacy['rules']['expect'] = hashlib.sha256((baseline / 'board/policy.py').read_bytes()).hexdigest()
        for path in legacy['rules']['sha']:
            legacy['rules']['sha'][path] = hashlib.sha256((baseline / path).read_bytes()).hexdigest()
        run("staging-reproduction", True, active_gate=legacy)
        assert policy.command_verdict(trunk, str(repo), own_branches=[branch]).action == 'refuse'
        run("current-thread-run-repo-from-another-worktree", False)
        for mode in ('missing-success', 'error', 'wrong-tool', 'orphan', 'duplicate'):
            log.write_text(native_receipt(mode))
            run('native-pi-' + mode, True)
        log.write_text(receipt)
        usage.unlink()
        run("missing-launch-even-with-caller-branch-list", True,
            call_extra={"own_branches": [branch], "trunk_owner": True, "repo": name})
        usage.write_text(json.dumps(launch) + "\n")
        log.write_text("".join(json.dumps(ev) + "\n" for ev in events if ev.get("type") != "item.completed"))
        run("missing-successful-push", True)
        forged = json.loads(json.dumps(events))
        for event in forged:
            if event.get('type') == 'item.completed' and event.get('item', {}).get('id') == 'push1':
                event['item']['command'] = 'git push origin colleague/foreign'
        log.write_text(''.join(json.dumps(event) + '\n' for event in forged))
        run("forged-completion-command", True)
        log.write_text("".join(json.dumps(ev) + "\n" for ev in events))
        usage.write_text(json.dumps({**launch, "run": "r-old"}) + "\n")
        run("stale-evidence-run", True)
        usage.write_text(json.dumps({**launch, "guessed": True}) + "\n")
        run("guessed-launch", True)
        usage.write_text(json.dumps({**launch, "thread": "Tforeign"}) + "\n")
        run("foreign-thread-evidence", True)
        usage.write_text(json.dumps({**launch, "repo": "other/repo"}) + "\n")
        run("foreign-repository-evidence", True)
        usage.write_text(json.dumps({**launch, "backfilled": True}) + "\n")
        run("backfilled-launch", True)
        usage.write_text(json.dumps(launch) + "\n")
        t['runId'] = 'r-next'
        run("stale-hook-run", True)
        t['runId'] = 'r-current'
        store.state['threads']['Tforeign'] = dict(run='running', runId='r-foreign', cwd=str(repo))
        foreign_gate = json.loads(json.dumps(gate))
        foreign_gate['rules'].update(thread='Tforeign', run='r-foreign')
        run("forged-foreign-thread-hook", True, active_gate=foreign_gate)
        store.state['threads'].pop('Tforeign')
        ownbranches.record("Tforeign", "git switch -c " + branch)
        run("conflicting-thread-claim", True)
        (config.DATA / 'own-branches' / 'Tforeign.json').unlink()
        view['isCrossRepository'] = True
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}}))
        run("fork-pr", True)
        view['isCrossRepository'] = False
        view['statusCheckRollup'][0]['conclusion'] = 'FAILURE'
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}}))
        run("failing-check", True)
        view['statusCheckRollup'][0]['conclusion'] = 'PENDING'
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}}))
        run("pending-check", True)
        view['headRefOid'] = 'invalid'
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}}))
        run("invalid-head", True)
        view['headRefOid'] = head
        view['statusCheckRollup'][0]['conclusion'] = 'SUCCESS'
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}, "check_head": 'b' * 40}))
        run("head-moved-between-reads", True)
        view['mergeable'] = 'CONFLICTING'
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 1}}))
        run("behind-conflicting-base", True)
        view['mergeable'] = 'MERGEABLE'
        view['statusCheckRollup'][0]['conclusion'] = 'SUCCESS'
        fixture.write_text(json.dumps({"view": view, "compare": {"behind_by": 0}}))
        run("unsafe-compound", True, trunk + '; git push --force origin staging')
        run("foreign-force-push", True, 'git push --force origin colleague/foreign')
        run("foreign-delete", True, 'git push origin --delete colleague/foreign')
        git(repo, "config", "remote.origin.pushurl", "https://github.com/other/fork.git")
        run("fork-push-destination", True)
        git(repo, "config", "--unset", "remote.origin.pushurl")
        runtime = Path(gate['argv'][-2]).parent
        helper = runtime / 'board' / 'ghcalls.py'
        helper.write_text(helper.read_text() + '\n# changed\n')
        run("runtime-integrity", True)
        agents.runtime()
        run("valid-after-restoring-evidence", False)
        calls = [json.loads(line) for line in (base / 'gh-calls.jsonl').read_text().splitlines()]
        assert all(args[:2] == ['pr', 'view'] or args[:1] == ['api'] for args in calls)
        print(json.dumps({"outcomes": outcomes, "gh_read_calls": len(calls), "gh_mutations": 0}, indent=2))
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


if __name__ == '__main__':
    trial(sys.argv[1])
