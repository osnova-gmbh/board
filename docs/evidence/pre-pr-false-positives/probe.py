"""Reproduce benign pre-PR selection and actual CLI costs in a disposable local clone.

Run with the project's development tools on PATH. Never mutates the source checkout.
"""
from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time

SAFE = ['-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null',
        '-c', 'diff.external=', '-c', 'core.pager=cat', '-c', 'submodule.recurse=false',
        '-c', 'status.submoduleSummary=false', '-c', 'gpg.program=false',
        '-c', 'core.sshCommand=false', '-c', 'credential.helper=', '--no-pager']
SCENARIOS = {
    'baseline': None,
    'docs_unique': ('docs/probe-latency.md', '# Latency notes\n'),
    'docs_collision': ('docs/cloud.py.md', '# Latency notes\n'),
    'docs_skill': ('docs/probe/SKILL.md', '# Local documentation\n'),
    'script_helper': ('scripts/probe_latency_helper.py', '"""Standalone helper, no application imports."""\n'),
    'web_comment': ('board/web.py', '\n# Clarify handler documentation.\n'),
    'route_comment': ('board/web.py', None),
    'payload_docstring': ('board/payload.py', None),
    'private_helper': ('board/payload.py', None),
    'static_comment': ('static/board.js', '\n// Clarify browser documentation.\n'),
    'store_comment': ('board/store.py', '\n# Clarify persistence documentation.\n'),
    'cache_ignored': ('.mypy_cache/probe.json', '{}\n'),
    'cache_coverage': ('.coverage', 'probe cache artifact\n'),
    'cache_manifest': ('test-results/manifest.json', '{}\n'),
    'cache_report': ('playwright-report/index.html', '<!-- generated report -->\n'),
    'cache_pyc': ('probe.pyc', 'probe bytecode artifact\n'),
}


def git(root, *args):
    return subprocess.check_output(['git', *SAFE, *args], cwd=root, text=True).strip()


def execute(cmd, root, log, timeout, env=None):
    """Record real output and whole-process wall time; timeout kills the process group."""
    start = time.monotonic()
    with log.open('w') as stream:
        proc = subprocess.Popen(cmd, cwd=root, stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=True, env=env)
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    return {'command': cmd, 'seconds': round(time.monotonic() - start, 3),
            'exit_code': proc.returncode, 'timeout': timed_out, 'log': log.name}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--revision', default='768541c5c2942f581ba702aeaddd33663a4a7fc6')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--browser-component-only', action='store_true',
                        help='Measure selected browser batch independently of static/unit failures.')
    parser.add_argument('--scenarios', nargs='+', choices=list(SCENARIOS), default=list(SCENARIOS))
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    clone = out / 'clone'
    if clone.exists():
        parser.error('output clone already exists; choose a fresh --out')
    subprocess.run(['git', *SAFE, 'clone', '--no-hardlinks', '--no-checkout', str(args.repo.resolve()), str(clone)], check=True)
    git(clone, 'checkout', '--detach', args.revision)
    # Some real tests derive repository identity from origin; preserve the configured URL.
    git(clone, 'remote', 'set-url', 'origin', git(args.repo.resolve(), 'remote', 'get-url', 'origin'))
    git(clone, 'update-ref', 'refs/remotes/origin/main', args.revision)
    spec = importlib.util.spec_from_file_location('measured_pre_pr', clone / 'scripts/pre_pr_check.py')
    if spec is None or spec.loader is None:
        raise RuntimeError('cannot import measured gate')
    gate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gate
    spec.loader.exec_module(gate)
    metadata = {'revision': git(clone, 'rev-parse', 'HEAD'), 'python': sys.version,
                'platform': platform.platform(), 'cpu_count': os.cpu_count(),
                'xdist_workers': os.getenv('PYTEST_XDIST_AUTO_NUM_WORKERS'),
                'chromium_available': gate.playwright_chromium_available(),
                'method': 'Serial scenarios; shared warm tool caches; default 60-file cap; actual processes, no mocks.',
                'browser_component_only': args.browser_component_only,
                'timeout_seconds': args.timeout, 'scenarios': args.scenarios}
    rows = []
    for name in args.scenarios:
        git(clone, 'reset', '--hard', args.revision)
        # Only disposable clone; preserve ignored tool caches for representative warm runs.
        git(clone, 'clean', '-fd')
        edit = SCENARIOS[name]
        if edit:
            rel, content = edit
            path = clone / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            before = path.read_text() if path.exists() else ''
            if name == 'route_comment':
                anchor = '        elif url.path == \"/api/health\":\n'
                content = before.replace(anchor, anchor + '            # Explain the health response.\n', 1)
            elif name == 'payload_docstring':
                content = before.replace('The live updates:', 'The current live updates:', 1)
            elif name == 'private_helper':
                content = before.replace('    return json.dumps(x, separators=(",", ":"))',
                                         '    encoded = json.dumps(x, separators=(",", ":"))\n    return encoded', 1)
            else:
                content = before + content
            if content == before:
                raise RuntimeError(f'{name}: edit did not apply')
            path.write_text(content)
            (out / f'{name}.edit.json').write_text(json.dumps({'path': rel, 'before': before, 'after': content}, indent=2) + '\n')
        diff = gate.collect_diff_text(clone, args.revision)
        (out / f'{name}.diff').write_text(diff)
        discovery_start = time.monotonic()
        discovery = gate.discover_affected_tests(clone, args.revision)
        row = {'scenario': name, 'discovery': dataclasses.asdict(discovery),
               'discovery_seconds': round(time.monotonic() - discovery_start, 3),
               'working_tree_clean_before': gate.working_tree_clean(clone)}
        base_cmd = [sys.executable, '-I', 'scripts/pre_pr_check.py', '--base', 'origin/main']
        row['list'] = execute([*base_cmd, '--list'], clone, out / f'{name}.list.log', args.timeout)
        if args.browser_component_only:
            if not discovery.browser_tests:
                raise RuntimeError(f'{name}: no browser component selected')
            base_cmd = [sys.executable, '-m', 'pytest', *discovery.browser_tests, '-q', '-p', 'no:cacheprovider']
        row['gate'] = execute(base_cmd, clone, out / f'{name}.gate.log', args.timeout,
                              env=gate._child_env(clone) if args.browser_component_only else None)
        row['working_tree_clean_after'] = gate.working_tree_clean(clone)
        row['pass_cache_present'] = gate.pass_cache_path(clone).exists()
        row['pass_cache_written'] = 'Recorded pass cache' in (out / f'{name}.gate.log').read_text()
        # Only test real pass-cache hits produced by a successful baseline, never fabricate a pass.
        if not args.browser_component_only and (name.startswith('cache_') or name == 'baseline'):
            # Selected tests can remove generated artifacts; restore the exact probe before --cached.
            if edit:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
            row['cached_working_tree_clean_before'] = gate.working_tree_clean(clone)
            row['cached'] = execute([*base_cmd, '--cached'], clone, out / f'{name}.cached.log', args.timeout)
        else:
            row['cached'] = None
        rows.append(row)
        (out / 'results.json').write_text(json.dumps({'metadata': metadata, 'rows': rows}, indent=2) + '\n')
        print(name, len(discovery.test_files), 'unit', len(discovery.browser_tests), 'browser', row['gate'], flush=True)
    git(clone, 'reset', '--hard', args.revision)
    git(clone, 'clean', '-fd')
    (out / 'final-status.txt').write_text(git(clone, 'status', '--porcelain') + '\n')


if __name__ == '__main__':
    main()
