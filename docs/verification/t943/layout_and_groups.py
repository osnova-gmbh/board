"""Additional local acceptance: genuine delayed upload loads and batch grouping.

Run explicitly with pytest; this evidence harness changes no product code.
"""
# ruff: noqa: S101 -- acceptance harness assertions
import importlib.metadata
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tests' / 'browser'))
from test_ui_e2e import capture, server  # noqa: E402
from scale_state_500 import build  # noqa: E402

OUT = Path(os.environ['BOARD_UAT_OUT'])


def chat_seed(data):
    build(data)
    p = data / 'state.json'
    state = json.loads(p.read_text())
    state['threads'] = {tid: state['threads'][tid] for tid in ('ORCH', 'T1')}
    state['permissions'] = []
    state['messages'] = [dict(id=f'long{i:02}', thread='T1', state='answered',
        at=f'2026-01-01T12:{i // 60:02}:{i % 60:02}Z', text=f'Question {i}',
        title=f'Result {i}', answer=f'Answer {i}. ' + 'Detailed report. ' * 250) for i in range(65)]
    uploads = data / 'uploads' / 'T1'
    uploads.mkdir(parents=True)
    for name in ('late-bottom.png', 'late-reading.png'):
        image = Image.new('RGB', (160, 110), '#dae7d2')
        ImageDraw.Draw(image).text((8, 40), name, fill='#23452e')
        image.save(uploads / name)
    state['messages'][-1]['text'] += ''.join(f'\n[attached: {uploads / name}]' for name in ('late-bottom.png', 'late-reading.png'))
    p.write_text(json.dumps(state))


def group_seed(data):
    threads = {'ORCH': dict(id='ORCH', kind='orch', title='Orchestrator', status='need', run='idle', driver='board')}
    messages = []
    for i in range(1, 6):
        tid = f'T{i}'
        threads[tid] = dict(id=tid, title=f'Review export {i}', status='need', run='idle', driver='board',
            complete=True, updated=f'2026-01-02T10:0{i}:00Z')
        messages.append(dict(id=f'm{i}', thread=tid, state='answered', at=f'2026-01-01T10:0{6-i}:00Z',
            title=f'Export {i} ready', summary='Totals verified',
            answer='All rows matched.\nDONE: Verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes'))
    threads['T2']['pinned'] = '2026-01-01T12:00:00Z'
    for tid, batch in [('T1', 'alpha'), ('T5', 'alpha'), ('T3', 'beta'), ('T4', 'beta')]:
        threads[tid]['batch'] = batch
    (data / 'state.json').write_text(json.dumps(dict(threads=threads, messages=messages, permissions=[],
        orchRounds={'on': False}, batches={'alpha': {'topic': 'Alpha exports'}, 'beta': {'topic': 'Beta exports'}})))


def stats(conv):
    return conv.evaluate('(c)=>({top:c.scrollTop,height:c.clientHeight,scroll:c.scrollHeight,paneTop:c.getBoundingClientRect().top,gap:c.scrollHeight-c.clientHeight-c.scrollTop})')


@pytest.mark.parametrize('width', [1440, 390])
@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_late_images_and_grouped_screens(tmp_path, width, theme):
    combo = f'{width}-{theme}'
    dest = OUT / combo
    dest.mkdir(parents=True, exist_ok=True)
    report = dict(revision=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        width=width, theme=theme, python=sys.version, playwright=importlib.metadata.version('playwright'), results=[])
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get('BOARD_CHROMIUM'))
            report['chromium'] = browser.version
            for phase, seed, exercise in [('layout', chat_seed, late_images), ('groups', group_seed, grouped_screens)]:
                data = tmp_path / phase
                data.mkdir()
                seed(data)
                with server(data) as (url, log):
                    ctx = browser.new_context(base_url=url, viewport={'width': width, 'height': 844 if width == 390 else 900},
                        record_video_dir=str(dest / phase), record_video_size={'width': width, 'height': 844 if width == 390 else 900})
                    ctx.add_init_script(f"localStorage.setItem('theme', '{theme}'); localStorage.setItem('board.view', '{'chat' if phase == 'layout' else 'screens'}')")
                    page = ctx.new_page()
                    errors = []
                    page.on('pageerror', lambda e, errors=errors: errors.append(str(e)))
                    page.on('console', lambda m, errors=errors: errors.append(m.text) if m.type == 'error' else None)
                    report[phase] = dict(url=url, settings=json.loads((data / 'settings.json').read_text()))
                    try:
                        exercise(page, report, dest, url)
                        assert not errors, errors
                        report['results'].append(dict(name=phase + ': browser console clean', result='pass'))
                    except Exception as exc:
                        report['results'].append(dict(name=phase + ': phase failed', result='FAIL', error=str(exc)))
                        shot(page, dest, phase + '-failure')
                        raise
                    finally:
                        video = page.video
                        ctx.close()
                        video.save_as(dest / f'video-{phase}.webm')
                        video.delete()
                    report['results'].append(dict(name=phase + ': server log clean', result='pass'))
                    (dest / f'{phase}-stderr.log').write_text(log.read_text())
            browser.close()
    finally:
        (dest / 'results.json').write_text(json.dumps(report, indent=2))


def passed(report, name, **detail):
    report['results'].append(dict(name=name, result='pass', **detail))


def shot(page, dest, name):
    # Use the repository's screenshot helper and format conventions.
    capture(page, [], str(dest / (name + '.png')), name)


def late_images(page, report, dest, url):
    held = {}
    def delay(route):
        held[route.request.url.rsplit('/', 1)[-1]] = route
    # Delay only the real upload requests. No fulfilled/faked response or DOM insertion.
    page.route('**/uploads/T1/*.png', delay)
    page.goto('/#T1', wait_until='domcontentloaded')
    conv = page.locator('#conv')
    expect(conv).to_contain_text('Question 64')
    expect(conv.locator('.att img')).to_have_count(2)
    page.wait_for_function("()=>{const c=document.querySelector('#conv');return c.scrollTop>0&&Math.abs(c.scrollHeight-c.clientHeight-c.scrollTop)<=1}")
    expect(page.locator('html')).to_have_class(re.compile('dark')) if report['theme'] == 'dark' else expect(page.locator('html')).not_to_have_class(re.compile('dark'))
    assert set(held) == {'late-bottom.png', 'late-reading.png'}, held
    initial = stats(conv)
    assert conv.locator('.att img').evaluate_all('xs=>xs.every(x=>!x.complete&&x.naturalHeight===0)')
    shot(page, dest, 'late-before-load')
    page.wait_for_timeout(500)
    with page.expect_response('**/uploads/T1/late-bottom.png') as response:
        held.pop('late-bottom.png').continue_()
    assert response.value.status == 200 and response.value.body().startswith(b'\x89PNG')
    page.wait_for_function("()=>document.querySelector('img[src$=\"late-bottom.png\"]').naturalHeight===110")
    page.wait_for_function("()=>{const c=document.querySelector('#conv');return Math.abs(c.scrollHeight-c.clientHeight-c.scrollTop)<=1}")
    after = stats(conv)
    assert after['scroll'] > initial['scroll'] + 70, (initial, after)
    passed(report, 'late real upload load increases chat height and follows bottom', before=initial, after=after, http=200)
    shot(page, dest, 'late-bottom-followed')
    # A real wheel gesture establishes the reader's upward scroll intent.
    conv.hover()
    page.mouse.wheel(0, -900)
    page.wait_for_timeout(500)
    reading = stats(conv)
    assert reading['gap'] > 500, reading
    anchor = conv.evaluate_handle('''c=>{const b=c.getBoundingClientRect(),r=document.caretRangeFromPoint(b.left+b.width/2,b.top+b.height/2);if(!r)throw Error('no visible text anchor');r.setEnd(r.startContainer,Math.min(r.startOffset+1,r.startContainer.length));return r}''')
    anchor_before = anchor.evaluate('r=>({y:r.getBoundingClientRect().top,text:r.startContainer.textContent.slice(r.startOffset,r.startOffset+32)})')
    shot(page, dest, 'late-reading-before')
    with page.expect_response('**/uploads/T1/late-reading.png') as response:
        held.pop('late-reading.png').continue_()
    assert response.value.status == 200 and response.value.body().startswith(b'\x89PNG')
    page.wait_for_function("()=>document.querySelector('img[src$=\"late-reading.png\"]').naturalHeight===110")
    page.wait_for_timeout(500)
    kept = stats(conv)
    assert kept['scroll'] > reading['scroll'] + 70, (reading, kept)
    anchor_after = anchor.evaluate('r=>({y:r.getBoundingClientRect().top,text:r.startContainer.textContent.slice(r.startOffset,r.startOffset+32)})')
    assert anchor_after['text'] == anchor_before['text'] and abs((anchor_after['y'] - kept['paneTop']) - (anchor_before['y'] - reading['paneTop'])) <= 1, (anchor_before, anchor_after, reading, kept)
    assert kept['gap'] > 500, kept
    passed(report, 'late real upload load preserves visible text while reading upward', before=reading, after=kept, anchor_before=anchor_before, anchor_after=anchor_after, http=200)
    shot(page, dest, 'late-reading-preserved')


def grouped_screens(page, report, dest, url):
    page.goto('/#T2')
    rows = page.locator('#rows tr[data-t]')
    feed = page.locator('#scr-feed')
    dock = page.locator('#scr-actions')
    def order(expected=None):
        page.wait_for_function("""()=>{const r=[...document.querySelectorAll('#rows tr[data-t]')].map(e=>e.dataset.t),c=[...document.querySelectorAll('#scr-feed [data-scr-open]')].map(e=>e.dataset.scrOpen);return r.length&&JSON.stringify(r)===JSON.stringify(c)}""")
        got = rows.evaluate_all('xs=>xs.map(x=>x.dataset.t)')
        if expected is not None:
            assert got == expected, got
        return got
    def active(tid):
        expect(dock).to_have_attribute('data-key', re.compile(rf'^{tid}\|'))
        expect(feed.locator(f'[data-scr-open="{tid}"]')).to_be_in_viewport()
    def pin(on):
        response = page.request.post('/api/pin', headers={'Origin': url}, data={'thread': 'T4', 'on': on})
        assert response.status == 200, response.text()
    expect(rows).to_have_count(6)
    ungrouped = order(['ORCH', 'T2', 'T5', 'T4', 'T3', 'T1'])
    page.locator('#group-batches').click()
    grouped = order(['ORCH', 'T2', 'T5', 'T1', 'T4', 'T3'])
    passed(report, 'grouping changes table order; Screens matches actual pinned/grouped rows', ungrouped=ungrouped, grouped=grouped)
    shot(page, dest, 'grouped-table-order')
    feed.press('ArrowRight')
    active('T5')
    pin(True)
    pinned = order(['ORCH', 'T2', 'T4', 'T3', 'T5', 'T1'])
    active('T5')
    shot(page, dest, 'grouped-sse-preserved')
    pin(False)
    order(grouped)
    active('T5')
    passed(report, 'real SSE pin/unpin reorders grouped table without changing active card T5', pinned=pinned)
    for cur, nxt in [('T5', 'T1'), ('T1', 'T4')]:
        active(cur)
        with page.expect_response('**/api/status') as response:
            dock.get_by_role('button', name='accept', exact=True).click()
        assert response.value.status == 200, response.value.text()
        expect(page.locator(f'#rows [data-t="{cur}"]')).to_have_count(0)
        order()
        active(nxt)
    page.wait_for_timeout(700)
    active('T4')
    state = page.request.get('/api/state').json()
    assert [state['threads'][t]['status'] for t in ('T5', 'T1', 'T4')] == ['done', 'done', 'need']
    passed(report, 'real accepts follow grouped successors T5 -> T1 -> T4', after=order())
    shot(page, dest, 'grouped-accept-advance')
    page.locator('[data-f="done"]').click()
    expect(page.locator('[data-batch-toggle="alpha"]')).to_have_attribute('aria-expanded', 'false')
    folded = order(['ORCH'])
    page.locator('[data-batch-toggle="alpha"]').click()
    unfolded = order()
    assert set(unfolded) == {'ORCH', 'T1', 'T5'}, unfolded
    page.locator('#rows [data-t="T1"] .row-name').click()
    active('T1')
    page.reload()
    expect(page.locator('#group-batches')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('[data-batch-toggle="alpha"]')).to_have_attribute('aria-expanded', 'true')
    assert order() == unfolded
    active('T1')
    passed(report, 'Done filter excludes folded batch members; unfold and reload preserve table/card order', folded=folded, unfolded=unfolded)
    shot(page, dest, 'grouped-done-reload')
