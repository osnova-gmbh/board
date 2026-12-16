"""Independent exact-head review; no Claude or live Board process is started."""
import importlib.util
import json
import pathlib
import subprocess
import sys
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'tests'), str(ROOT)]
if '--shared' in sys.argv:
    import run_tmp
spec = importlib.util.spec_from_file_location('review_settings', ROOT / 'tests/test_settings.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
real = m.agents.claude_args

def inspect(*a, **kw):
    args = real(*a, **kw)
    settings = json.loads(args[args.index('--settings') + 1])
    hooks = settings['hooks']['PreToolUse']
    assert [h['matcher'] for h in hooks] == ['Bash', 'PowerShell', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit']
    for h in hooks:
        cmd = h['hooks'][0]
        for flag in ('--board-home', '--board-port', '--board-data', '--expect', '--expect-ghcalls', '--board-thread', '--board-run'):
            assert flag in cmd['args']
        assert cmd['args'][:2] == ['-I', '-S']
    runtime, _ = m.agents.runtime()
    for source in m.agents.RUNTIME_FILES:
        assert (runtime / source).read_bytes() == (ROOT / source).read_bytes()
    prompt = pathlib.Path(args[args.index('--append-system-prompt-file') + 1]).read_text(encoding='utf-8')
    assert prompt == m.prompts.rules() + '\n\n' + m.prompts.prompt_for('ORCH', a[1])
    assert (m.config.HERE / 'prompts/orchestrator-prompt.md').read_bytes() == (ROOT / 'prompts/orchestrator-prompt.md').read_bytes()
    child = subprocess.run([sys.executable, '-I', '-c', 'import json,sys; print(json.dumps(sys.argv[1:]))', *args], capture_output=True, text=True, check=True)
    assert json.loads(child.stdout) == args
    print(json.dumps(dict(home=str(m.config.HERE), argc=len(args), estimate=sum(len(x)+3 for x in args), utf16_nul=len(subprocess.list2cmdline(args).encode('utf-16-le'))//2+1, prompt_chars=len(prompt), hooks=len(hooks), runtime_files=len(m.agents.RUNTIME_FILES), child='POSIX argv round-trip only')))
    return args

def inline(*a, **kw):
    args = real(*a, **kw)
    i = args.index('--append-system-prompt-file')
    args[i:i+2] = ['--append-system-prompt', pathlib.Path(args[i+1]).read_text(encoding='utf-8')]
    return args

for builder in (inspect, inline):
    test = m.Rules('test_the_orchestrators_command_line_fits_windows')
    test.setUp()
    try:
        with mock.patch.object(m.agents, 'claude_args', builder):
            try:
                test.test_the_orchestrators_command_line_fits_windows()
            except AssertionError as e:
                if builder is not inline:
                    raise
                assert '--append-system-prompt' in str(e)
                print('NEGATIVE CONTROL: inline prompt rejected by original assertion')
            else:
                assert builder is not inline, 'inline mutation escaped detection'
    finally:
        test.tearDown()
