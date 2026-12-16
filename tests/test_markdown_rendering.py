"""Behavioral calls into the production renderer, executed by Node."""
import unittest

from test_index_ui import func, run


def render(text):
    import json
    return run(func("mdb") + "\nconsole.log(JSON.stringify(mdb(" + json.dumps(text) + "))); ")


class Markdown(unittest.TestCase):
    def test_headings_and_inline(self):
        output = render("# One\n## Two\n### Three\n#### Four\n\n**bold** *italic* _also_ ~~gone~~ foo_bar_baz `*literal*`")
        for level in range(1, 5):
            self.assertIn(f'<h{level+2} class="md-h{level}">', output)
        for part in ("<b>bold</b>", "<em>italic</em>", "<em>also</em>", "<del>gone</del>", "foo_bar_baz", '<code class="ic">*literal*</code>'):
            self.assertIn(part, output)

    def test_nested_lists_and_continuations(self):
        output = render("- first\n  continuation\n  3. nested\n     + deeper\n- second\n\n1. ordered\n2. next")
        self.assertIn('<ul class="md-list"><li>', output)
        self.assertIn('<ol class="md-list" start="3">', output)
        self.assertIn("first\ncontinuation", output)
        self.assertEqual(output.count("<li>"), 6)
        self.assertEqual(output.count("<li>"), output.count("</li>"))

    def test_quotes_rules_fences(self):
        output = render('> ## Quoted\n> - item\n\n---\n\n***\n\n````python\n```\n<script>alert(1)</script>\n````')
        self.assertIn('<blockquote class="md-quote"><h4', output)
        self.assertEqual(output.count('<hr class="md-hr">'), 2)
        self.assertIn('class="md-lang">python</div>', output)
        self.assertIn('```\n&lt;script&gt;alert(1)&lt;/script&gt;', output)
        self.assertNotIn('<script>', output)

    def test_table_alignment(self):
        output = render('| left | middle | right |\n| :--- | :---: | ---: |\n| *a* | b | `c` |')
        self.assertEqual(output.count('class="md-align-center"'), 2)
        self.assertEqual(output.count('class="md-align-right"'), 2)
        self.assertIn('<em>a</em>', output)

    def test_links_and_xss(self):
        output = render('[source](board/web.py#L67) #T123 [web](https://example.com) <script>alert(1)</script> [bad](javascript:alert(1)) [bad](data:text/html,test) [bad](//evil.example)')
        self.assertIn('data-fpath="board/web.py#L67"', output)
        self.assertIn('data-go="T123"', output)
        self.assertIn('href="https://example.com"', output)
        self.assertNotIn('<script', output)
        self.assertNotIn('href="javascript:', output)
        self.assertNotIn('href="data:', output)
        self.assertNotIn('href="//', output)
        for payload in ('[x](https://a.example/" onclick="alert)', '<img src=x onerror=alert(1)>', '```x" onclick="alert\nraw\n```'):
            result = render(payload)
            self.assertNotIn('<img', result)
            self.assertNotIn(' onclick="', result)

    def test_code_does_not_format(self):
        self.assertIn('**bold** &lt;b&gt;', render('```\n**bold** <b>\n```'))

    def test_composed_emphasis(self):
        for source, expected in (
            ('**bold and *italic***', '<b>bold and <em>italic</em></b>'),
            ('*italic and **bold***', '<em>italic and <b>bold</b></em>'),
            ('***both***', '<b><em>both</em></b>'),
            ('___both___', '<b><em>both</em></b>'),
            ('*https://example.com/_asset_/report*', '<em><a href="https://example.com/_asset_/report" target="_blank" rel="noopener noreferrer">https://example.com/_asset_/report</a></em>'),
        ):
            self.assertEqual(render(source), '<div class="md-p">' + expected + '</div>')

    def test_markdown_punctuation_in_destinations(self):
        output = render(r'C:\_cache\report.txt and https://example.com/_asset_/report')
        self.assertIn(r'data-fpath="C:\_cache\report.txt"', output)
        self.assertIn('href="https://example.com/_asset_/report"', output)
        self.assertNotIn('<em>', output)
        self.assertIn('foo_bar_baz', render('foo_bar_baz'))
