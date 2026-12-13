const { chromium } = require('playwright');
(async () => {
  const [out, w, h] = [process.argv[2], +(process.argv[3]||1440), +(process.argv[4]||1000)];
  const b = await chromium.launch(); const ctx = await b.newContext({ viewport: { width: w, height: h } });
  await ctx.addCookies([{ name: 'board_session_7931', value: 'simsession', domain: '127.0.0.1', path: '/' }]);
  const p = await ctx.newPage(); await p.goto('http://127.0.0.1:7931/'); await p.waitForTimeout(2500);
  await p.screenshot({ path: out, fullPage: true });
  const rows = await p.$$eval('tr[data-t]', rs => rs.map(r => r.getAttribute('data-t') + ' | ' + r.innerText.replace(/\s+/g, ' ').slice(0, 150)));
  console.log(rows.join('\n')); await b.close();
})();
