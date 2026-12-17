"""Independent reviews use native cloud placement and retain read-only execution."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
os.environ['BOARD_DATA'] = tempfile.mkdtemp(prefix='board-t625-')
sys.path.insert(0, str(ROOT))
for name in list(sys.modules):
    if name == 'board' or name.startswith('board.'):
        del sys.modules[name]
from board import agents, config, continuity, engines, reviews, store
from board.engines import antigravity


@pytest.mark.parametrize('engine', ['claude', 'codex', 'antigravity'])
@pytest.mark.parametrize('remote', [True, False])
def test_placement(tmp_path, engine, remote):
    subprocess.run(['git', *config.GIT_SAFE, 'init', str(tmp_path)], check=True, capture_output=True)
    if remote:
        subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'remote', 'add', 'origin',
                        'https://github.com/example/repo.git'], check=True)
    rt = dict(cwd=str(tmp_path), engine=engine, kind='review', run='idle', allowed=[])
    store.state.update(threads={'R': rt}, messages=[])
    with patch.object(config, 'setting', side_effect=lambda k, d=None: d), \
         patch('board.engines.codex_cloud.missing', return_value=''), \
         patch('board.engines.antigravity_cloud.missing', return_value=''):
        reviews.place_review('R')
    assert bool(rt.get('cloud')) == (remote and engine != 'pi')
    assert agents.read_only(rt)
    if rt.get('cloud'):
        assert rt['cloudProvider'] == engine


@pytest.mark.parametrize('own,expected', [('pi', ['antigravity', 'claude', 'codex']),
                                        ('antigravity', ['claude', 'codex', 'antigravity']),
                                        ('codex', ['antigravity', 'claude', 'codex'])])
def test_visual_order(own, expected):
    with patch.object(agents, 'engine_missing', return_value=''), \
         patch.object(continuity, 'is_out', return_value=False), \
         patch.object(continuity, 'model_unavailable', return_value=''), \
         patch.object(continuity, 'order', return_value=['pi', 'codex', 'claude', 'antigravity']):
        assert reviews.review_candidates(own, visual=True) == expected
        assert reviews.review_candidates(own, skip=['antigravity'], visual=True) == [e for e in expected if e != 'antigravity']


def test_gemini_review_args(tmp_path):
    assert engines.caps('antigravity').review
    subprocess.run(['git', *config.GIT_SAFE, 'init', '-q', str(tmp_path)], check=True)
    with patch.object(config, 'agy_command', return_value='agy'), patch.object(antigravity, 'gate', return_value='/tmp/hook'):
        argv = antigravity.ENGINE.review_args('R', {'cwd': str(tmp_path), 'mode': 'default'}, 'run')
    assert argv[argv.index('--mode') + 1] == 'plan'
    assert '--settings' in argv
    settings = json.loads(argv[argv.index('--settings') + 1])
    assert settings == {'permissions': {'allow': [], 'deny': []}, 'trustedWorkspaces': [str(tmp_path)]}


@pytest.mark.parametrize('path,ui', [('static/board.js', True), ('tests/browser/test_ui.py', True),
                                   ('board/web.py', True), ('board/pagefiles.py', True), ('board/payload.py', True),
                                   ('board/reviews.py', False), ('docs/readme.md', False), ('board/webXpy', False)])
def test_workflow_filter(tmp_path, path, ui):
    # Exercise the actual workflow shell with NUL-delimited git output.
    workflow = (ROOT / '.github/workflows/checks.yml').read_text()
    workflow_config = yaml.safe_load(workflow)
    paths_step = next(step for step in workflow_config['jobs']['lint']['steps'] if step.get('id') == 'paths')
    script = paths_step['run']
    subprocess.run(['git', *config.GIT_SAFE, 'init', str(tmp_path)], check=True, capture_output=True)
    for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]:
        subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'config', key, value], check=True)
    subprocess.run(['git', *config.GIT_SAFE, '-C', str(tmp_path), 'commit', '--allow-empty', '-m', 'base'], check=True, capture_output=True)
    f = tmp_path / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text('change')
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
    assert ('ui=true' in output.read_text()) == ui
    assert "needs.lint.outputs.ui == 'true'" in workflow_config['jobs']['ui-gate']['if']
    assert workflow_config['jobs']['lint']['outputs']['ui'] == '${{ steps.paths.outputs.ui }}'


def test_keyframe_fallback():
    from board import visual_review
    prompt = visual_review.visual_critic_block(['static/board.js'], artifacts={})
    for instruction in ['cannot play WebM natively', 'ffmpeg or Python', 'evenly spaced', 'PNG keyframes', 'motion/timing']:
        assert instruction in prompt


def test_failover_clears_cloud_session() -> None:
    parent = dict(engine='claude', cwd='/tmp')
    rt = dict(kind='review', reviewOf='P', reviewKind='quality', engine='codex', cloud=True,
              cloudProvider='codex', cloudSid='old', cloudPick='old-model', cloudModel='old-model', cloudEnv='old-env',
              reviewSeen={'uiFiles': ['static/board.js']})
    store.state.update(threads={'P': parent, 'R': rt}, messages=[])
    with patch('board.engines.antigravity_cloud.missing', return_value=''), \
         patch.object(continuity, 'order', return_value=[]):
        assert reviews.engine_fallback('R', rt, {'state': 'error'}, None, 'codex')
    assert rt['cloud'] is True
    assert (rt['engine'], rt['cloudProvider']) == ('antigravity', 'antigravity')
    assert not any(key in rt for key in ['cloudSid', 'cloudPick', 'cloudModel', 'cloudEnv'])
    # place_review must keep an already-cloud review in the cloud (never demote to local)
    reviews.place_review('R')
    assert rt['cloud'] is True
    assert (rt['cloudProvider'], rt['mode']) == ('antigravity', 'plan')


def test_claude_cloud_review_has_no_push_instruction():
    from board import cloud
    rt = dict(engine='claude', kind='review', mode='plan', cwd='/tmp', title='review')
    with patch.object(cloud, 'repos', return_value=['https://github.com/example/repo']):
        payload = cloud.run_config('R', rt, 'Inspect changes')
    assert 'read-only' in payload['text']
    assert cloud.PUSH_RULE not in payload['text']
    assert cloud.MERGE_RULE not in payload['text']
