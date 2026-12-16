"""Answer controls and bottom-row menus on the shipped page and real Board server."""
import os
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from http_board import HTTPBoard


class AnswerControls(HTTPBoard):
    def prepare_seed(self, seed):
        seed['threads']['ORCH']['options'] = [
            {'label': 'keep check-ins going', 'text': 'Keep check-ins going.'},
            {'label': 'check the architecture', 'text': 'Check the architecture.'},
        ]
        seed['messages'] = [{'id': 'answer-controls', 'thread': 'ORCH', 'text': 'Status?',
                             'answer': 'Ready for your choice.', 'summary': 'Ready for your choice.', 'title': 'Ready', 'state': 'answered',
                             'at': '2026-01-01T00:00:00Z', 'answeredAt': '2026-01-01T00:00:00Z', 'options': seed['threads']['ORCH']['options']}]
        for number in range(10, 30):
            tid = f'T{number}'
            seed['threads'][tid] = {**seed['threads']['T5'], 'id': tid, 'title': f'Bottom work {number}'}

    def test_answer_buttons_wrap_whole_and_dismiss_without_sending(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM'))
            try:
                page = browser.new_page(viewport={'width': 390, 'height': 850})
                page.goto(self.origin + '/#ORCH')
                expect(page.locator('#panel-view')).to_have_attribute('data-view', 'chat')
                page.locator('#panel-view').click()
                dismiss = page.locator('#quick [data-dismiss="answer-controls"]')
                expect(dismiss).to_be_visible()
                for width in (390, 970):
                    page.set_viewport_size({'width': width, 'height': 850})
                    expect(page.locator('#quick button')).to_have_count(3)
                    expect(dismiss).to_be_visible()
                    self.assertGreater(dismiss.bounding_box()['width'], 40)
                    for button in page.locator('#quick button').all():
                        layout = button.evaluate('''element => {
                          const box=element.getBoundingClientRect();
                          const range=document.createRange(); range.selectNodeContents(element);
                          const text=range.getBoundingClientRect();
                          return {width:box.width,height:box.height,textWidth:text.width,textHeight:text.height,
                                  left:box.left,right:box.right,viewport:innerWidth};
                        }''')
                        self.assertGreaterEqual(layout['width'], layout['textWidth'])
                        self.assertLess(layout['height'], 40, layout)
                        self.assertLess(layout['textHeight'], 25, layout)
                        self.assertGreaterEqual(layout['left'], 0)
                        self.assertLessEqual(layout['right'], layout['viewport'])
                before = self.snapshot()['messages']
                dismiss.click()
                expect(page.locator('#quick')).to_have_count(0)
                page.reload()
                expect(page.locator('#quick')).to_have_count(0)
                self.assertEqual(self.snapshot()['messages'], before)
                self.assertEqual(page.evaluate('JSON.parse(localStorage.getItem("board.dismissed"))'), ['answer-controls'])
                self.assertEqual(len(self.snapshot()['threads']['ORCH']['options']), 2)
            finally:
                browser.close()

    def test_bottom_row_snooze_menu_is_clickable_and_persists(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv('BOARD_CHROMIUM'))
            try:
                page = browser.new_page(viewport={'width': 970, 'height': 650})
                page.goto(self.origin)
                page.locator('[data-f="all"]').click()
                rows = page.locator('#rows tr[data-t]')
                expect(rows).to_have_count(23)
                row = rows.last
                tid = row.get_attribute('data-t')
                row = page.locator(f'#rows tr[data-t="{tid}"]')
                row.locator('[data-snooze-open]').click()
                choice = row.get_by_role('menuitem', name='1 month', exact=True)
                expect(choice).to_be_visible()
                # Trial click checks actual hit testing, including overflow clipping.
                choice.click(trial=True)
                with page.expect_response(lambda response: response.url.endswith('/api/snooze')
                                          and response.request.method == 'POST') as completed:
                    choice.click()
                response = completed.value
                self.assertTrue(response.ok, response.text())
                self.assertTrue(response.json()['ok'])
                self.assertEqual(response.request.post_data_json, {'thread': tid, 'hours': 720})
                expect(row.locator('[data-snooze-open]')).to_have_attribute('aria-expanded', 'false')
                self.assertTrue(self.snapshot()['threads'][tid].get('snoozeUntil'))
                page.reload()
                page.locator('[data-f="all"]').click()
                expect(page.locator(f'#rows tr[data-t="{tid}"]')).to_contain_text('snoozed')
            finally:
                browser.close()
