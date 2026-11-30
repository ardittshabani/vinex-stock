/* Browser smoke test: starts the app on a throwaway database with the demo data, then drives it in Chromium.
   Run:  node tests/e2e/smoke.cjs        (needs `npm install playwright` and `npx playwright install chromium`)
   Exits with 1 when anything fails; screenshots of failures go to tests/e2e/out/. */
const { spawn, spawnSync } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { chromium, devices } = require('playwright');

const ROOT = path.resolve(__dirname, '..', '..');
const OUT = path.join(__dirname, 'out');
const PORT = process.env.SMOKE_PORT || '5099';
const BASE = `http://127.0.0.1:${PORT}`;
const PY = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const PW = 'smoke-admin-pw';
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'vinex-smoke-'));
const env = { ...process.env, VINEX_STOCK_DB: path.join(tmp, 'stock.db'), VINEX_ADMIN_PASSWORD: PW, VINEX_PORT: PORT,
  VINEX_HOST: '127.0.0.1', VINEX_BACKUP_DIR: path.join(tmp, 'backups'), VINEX_NOTIFY_SCHEDULER: '0' };
fs.mkdirSync(OUT, { recursive: true });

const failures = [];
const check = (ok, what) => { console.log(`${ok ? 'ok  ' : 'FAIL'}  ${what}`); if (!ok) failures.push(what); };

async function waitForServer() {
  for (let i = 0; i < 60; i++) {
    try { if ((await fetch(`${BASE}/healthz`)).ok) return; } catch { /* not up yet */ }
    await new Promise(r => setTimeout(r, 250));
  }
  throw new Error('server did not start');
}

(async () => {
  const seed = spawnSync(PY, ['seed_demo.py'], { cwd: ROOT, env, encoding: 'utf8' });
  check(seed.status === 0, `demo data loaded (${(seed.stdout || seed.stderr).trim().split('\n').pop()})`);
  const server = spawn(PY, ['app.py'], { cwd: ROOT, env, stdio: ['ignore', 'ignore', 'pipe'] });
  let serverLog = '';
  server.stderr.on('data', d => { serverLog += d; });
  const browser = await chromium.launch();
  try {
    await waitForServer();
    const errors = [];
    const watch = (p, tag) => {
      p.on('pageerror', e => errors.push(`${tag}: ${e.message}`));
      p.on('console', m => { if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) errors.push(`${tag}: ${m.text()}`); });
    };
    const login = async (p, user, pw) => {
      await p.goto(BASE);
      await p.fill('#lu', user); await p.fill('#lp', pw); await p.click('.logincard button');
      await p.waitForSelector('#whoami .avatar', { state: 'attached' });
    };
    const page = await (await browser.newContext({ viewport: { width: 1360, height: 900 }, acceptDownloads: true })).newPage();
    watch(page, 'desktop');
    page.on('dialog', d => d.accept());
    await login(page, 'admin', PW);
    const api = (p, method = 'GET', body) => page.evaluate(async ([p, method, body]) => {
      const r = await fetch('/api' + p, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
      return { status: r.status, data: await r.json().catch(() => null) };
    }, [p, method, body]);

    // every page opens without an error message or a script error
    const tabs = await page.evaluate(() => visibleTabs().map(t => t[0]));
    for (const tab of tabs) {
      await page.evaluate(t => go(t), tab);
      await page.waitForFunction(() => document.querySelector('#view').children.length > 0, null, { timeout: 10000 });
      await page.waitForTimeout(250);
      const err = await page.$eval('#view', v => v.querySelector(':scope > .err')?.textContent || '');
      check(!err, `page ${tab} opens${err ? ': ' + err : ''}`);
    }

    // book a receipt through the form, with a double click: booked once
    const bolt = (await api('/products')).data.find(p => p.sku === 'HB-M8x40-88-ZN');
    const before = (await api('/stock')).data.find(s => s.id === bolt.id).total;
    await page.evaluate(() => go('stock'));
    await page.waitForSelector('#stocktable');
    await page.keyboard.press('F2');
    await page.fill('#dlg [name=product]', 'HB-M8x40-88-ZN');
    await page.dispatchEvent('#dlg [name=product]', 'input');
    await page.fill('#dlg [name=qty]', '250');
    await page.fill('#dlg [name=lot]', 'SMOKE-1');
    await page.dblclick('#dlg .btn.primary');
    await page.waitForTimeout(800);
    const after = (await api('/stock')).data.find(s => s.id === bolt.id).total;
    check(after - before === 250, `receipt booked exactly once (${before} -> ${after})`);

    // issue more than is on hand is refused
    const r = await api('/movements', 'POST', { kind: 'OUT', product_id: bolt.id, location_id: 1, qty: 10 ** 9 });
    check(r.status === 400, 'issuing more than on hand is refused');

    // labels print with barcodes
    const [labels] = await Promise.all([page.waitForEvent('popup'),
      page.evaluate(() => printLabels([productLabelItem(state.products[0])], 'a4', 1, 'barcode'))]);
    await labels.waitForSelector('.bc svg');
    check(true, 'label sheet prints a barcode');
    await labels.close();

    // catalogue downloads
    await page.evaluate(() => go('products'));
    await page.waitForSelector('text=Eksporto / Printo');
    for (const fmt of ['xlsx', 'csv']) {
      await page.click('text=Eksporto / Printo'); await page.waitForSelector('#catcount');
      await page.selectOption('#dlg [name=format]', fmt);
      const [dl] = await Promise.all([page.waitForEvent('download'), page.click('#catgo')]);
      const file = path.join(OUT, dl.suggestedFilename()); await dl.saveAs(file);
      const head = fs.readFileSync(file).subarray(0, 3);
      check(fmt === 'xlsx' ? head.toString('latin1', 0, 2) === 'PK' : head.equals(Buffer.from([0xef, 0xbb, 0xbf])), `catalogue ${fmt} downloads`);
    }

    // a USB scanner typing a known code outside any field opens that product
    await page.evaluate(() => go('dashboard')); await page.waitForTimeout(400);
    await page.click('h1');
    await page.keyboard.type('HB-M8x40-88-ZN', { delay: 5 }); await page.keyboard.press('Enter');
    await page.waitForSelector('#dlg[open] h2', { timeout: 5000 });
    check((await page.textContent('#dlg h2')).includes('HB-M8x40-88-ZN'), 'USB scanner code opens the product');
    await page.keyboard.press('Escape');

    // staff cannot reach admin pages or approve; the API says 403
    await api('/users', 'POST', { username: 'smoke-staff', password: 'smoke-staff-pw', role: 'staff' });
    const staff = await (await browser.newContext()).newPage();
    watch(staff, 'staff');
    await login(staff, 'smoke-staff', 'smoke-staff-pw');
    const staffTabs = await staff.evaluate(() => visibleTabs().map(t => t[0]));
    check(!staffTabs.includes('users') && !staffTabs.includes('settings'), 'staff do not see admin pages');
    check(await staff.evaluate(async () => (await fetch('/api/admin/backups')).status) === 403, 'staff get 403 on admin endpoints');

    // tables: sort by a column, filter, header stays visible, keyboard opens a row, dates carry the year
    for (let i = 1; i <= 12; i++) await api('/products', 'POST', { sku: `SMK-${i}`, name: `Smoke item ${i}`, unit_cost: i / 10 });
    await page.evaluate(() => show(true).then(() => go('products')));
    await page.waitForSelector('#view .ttools');
    await page.click('#view th.tsort:has-text("Kosto/njësi") button');
    const costs = await page.$$eval('#view tbody tr', rs => rs.map(r => r.querySelector('td[data-label="Kosto/njësi"]').dataset.sort).filter(Boolean).map(Number));
    check(costs.length > 1 && costs.every((c, i) => i === 0 || costs[i - 1] >= c), 'clicking a column header sorts the table (highest cost first)');
    await page.fill('#view .ttools .tf input', 'HB-M8');
    check((await page.textContent('#view .ttools .cnt')).startsWith('1 nga'), 'table filter narrows the rows');
    await page.fill('#view .ttools .tf input', '');
    await page.setViewportSize({ width: 1360, height: 420 });
    await page.$eval('#view .tablewrap', w => { w.scrollTop = 300; });
    const pinned = await page.$eval('#view .tablewrap', w => Math.abs(w.querySelector('thead th').getBoundingClientRect().top - w.getBoundingClientRect().top) < 3);
    check(pinned, 'table header stays visible while scrolling');
    await page.setViewportSize({ width: 1360, height: 900 });
    await page.focus('#view tbody tr[data-open]');
    await page.keyboard.press('ArrowDown'); await page.keyboard.press('Enter');
    check(await page.isVisible('#dlg[open]'), 'arrow keys and Enter open a row');
    await page.keyboard.press('Escape');
    check(await page.evaluate(() => sqDate('2001-03-01 07:06:00', 'dmt') === '1 mar 2001, 07:06'), 'dates from another year show the year');

    // phone: no page scrolls sideways
    const phone = await (await browser.newContext({ ...devices['iPhone 13'] })).newPage();
    watch(phone, 'phone');
    await login(phone, 'admin', PW);
    for (const tab of tabs) {
      await phone.evaluate(t => go(t), tab); await phone.waitForTimeout(300);
      const over = await phone.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 1);
      if (over) await phone.screenshot({ path: path.join(OUT, `phone-${tab}.png`) });
      check(!over, `phone page ${tab} fits the screen`);
    }

    check(errors.length === 0, `no script errors${errors.length ? ':\n      ' + errors.join('\n      ') : ''}`);
  } catch (e) {
    failures.push(String(e && e.stack || e));
    console.error(e);
  } finally {
    await browser.close();
    server.kill();
  }
  if (failures.length) {
    console.error(`\n${failures.length} check(s) failed.`);
    if (serverLog.includes('Traceback')) console.error('\nServer log:\n' + serverLog.slice(-4000));
    process.exit(1);
  }
  console.log('\nAll browser checks passed.');
})();
