"""Live Markdown rendering through Board's real disk, HTTP, Chat and Screens."""
import json
import os

import pytest
from playwright.sync_api import expect, sync_playwright

from test_ui_e2e import OUT, build, capture, server

MARKDOWN = r'''# Compact heading
## Section
### Detail
#### Small detail

**bold** *italic* _also italic_ ~~removed~~ foo_bar_baz `inline`

**bold with *nested italic*** and *italic with **nested bold*** and ***both***

C:\_cache\report.txt https://example.com/_asset_/report

- first item
  continuation
  3. nested item
     + deep item
- second item

> quoted text
> - quoted list

---

```python
print("safe <script>")
# abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz
```

| Left | Center | Right |
| :--- | :---: | ---: |
| **cell** | middle | 12 |

[source](board/web.py#L67) #T509 [web](https://example.com)
<script>window.markdownXss=1</script>
[bad](javascript:alert(1)) <img src=x onerror="window.markdownXss=2">
'''


def assert_markdown(scope):
    expect(scope.locator('.md-h1')).to_have_text('Compact heading')
    expect(scope.locator('.md-h4')).to_have_text('Small detail')
    expect(scope.locator('em')).to_have_count(5)
    expect(scope.locator('b > em').first).to_have_text('nested italic')
    expect(scope.locator('em > b')).to_have_text('nested bold')
    expect(scope.locator('[data-fpath]')).to_contain_text(['C:\\_cache\\report.txt', 'source'])
    expect(scope.locator('a[href="https://example.com/_asset_/report"]')).to_have_text('https://example.com/_asset_/report')
    expect(scope.locator('del')).to_have_text('removed')
    expect(scope.locator('ul ol ul li')).to_contain_text('deep item')
    expect(scope.locator('blockquote li')).to_contain_text('quoted list')
    expect(scope.locator('pre code')).to_contain_text('print("safe <script>")')
    assert scope.locator('pre').evaluate('(el)=>getComputedStyle(el).whiteSpace === "pre" && el.scrollWidth > el.clientWidth')
    expect(scope.locator('th.md-align-center')).to_have_text('Center')
    expect(scope.locator('td.md-align-right')).to_have_text('12')
    expect(scope.locator('td.md-align-right')).to_be_visible()
    assert scope.locator('td.md-align-right').evaluate('(el)=>getComputedStyle(el).textAlign') == 'right'
    expect(scope.locator('[data-fpath="board/web.py#L67"]')).to_have_text('source')
    expect(scope.locator('[data-go="T509"]')).to_have_text('#T509')
    expect(scope.locator('script,img,[href^="javascript:"]')).to_have_count(0)
    expect(scope).to_contain_text('foo_bar_baz')


@pytest.mark.parametrize('width', [1440, 390])
def test_live_markdown(tmp_path, width):
    data = tmp_path / 'data'
    build(data)
    source = tmp_path / 'board' / 'web.py'
    source.parent.mkdir()
    source.write_text(''.join(f'# source line {n}\n' for n in range(1, 81)))
    path = data / 'state.json'
    state = json.loads(path.read_text())
    state['threads'] = {k: v for k, v in state['threads'].items() if k in ('ORCH', 'T509')}
    state['permissions'] = []
    state['messages'] = [dict(id='markdown', thread='T509', state='answered', at='2026-01-01T00:00:00Z',
                              answeredAt='2026-01-01T00:01:00Z', text='# Request\n\n- Render this report', title='Markdown report',
                              summary=MARKDOWN, answer=MARKDOWN),
                         dict(id='reply', thread='T509', state='steered', at='2026-01-01T00:02:00Z',
                              text='A follow-up', reply=MARKDOWN)]
    state['threads']['T509'].update(title='Markdown verification', needs='Review the formatted answer', run='idle', cwd=str(tmp_path))
    path.write_text(json.dumps(state))
    OUT.mkdir(parents=True, exist_ok=True)
    with server(data) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM'))
        context = browser.new_context(base_url=url, viewport={'width': width, 'height': 1000},
                                      record_video_dir=OUT / 'markdown-videos')
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto('/')
        page.locator('[data-t="T509"] .row-name').click()
        if page.locator('#scr-feed').is_visible():
            page.locator('#panel-view').click()
        for dark in (False, True):
            page.locator('html').evaluate('(el, dark) => el.classList.toggle("dark", dark)', dark)
            summary = page.locator('#conv .sum-body')
            palette = summary.evaluate("""el => { const s=getComputedStyle(el); return ['ink','muted','paper'].map(k=>s.getPropertyValue('--'+k).trim()); }""")
            def luminance(color):
                values = [int(color[n:n+2], 16)/255 for n in (1, 3, 5)]
                values = [v/12.92 if v <= .04045 else ((v+.055)/1.055)**2.4 for v in values]
                return sum(v*w for v, w in zip(values, [.2126, .7152, .0722], strict=True))
            for color in palette[:2]:
                fg, bg = luminance(color), luminance(palette[2])
                assert (max(fg, bg)+.05)/(min(fg, bg)+.05) >= 4.5

            expect(page.locator('#conv .user .md-h1')).to_have_text('Request')
            assert_markdown(summary)
            file_link = summary.locator('[data-fpath="board/web.py#L67"]')
            expect(file_link).to_have_attribute('data-fok', '1')
            file_link.click()
            expect(page.locator('#fv')).to_be_visible()
            expect(page.locator('#fv-body')).to_contain_text('# source line 67')
            page.locator('#fv-x').click()
            summary.locator('[data-go="T509"]').click()
            expect(page.locator('[data-t="T509"]')).to_have_attribute('aria-selected', 'true')
            assert_markdown(page.locator('#conv [data-mid="reply"]'))
            detail = page.locator('#conv details.full')
            detail.locator('summary').click()
            assert_markdown(detail)
            capture(page, [], f'markdown-chat-{width}-{dark}.png', 'Markdown Chat')
            detail.locator('summary').click()
            page.locator('#panel-view').click()
            card = page.locator('#scr-feed section[data-key]').filter(has=page.locator('[data-scr-open="T509"]'))
            # The selected thread may follow the orchestrator in the feed.
            card.scroll_into_view_if_needed()
            # The preview is intentionally bounded; inspect its complete DOM separately.
            expect(card.locator('.scr-body .md-h1')).to_have_text('Compact heading')
            assert card.locator('.scr-body').evaluate('(el)=>el.clientHeight <= parseFloat(getComputedStyle(el).fontSize)*17+1')
            if card.locator('.scr-full').get_attribute('open') is None:
                card.locator('.scr-full > summary').click()
            expect(card.locator('.scr-fulltext')).to_be_visible()
            assert_markdown(card.locator('.scr-fulltext'))
            capture(page, [], f'markdown-screens-{width}-{dark}.png', 'Markdown Screens')
            # SSE updates can replace card children while Playwright waits for a
            # captured ElementHandle to stabilize. Resolve and scroll atomically.
            card.locator('.scr-fulltext .md-t').evaluate(
                "el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
            capture(page, [], f'markdown-table-{width}-{dark}.png', 'Markdown code and table')
            assert page.evaluate('window.markdownXss') is None
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            card.locator('[data-scr-open="T509"]').click()
        assert not errors
        context.close()
        browser.close()
