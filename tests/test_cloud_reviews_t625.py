"""Independent reviews use native cloud placement, read-only handover prompts, and strict cloud failover."""
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMP_DATA = Path(tempfile.mkdtemp(prefix='board-cloud-reviews-'))
# This file's board reads these at import. They are put back once it is loaded: pytest imports every test file before it
# runs any, and left set they gave each file imported after this one these settings instead of its own.
_ENV_BEFORE = {key: os.environ.get(key) for key in ('BOARD_DATA', 'BOARD_SETTINGS')}
os.environ['BOARD_DATA'] = str(TEMP_DATA)
os.environ['BOARD_SETTINGS'] = str(TEMP_DATA / 'settings.json')
(TEMP_DATA / 'settings.json').write_text(json.dumps({'default_where': 'cloud'}), encoding='utf-8')

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from fixtures.continuity.stand_in import make_python_cli

for name in list(sys.modules):
    if name == 'board' or name.startswith('board.'):
        del sys.modules[name]

from board import agents, cloud, config, continuity, engines, ownbranches, reviews, store, visual_review

for _key, _value in _ENV_BEFORE.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value
from board.engines import antigravity, antigravity_cloud, codex_cloud
from board.engines.base import RunContext
from board.engines.cloud import ENGINE as CLOUD_ENGINE

assert config.DATA == TEMP_DATA


def _init_git_repo(repo_dir: Path, *, remote: str | None = 'https://github.com/osnova-gmbh/board.git',
                   with_hooks: bool = False) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', *config.GIT_SAFE, 'init', '-q', str(repo_dir)], check=True, capture_output=True)
    for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]:
        subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo_dir), 'config', key, value], check=True)
    (repo_dir / 'README.md').write_text('hello\n', encoding='utf-8')
    if with_hooks:
        (repo_dir / '.githooks').mkdir(exist_ok=True)
        (repo_dir / '.githooks' / 'pre-push').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo_dir), 'add', '.'], check=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo_dir), 'commit', '-q', '-m', 'init'], check=True)
    if remote:
        subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo_dir), 'remote', 'add', 'origin', remote], check=True)
    return repo_dir


def _install_cloud_shims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Build real cross-platform CLI shims so native capability probes run actual subprocesses."""
    bin_dir = tmp_path / 'bin'
    codex_script = tmp_path / 'codex_shim.py'
    codex_script.write_text(
        'import sys\n'
        'if "--help" in sys.argv:\n'
        '    print("usage: codex-exec --cloud --json")\n'
        '    raise SystemExit(0)\n'
        'raise SystemExit(0)\n',
        encoding='utf-8',
    )
    agy_script = tmp_path / 'agy_shim.py'
    agy_script.write_text(
        'import sys\n'
        'args = " ".join(sys.argv[1:])\n'
        'if args == "--version":\n'
        '    print("1.5.30")\n'
        'elif args == "--help":\n'
        '    print("usage: agy --remote-agent")\n'
        'elif args == "acp --help":\n'
        '    print("usage: agy acp --stdio")\n'
        'raise SystemExit(0)\n',
        encoding='utf-8',
    )
    codex_exe = make_python_cli(bin_dir, codex_script, name='codex-exec')
    agy_exe = make_python_cli(bin_dir, agy_script, name='agy')
    monkeypatch.setenv('BOARD_CODEX_CLOUD', codex_exe)
    monkeypatch.setenv('BOARD_AGY', agy_exe)
    if os.name == 'nt' and importlib.util.find_spec('winpty') is None:
        winpty_dir = tmp_path / 'winpty_stub'
        winpty_dir.mkdir(exist_ok=True)
        (winpty_dir / 'winpty.py').write_text('class PtyProcess:\n    pass\n', encoding='utf-8')
        monkeypatch.syspath_prepend(str(winpty_dir))
    codex_cloud._supports.cache_clear()
    antigravity_cloud._supports.cache_clear()
    return {'codex': codex_exe, 'antigravity': agy_exe}


@pytest.fixture
def isolated_board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate BOARD_DATA, SQLite board.db, settings, and in-memory store per test."""
    data_dir = tmp_path / 'board-data'
    for sub in (data_dir, data_dir / 'pending', data_dir / 'decisions', data_dir / 'logs'):
        sub.mkdir(parents=True, exist_ok=True)
    settings_path = tmp_path / 'settings.json'
    # cloud_helper off: planning a Claude cloud run must not start the board's helper with the installed claude CLI;
    # a helper left running kept the test worker from ending (the pre-push run waited on it for good).
    settings_path.write_text(json.dumps({'default_where': 'cloud', 'cloud_helper': False}), encoding='utf-8')
    monkeypatch.setenv('BOARD_DATA', str(data_dir))
    monkeypatch.setenv('BOARD_SETTINGS', str(settings_path))
    monkeypatch.setattr(config, 'DATA', data_dir)
    monkeypatch.setattr(config, 'STATE_FILE', data_dir / 'state.json')
    monkeypatch.setattr(config, 'SETTINGS_FILE', settings_path)
    monkeypatch.setattr(config, 'PENDING', data_dir / 'pending')
    monkeypatch.setattr(config, 'DECISIONS', data_dir / 'decisions')
    monkeypatch.setattr(config, 'LOGS', data_dir / 'logs')
    monkeypatch.setattr(store, 'DECISIONS_LOG', data_dir / 'decisions.jsonl')
    store.load()
    yield data_dir


@pytest.mark.parametrize('engine', ['claude', 'codex', 'antigravity', 'pi'])
@pytest.mark.parametrize('remote', [True, False])
def test_placement(tmp_path: Path, isolated_board: Path, monkeypatch: pytest.MonkeyPatch, engine: str, remote: bool) -> None:
    _install_cloud_shims(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / 'repo', remote='https://github.com/osnova-gmbh/board.git' if remote else None)
    rt = {'id': 'R_PLACE', 'cwd': str(repo), 'engine': engine, 'kind': 'review', 'run': 'idle', 'allowed': []}
    with store.lock:
        store.state['threads'] = {'R_PLACE': rt}
        store.state['messages'] = []
    reviews.place_review('R_PLACE')
    store.save_and_push()

    expect_cloud = remote and engine != 'pi'
    assert bool(rt.get('cloud')) is expect_cloud
    assert agents.read_only(rt)
    assert rt['mode'] == 'plan'
    if expect_cloud:
        assert rt['cloudProvider'] == engine
        assert rt['localReason'] == ''
    else:
        assert rt.get('localReason')

    con = sqlite3.connect(f"file:{isolated_board / 'board.db'}?mode=ro", uri=True)
    try:
        row = con.execute("SELECT body_json FROM threads WHERE display_id = 'R_PLACE'").fetchone()
    finally:
        con.close()
    assert row is not None
    persisted = json.loads(row[0])
    assert bool(persisted.get('cloud')) is expect_cloud
    assert persisted['mode'] == 'plan'
    if expect_cloud:
        assert persisted['cloudProvider'] == engine


@pytest.mark.parametrize('own,expected', [('pi', ['antigravity', 'claude', 'codex']),
                                          ('antigravity', ['claude', 'codex', 'antigravity']),
                                          ('codex', ['antigravity', 'claude', 'codex'])])
def test_visual_order(own: str, expected: list[str]) -> None:
    with patch.object(agents, 'engine_missing', return_value=''), \
         patch.object(continuity, 'is_out', return_value=False), \
         patch.object(continuity, 'model_unavailable', return_value=''), \
         patch.object(continuity, 'order', return_value=['pi', 'codex', 'claude', 'antigravity']):
        assert reviews.review_candidates(own, visual=True) == expected
        assert reviews.review_candidates(own, skip=['antigravity'], visual=True) == [e for e in expected if e != 'antigravity']


def test_gemini_review_args(tmp_path: Path, isolated_board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shims = _install_cloud_shims(tmp_path, monkeypatch)
    assert engines.caps_of('antigravity').review
    repo = _init_git_repo(tmp_path / 'repo', remote=None)
    argv = antigravity.ENGINE.review_args('R_GEM', {'cwd': str(repo), 'mode': 'default'}, 'run1')
    assert argv[0] == shims['antigravity']
    assert argv[argv.index('--mode') + 1] == 'plan'
    assert '--add-dir' in argv
    gate_dir = Path(argv[argv.index('--add-dir') + 1])
    assert (gate_dir / '.agents' / 'hooks.json').is_file()
    assert '--settings' in argv
    settings = json.loads(argv[argv.index('--settings') + 1])
    assert settings == {'permissions': {'allow': [], 'deny': ['write_file(*)', 'write(*)', 'edit(*)']},
                        'trustedWorkspaces': [str(repo)]}
    assert '--disable-slash-commands' not in argv          # agy ignores --mode plan beside it


@pytest.mark.parametrize('path,ui', [('static/board.js', True), ('tests/browser/test_ui.py', True),
                                     ('board/web.py', True), ('board/pagefiles.py', True), ('board/payload.py', True),
                                     ('board/reviews.py', False), ('docs/readme.md', False), ('board/webXpy', False)])
def test_workflow_filter(tmp_path: Path, path: str, ui: bool) -> None:
    # Exercise the actual workflow shell with NUL-delimited git output.
    workflow = (ROOT / '.github/workflows/checks.yml').read_text(encoding='utf-8')
    workflow_config = yaml.safe_load(workflow)
    paths_step = next(step for step in workflow_config['jobs']['lint']['steps'] if step.get('id') == 'paths')
    script = paths_step['run']
    subprocess.run(['git', *config.GIT_SAFE, 'init', str(tmp_path)], check=True, capture_output=True)
    for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]:
        subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'config', key, value], check=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'commit', '--allow-empty', '-m', 'base'], check=True, capture_output=True)
    f = tmp_path / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('change', encoding='utf-8')
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'add', '.'], check=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'commit', '-m', 'change'], check=True, capture_output=True)
    output = tmp_path / 'output'
    output.touch()
    # Windows' PATH may resolve bash to the WSL launcher, and git hooks prepend mingw64/libexec/git-core.
    if os.name == 'nt':
        git_path = Path(shutil.which('git') or 'git').resolve()
        bash = next((str(p / rel) for p in git_path.parents for rel in ('bin/bash.exe', 'usr/bin/bash.exe') if (p / rel).is_file()), 'bash')
    else:
        bash = 'bash'
    result = subprocess.run([bash, '-e', '-c', script], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, 'RUNNER_TEMP': tmp_path.as_posix(), 'GITHUB_OUTPUT': output.as_posix()})
    assert result.returncode == 0, result.stderr + result.stdout
    assert ('ui=true' in output.read_text(encoding='utf-8')) == ui
    assert "needs.lint.outputs.ui == 'true'" in workflow_config['jobs']['ui-gate']['if']
    assert workflow_config['jobs']['lint']['outputs']['ui'] == '${{ steps.paths.outputs.ui }}'


def test_keyframe_fallback() -> None:
    prompt = visual_review.visual_critic_block(['static/board.js'], artifacts={})
    for instruction in ['cannot play WebM natively', 'ffmpeg or Python', 'evenly spaced', 'PNG keyframes', 'motion/timing']:
        assert instruction in prompt


def test_failover_clears_cloud_session(tmp_path: Path, isolated_board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_cloud_shims(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / 'repo')
    parent = {'id': 'P1', 'engine': 'claude', 'cwd': str(repo)}
    rt = {
        'id': 'R1', 'kind': 'review', 'reviewOf': 'P1', 'reviewKind': 'quality', 'engine': 'codex',
        'cloud': True, 'cloudProvider': 'codex', 'cloudSid': 'old-sid', 'cloudPick': 'old-model',
        'cloudModel': 'old-model', 'cloudEnv': 'old-env', 'mode': 'plan', 'run': 'idle',
        'reviewSeen': {'uiFiles': ['static/board.js']},
    }
    msg = {'id': 'm1', 'thread': 'R1', 'state': 'failed', 'text': 'Independent quality review', 'review': 'quality'}
    with store.lock:
        store.state['threads'] = {'P1': parent, 'R1': rt}
        store.state['messages'] = [msg]
    available = frozenset({'claude', 'codex', 'antigravity'})

    assert reviews.engine_fallback('R1', rt, msg, {'kind': 'limit', 'when': 'soon'}, 'codex', available_cloud=available)
    assert rt['cloud'] is True
    assert (rt['engine'], rt['cloudProvider']) == ('antigravity', 'antigravity')
    assert not any(key in rt for key in ['cloudSid', 'cloudPick', 'cloudModel', 'cloudEnv'])
    assert msg['state'] == 'queued' and msg['failoverFrom'] == 'codex'

    # place_review must keep an already-cloud review in the cloud and in read-only plan mode.
    reviews.place_review('R1')
    assert rt['cloud'] is True
    assert (rt['cloudProvider'], rt['mode']) == ('antigravity', 'plan')

    # Second failover stays strictly in the cloud (antigravity -> claude) and never demotes to local or pi.
    msg['state'] = 'failed'
    assert reviews.engine_fallback('R1', rt, msg, {'kind': 'limit', 'when': 'later'}, 'antigravity', available_cloud=available)
    assert rt['cloud'] is True
    assert (rt['engine'], rt['cloudProvider']) == ('claude', 'claude')

    # Once all cloud providers are exhausted, failover returns False rather than falling back to local or paid pi.
    msg['state'] = 'failed'
    assert not reviews.engine_fallback('R1', rt, msg, {'kind': 'limit', 'when': 'later'}, 'claude', available_cloud=available)
    assert rt['cloud'] is True
    assert rt['cloudProvider'] == 'claude'

    store.save_and_push()
    decisions = [json.loads(line) for line in (isolated_board / 'decisions.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    fallbacks = [d for d in decisions if d.get('decision') == 'review-engine-fallback']
    assert [(d['from'], d['to'], d.get('cloud')) for d in fallbacks] == [
        ('codex', 'antigravity', True),
        ('antigravity', 'claude', True),
    ]


@pytest.mark.parametrize('provider', ['claude', 'codex', 'antigravity'])
def test_composed_cloud_review_prompt_is_strictly_readonly(
    tmp_path: Path, isolated_board: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """Exercise full first-turn prompt composition through Cloud.plan_run -> run.json for every cloud adapter."""
    _install_cloud_shims(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / 'repo', with_hooks=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo), 'checkout', '-q', '-b', 'feat/work'], check=True)

    parent = {
        'id': 'P_REV', 'title': 'Cloud review verification', 'goal': 'Verify read-only review prompts.',
        'cwd': str(repo), 'engine': 'claude', 'status': 'working',
    }
    rt = {
        'id': 'R_REV', 'title': 'quality review of P_REV', 'goal': 'independent quality review of P_REV',
        'cwd': str(repo), 'engine': provider, 'kind': 'review', 'reviewOf': 'P_REV', 'reviewKind': 'quality',
        'mode': 'plan', 'cloud': True, 'cloudProvider': provider, 'run': 'idle',
        'reviewSeen': {'pr': 560, 'repo': 'osnova-gmbh/board', 'where': 'PR #560'},
    }
    parent_msg = {'id': 'pm1', 'thread': 'P_REV', 'text': 'Ship the feature', 'answer': 'Opened PR #560', 'state': 'answered'}
    review_msg = {'id': 'rm1', 'thread': 'R_REV', 'text': 'Independent quality review of P_REV', 'review': 'quality', 'state': 'queued'}
    with store.lock:
        store.state['threads'] = {'P_REV': parent, 'R_REV': rt}
        store.state['messages'] = [parent_msg, review_msg]
    ownbranches.record('R_REV', 'git push origin feat/work')

    composed_input = reviews.review_prompt('R_REV', review_msg, 'quality')
    plan = CLOUD_ENGINE.plan_run(RunContext('R_REV', rt, review_msg, f'run-{provider}', composed_input))
    cfg = json.loads(Path(plan.args[-1]).read_text(encoding='utf-8'))
    full_text = str(cfg['text'])

    assert 'This request is read-only: inspect and report only' in full_text
    assert 'Hard limits: no push, merge' in full_text
    for forbidden in (
        'Commit and push your work',
        'one pull request per task',
        'the board merges it for you',
        'Branch: feat/work',
        cloud.PUSH_RULE,
        cloud.MERGE_RULE,
    ):
        assert forbidden not in full_text, f'{provider} read-only prompt leaked {forbidden!r}'
    if provider == 'antigravity':
        assert cfg['read_only'] is True

    # Read-only handover must not mutate .git/config in the repository.
    hooks_cfg = subprocess.run(
        ['git', *config.GIT_SAFE, '-C', str(repo), 'config', '--local', '--get', 'core.hooksPath'],
        capture_output=True, text=True,
    )
    assert hooks_cfg.returncode != 0 or not hooks_cfg.stdout.strip()


def test_normal_cloud_work_handover_keeps_commit_and_push_rules(
    tmp_path: Path, isolated_board: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write-enabled cloud threads keep their commit, push, merge, and hooks handover instructions."""
    _install_cloud_shims(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / 'repo', with_hooks=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo), 'checkout', '-q', '-b', 'feat/work'], check=True)

    wt = {
        'id': 'W1', 'title': 'Implement feature', 'goal': 'Implement feature cleanly.',
        'cwd': str(repo), 'engine': 'claude', 'mode': 'default',
        'cloud': True, 'cloudProvider': 'claude', 'run': 'idle',
    }
    msg = {'id': 'wm1', 'thread': 'W1', 'text': 'Finish implementation', 'state': 'queued'}
    with store.lock:
        store.state['threads'] = {'W1': wt}
        store.state['messages'] = [msg]
    ownbranches.record('W1', 'git push origin feat/work')

    plan = CLOUD_ENGINE.plan_run(RunContext('W1', wt, msg, 'run-work', 'Finish implementation'))
    cfg = json.loads(Path(plan.args[-1]).read_text(encoding='utf-8'))
    full_text = str(cfg['text'])

    assert 'Commit and push your work to the branch' in full_text
    assert 'Branch: feat/work' in full_text
    assert cloud.PUSH_RULE in full_text
    assert cloud.MERGE_RULE in full_text
    hooks_cfg = subprocess.run(
        ['git', *config.GIT_SAFE, '-C', str(repo), 'config', '--local', '--get', 'core.hooksPath'],
        capture_output=True, text=True, check=True,
    )
    assert hooks_cfg.stdout.strip() == '.githooks'


@pytest.mark.parametrize('provider', ['claude', 'codex', 'antigravity'])
def test_first_payload_of_a_new_cloud_thread_carries_the_no_attribution_rule(
    tmp_path: Path, isolated_board: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """A new write-enabled cloud thread of every provider is told: no Co-Authored-By, Claude-Session or generated-by lines."""
    _install_cloud_shims(tmp_path, monkeypatch)
    repo = _init_git_repo(tmp_path / 'repo', with_hooks=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(repo), 'checkout', '-q', '-b', 'feat/work'], check=True)
    wt = {
        'id': 'W_ATTR', 'title': 'Implement feature', 'goal': 'Implement feature cleanly.',
        'cwd': str(repo), 'engine': provider, 'mode': 'default',
        'cloud': True, 'cloudProvider': provider, 'run': 'idle',
    }
    msg = {'id': 'wa1', 'thread': 'W_ATTR', 'text': 'Finish implementation', 'state': 'queued'}
    with store.lock:
        store.state['threads'] = {'W_ATTR': wt}
        store.state['messages'] = [msg]
    ownbranches.record('W_ATTR', 'git push origin feat/work')

    plan = CLOUD_ENGINE.plan_run(RunContext('W_ATTR', wt, msg, f'run-attr-{provider}', 'Finish implementation'))
    text = str(json.loads(Path(plan.args[-1]).read_text(encoding='utf-8'))['text'])

    assert cloud.ATTRIBUTION_RULE in text, provider
    for needle in ('Co-Authored-By:', 'Claude-Session:', 'Generated with', 'never force-push a shared branch'):
        assert needle in cloud.ATTRIBUTION_RULE


def test_no_attribution_rule_is_in_write_payloads_only(tmp_path: Path, isolated_board: Path) -> None:
    """native_text and run_config give the rule to write-enabled threads and not to read-only inspection."""
    repo = _init_git_repo(tmp_path / 'repo')
    t = {'id': 'T_AT', 'title': 'Work', 'cwd': str(repo), 'engine': 'codex', 'mode': 'default'}
    with store.lock:
        store.state['threads'] = {'T_AT': t}
        store.state['messages'] = [{'id': 'm1', 'thread': 'T_AT', 'text': 'Work', 'state': 'queued'}]
    assert cloud.ATTRIBUTION_RULE in cloud.native_text('T_AT', t, 'Work', session_id='', read_only=False)
    assert cloud.ATTRIBUTION_RULE in cloud.native_text('T_AT', t, 'Work', session_id='sid', read_only=False)
    assert cloud.ATTRIBUTION_RULE not in cloud.native_text('T_AT', t, 'Work', session_id='', read_only=True)


def test_native_text_explicit_readonly_suppresses_handover_push_instructions(
    tmp_path: Path, isolated_board: Path
) -> None:
    """Even if a caller passes read_only=True explicitly to native_text, handover omits commit/push text."""
    repo = _init_git_repo(tmp_path / 'repo')
    t = {'id': 'T_RO', 'title': 'Inspect', 'cwd': str(repo), 'engine': 'codex', 'mode': 'default'}
    with store.lock:
        store.state['threads'] = {'T_RO': t}
        store.state['messages'] = [{'id': 'm1', 'thread': 'T_RO', 'text': 'Inspect repo', 'state': 'queued'}]
    text = cloud.native_text('T_RO', t, 'Inspect repo', session_id='', read_only=True)
    assert 'This request is read-only: inspect and report only' in text
    assert 'Commit and push your work' not in text
    assert cloud.PUSH_RULE not in text
    assert cloud.MERGE_RULE not in text
