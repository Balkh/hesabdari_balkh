// Actual Chromium + real Django/SQLite + Vite. No transport stubs.
// Uses the hosted runner's installed Chrome and Node's native WebSocket.
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { mkdir, mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';

const evidence = process.env.ERP_BROWSER_EVIDENCE;
assert.ok(evidence, 'isolated evidence directory required');
const profile = await mkdtemp(join(tmpdir(), 'erp-party-chrome-'));
const chrome = spawn(process.env.CHROME_BIN || 'google-chrome', [
  '--headless=new', '--disable-dev-shm-usage', '--no-first-run',
  '--no-default-browser-check', '--remote-debugging-address=127.0.0.1',
  '--remote-debugging-port=0', '--window-size=1280,900',
  '--user-data-dir=' + profile, 'about:blank',
], { stdio: ['ignore', 'ignore', 'ignore'] });
let launchError;
chrome.on('error', error => { launchError = error; });
let ws;
let sequence = 0;
const commands = new Map();
// Only method/path/status are retained; never record credential bodies or headers.
const apiRequests = new Map();
const apiTrace = [];
let loginFailure;
const url = 'http://127.0.0.1:5173';
async function until(fn, label, timeout = 20000) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) {
    try { const value = await fn(); if (value) return value; }
    catch (error) { last = error; }
    await sleep(100);
  }
  throw new Error('Timed out: ' + label, { cause: last });
}
function call(method, params = {}) {
  const id = ++sequence;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { commands.delete(id); reject(new Error('CDP timeout: ' + method)); }, 20000);
    commands.set(id, { resolve, reject, timer });
    ws.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const r = await call('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
  return r.result.value;
}
const literal = JSON.stringify;
async function clickText(text) {
  await until(() => evaluate('(() => { const e = Array.from(document.querySelectorAll("button,a")).find(e => ' +
    'e.textContent.trim() === ' + literal(text) + ' && !e.disabled && e.getClientRects().length); ' +
    'if (!e) return false; e.click(); return true; })()'), 'button ' + text);
}
async function fill(selector, value) {
  await until(() => evaluate('Boolean(document.querySelector(' + literal(selector) + '))'), selector);
  await evaluate('(() => { const e = document.querySelector(' + literal(selector) + '); const p = e instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype; Object.getOwnPropertyDescriptor(p, "value").set.call(e, ' + literal(value) + '); e.dispatchEvent(new Event("input", {bubbles:true})); e.dispatchEvent(new Event("change", {bubbles:true})); })()');
}
async function selectValue(selector, value) {
  await until(() => evaluate('Boolean(document.querySelector(' + literal(selector) + '))'), selector);
  await evaluate('(() => { const field = document.querySelector(' + literal(selector) + '); field.value = ' +
    literal(value) + '; field.dispatchEvent(new Event("change", {bubbles:true})); })()');
}
async function chooseDraftReference(label, option) {
  await until(() => evaluate('Array.from(document.querySelectorAll("button")).some(button => button.getAttribute("aria-label") === ' +
    literal(label) + ' && !button.disabled)'), label);
  await evaluate('Array.from(document.querySelectorAll("button")).find(button => button.getAttribute("aria-label") === ' +
    literal(label) + ').click()');
  await until(() => evaluate('Boolean(document.querySelector("dialog[open]")?.contains(document.activeElement))'),
    'reference picker keyboard focus');
  await clickText(option);
}
async function waitText(text) {
  await until(() => evaluate('document.body.innerText.includes(' + literal(text) + ')'), text);
}
async function openWorkspace(name) {
  await clickText(name);
  await until(() => evaluate('document.querySelector("main h2")?.textContent.trim() === ' + literal(name)),
    name + ' workspace');
}
async function openRegisterDocument(number) {
  const selector = 'button[aria-label="Open document ' + number + '"]:not(:disabled)';
  await until(() => evaluate('Boolean(document.querySelector(' + literal(selector) + '))'), 'open ' + number);
  await evaluate('document.querySelector(' + literal(selector) + ').click()');
}
async function screenshot(name) {
  const r = await call('Page.captureScreenshot', { format: 'png' });
  await writeFile(join(evidence, name + '.png'), Buffer.from(r.data, 'base64'));
}
function fixtureInvoice(documentNumber) {
  const stream = "BT /F1 16 Tf 20 100 Td (Balkh test invoice " + documentNumber + ") Tj ET\n";
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 350 150] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    '<< /Length ' + stream.length + ' >>\nstream\n' + stream + 'endstream',
  ];
  let pdf = '%PDF-1.4\n';
  const offsets = objects.map((body, index) => {
    const offset = pdf.length;
    pdf += (index + 1) + ' 0 obj\n' + body + '\nendobj\n';
    return offset;
  });
  const xref = pdf.length;
  pdf += 'xref\n0 6\n0000000000 65535 f \n';
  for (const offset of offsets) pdf += String(offset).padStart(10, '0') + ' 00000 n \n';
  return Buffer.from(pdf + 'trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n' + xref + '\n%%EOF\n');
}
let lastGmTotpStep = -1;
async function login(username) {
  await fill('input[name="username"]', username);
  await fill('input[name="password"]', 'Browser-fixture-only-2026!');
  if (username === 'browser-gm') {
    await until(() => Math.floor(Date.now() / 30000) > lastGmTotpStep, 'next GM verification interval', 35000);
    const code = execFileSync(process.env.ERP_BROWSER_TEST_PY, ['-c',
      'import os; from pathlib import Path; from security.mfa import totp_code; ' +
      'print(totp_code(Path(os.environ["ERP_BROWSER_GM_TOTP_FILE"]).read_text()))'], { encoding: 'utf8' }).trim();
    lastGmTotpStep = Math.floor(Date.now() / 30000);
    await fill('input[name="verification"]', code);
  }
  loginFailure = undefined;
  await clickText('Sign in');
  await until(async () => {
    if (loginFailure) return true;
    return evaluate('document.body.innerText.includes(' + literal(username) + ')');
  }, 'authenticated ' + username);
  assert.equal(loginFailure, undefined, 'Browser login failed: ' + JSON.stringify(loginFailure));
  await waitText(username);
}
async function chooseFixtureInvoice(path) {
  const selector = 'input[type="file"][name="file"]:not(:disabled)';
  await until(() => evaluate('Boolean(document.querySelector(' + literal(selector) + '))'), 'invoice upload input');
  const { root } = await call('DOM.getDocument');
  const { nodeId } = await call('DOM.querySelector', { nodeId: root.nodeId, selector });
  assert.ok(nodeId);
  await call('DOM.setFileInputFiles', { nodeId, files: [path] });
}
try {
  const port = await until(async () => {
    if (launchError) throw launchError;
    if (chrome.exitCode !== null) throw new Error('Chrome exited: ' + chrome.exitCode);
    const value = await readFile(join(profile, 'DevToolsActivePort'), 'utf8');
    return value.split('\n')[0];
  }, 'Chrome remote debugging port', 30000);
  const targets = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  const target = targets.find(t => t.type === 'page');
  assert.ok(target);
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Chrome connection timeout')), 10000);
    ws.addEventListener('open', () => { clearTimeout(timer); resolve(); }, { once: true });
    ws.addEventListener('error', () => { clearTimeout(timer); reject(new Error('Chrome connection failed')); }, { once: true });
  });
  ws.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.method === 'Network.requestWillBeSent') {
      const request = message.params.request;
      const location = new URL(request.url);
      if (location.origin === url && location.pathname.startsWith('/api/v1/')) {
        apiRequests.set(message.params.requestId, { method: request.method, path: location.pathname });
      }
      return;
    }
    if (message.method === 'Network.responseReceived') {
      const item = apiRequests.get(message.params.requestId);
      if (item) {
        const status = message.params.response.status;
        apiTrace.push({ ...item, status });
        if (item.path === '/api/v1/security/auth/login/' && status >= 400) {
          loginFailure = { status, path: item.path };
        }
        apiRequests.delete(message.params.requestId);
      }
      return;
    }
    const entry = commands.get(message.id);
    if (!entry) return;
    commands.delete(message.id); clearTimeout(entry.timer);
    if (message.error) entry.reject(new Error(message.error.message));
    else entry.resolve(message.result);
  });
  await call('Page.enable');
  await call('Network.enable');
  await call('Page.navigate', { url });
  await until(() => evaluate('Boolean(document.querySelector(\'input[name="username"]\'))'), 'Dari login');
  await evaluate('document.fonts.ready.then(() => true)');
  await screenshot('balkh-sign-in-dari');
  await clickText('English');
  await login('browser-accountant');
  await until(() => evaluate('Boolean(document.querySelector(\'nav a[href="/sales"]\'))'), 'authorized workspace navigation');
  await screenshot('balkh-home-english');
  await clickText('Customers and suppliers');
  await waitText('Browser seed');
  assert.equal(await evaluate('document.querySelector("main").dir'), 'ltr');
  await clickText('New party');
  await until(() => evaluate('Boolean(document.querySelector("fieldset input"))'), 'create form');
  await fill('fieldset input[required]', 'Browser created');
  await fill('fieldset input[type="tel"]', '12345');
  await evaluate('document.querySelectorAll("fieldset input[type=checkbox]")[1].click()');
  await clickText('Save');
  await waitText('Changes saved successfully.');
  await waitText('Browser created');
  await until(() => evaluate('Boolean(Array.from(document.querySelectorAll("button")).find(e => e.getAttribute("aria-label") === "Details: Browser created"))'), 'created row');
  await evaluate('Array.from(document.querySelectorAll("button")).find(e => e.getAttribute("aria-label") === "Details: Browser created").click()');
  await waitText('12345');
  await clickText('Edit');
  await evaluate('(() => { const fields = document.querySelectorAll("fieldset input[dir=auto]"); const e = fields[1]; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(e, "ویرایش مرورگر"); e.dispatchEvent(new Event("input",{bubbles:true})); e.dispatchEvent(new Event("change",{bubbles:true})); })()');
  await clickText('Save');
  await waitText('ویرایش مرورگر');
  await evaluate('Array.from(document.querySelectorAll("button")).find(e => e.getAttribute("aria-label") === "Details: Browser created").click()');
  await clickText('Deactivate');
  await clickText('Confirm');
  await waitText('Changes saved successfully.');
  await until(() => evaluate('Array.from(document.querySelectorAll("tbody tr")).some(e => e.innerText.includes("Browser created") && e.innerText.includes("Inactive"))'), 'inactive row');
  await evaluate('Array.from(document.querySelectorAll("button")).find(e => e.getAttribute("aria-label") === "Details: Browser created").click()');
  await clickText('Activate');
  await clickText('Confirm');
  await until(() => evaluate('Array.from(document.querySelectorAll("tbody tr")).some(e => e.innerText.includes("Browser created") && Array.from(e.cells).some(c => c.innerText.trim() === "Active"))'), 'reactivated row');
  await fill('input[maxlength="200"]', 'does-not-exist');
  await clickText('Search');
  await waitText('No parties match the filters.');
  assert.equal(await evaluate('Boolean(document.querySelector("tbody tr"))'), false);
  await clickText('Clear filters');
  await waitText('Browser created');
  await screenshot('party-workspace-en');
  await clickText('دری');
  await waitText('مشتریان و تأمین‌کنندگان');
  assert.equal(await evaluate('document.querySelector("main").dir'), 'rtl');
  await screenshot('party-workspace-fa');
  await clickText('English');
  for (const [label, resource, name] of [['Categories', 'categories', 'Browser category'], ['Units of measure', 'uom', 'Browser unit']]) {
    await openWorkspace(label);
    await clickText('New record');
    await fill('fieldset input[required]', name);
    await clickText('Save');
    await waitText(name);
    const detailLabel = 'Details: ' + name;
    const open = async () => {
      await until(() => evaluate('Array.from(document.querySelectorAll("button")).some(e => e.getAttribute("aria-label") === ' + literal(detailLabel) + ' && !e.disabled)'), detailLabel);
      await evaluate('Array.from(document.querySelectorAll("button")).find(e => e.getAttribute("aria-label") === ' + literal(detailLabel) + ').click()');
    };
    await open();
    await clickText('Edit');
    await fill('fieldset input:not([required])', 'ویرایش دسته');
    await clickText('Save');
    await waitText('ویرایش دسته');
    await open();
    await clickText('Deactivate');
    await clickText('Confirm');
    await until(() => evaluate('Array.from(document.querySelectorAll("tbody tr")).some(e => e.innerText.includes(' + literal(name) + ') && e.innerText.includes("Inactive"))'), 'catalog inactive');
    await open();
    await clickText('Activate');
    await clickText('Confirm');
    await until(() => evaluate('Array.from(document.querySelectorAll("tbody tr")).some(e => e.innerText.includes(' + literal(name) + ') && Array.from(e.cells).some(c => c.innerText.trim() === "Active"))'), 'catalog active');
    await screenshot(resource + '-en');
    await clickText('دری');
    assert.equal(await evaluate('document.querySelector("main").dir'), 'rtl');
    await screenshot(resource + '-fa');
    await clickText('English');
    await fill('input[maxlength="200"]', 'does-not-exist');
    await clickText('Search');
    await waitText('No records match the filters.');
    await clickText('Clear filters');
    await waitText(name);
  }
  console.log('REAL CATALOG BROWSER PASS: both identity workspaces, edit/status, search, RTL/LTR.');
  await openWorkspace('Products');
  await clickText('New record');
  await fill('input[name="code"]', 'BROWSER-ITEM');
  await fill('input[name="name"]', 'Browser product');
  await fill('input[name="name_fa"]', 'کالای آزمایشی');
  await fill('input[name="ref_purchase_price"]', '123.4567');
  await fill('input[name="ref_sales_price"]', '234.5678');
  for (const [label, name] of [['Category', 'Browser category'], ['Primary unit', 'Browser unit']]) {
    const selector = 'select[aria-label="' + label + '"]';
    await until(() => evaluate('Array.from(document.querySelector(' + literal(selector) + ')?.options || []).some(o => o.textContent.includes(' + literal(name) + '))'), 'reference ' + label);
    await evaluate('(() => { const e = document.querySelector(' + literal(selector) + '); e.value = Array.from(e.options).find(o => o.textContent.includes(' + literal(name) + ')).value; e.dispatchEvent(new Event("change",{bubbles:true})); })()');
  }
  await clickText('Save');
  await waitText('Browser product');
  assert.equal(await evaluate(`Array.from(document.querySelectorAll("tbody tr")).some(row => {
    const cells = Array.from(row.cells, cell => cell.innerText.trim());
    return cells.includes("Browser product") && cells.includes("Browser category") && cells.includes("Browser unit");
  })`), true);
  async function openMaster(name) {
    const label = 'Details: ' + name;
    await until(() => evaluate('Array.from(document.querySelectorAll("button")).some(e => e.getAttribute("aria-label") === ' + literal(label) + ' && !e.disabled)'), label);
    await evaluate('Array.from(document.querySelectorAll("button")).find(e => e.getAttribute("aria-label") === ' + literal(label) + ').click()');
  }
  async function statusMaster(name, action, expected) {
    await openMaster(name);
    await clickText(action);
    await clickText('Confirm');
    await until(() => evaluate('Array.from(document.querySelectorAll("tbody tr")).some(e => e.innerText.includes(' + literal(name) + ') && Array.from(e.cells).some(c => c.innerText.trim() === ' + literal(expected) + '))'), name + ' ' + expected);
  }
  await openMaster('Browser product');
  await waitText('123.4567');
  await clickText('Edit');
  await fill('input[name="ref_sales_price"]', '345.6789');
  await clickText('Save');
  await waitText('Changes saved successfully.');
  await statusMaster('Browser product', 'Deactivate', 'Inactive');
  await evaluate(`(() => {
    const filter = document.querySelector('select[name="active"]');
    filter.value = "true";
    filter.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await clickText('Search');
  await waitText('No records match the filters.');
  await clickText('Clear filters');
  await waitText('Browser product');
  await statusMaster('Browser product', 'Activate', 'Active');
  await screenshot('products-en');
  await clickText('دری');
  assert.equal(await evaluate('document.querySelector("main").dir'), 'rtl');
  await screenshot('products-fa');
  await clickText('English');
  await openWorkspace('Warehouses');
  await clickText('New record');
  await fill('fieldset input[required]', 'Browser warehouse');
  await clickText('Save');
  await waitText('Browser warehouse');
  await openMaster('Browser warehouse');
  await clickText('Edit');
  await fill('fieldset input:not([required])', 'گدام آزمایشی');
  await clickText('Save');
  await waitText('گدام آزمایشی');
  await statusMaster('Browser warehouse', 'Deactivate', 'Inactive');
  await statusMaster('Browser warehouse', 'Activate', 'Active');
  await screenshot('warehouses-en');
  await clickText('دری');
  assert.equal(await evaluate('document.querySelector("main").dir'), 'rtl');
  await screenshot('warehouses-fa');
  await clickText('English');
  console.log('REAL MASTER BROWSER PASS: product reference selectors and exact decimal editing, warehouse lifecycle, RTL/LTR.');
  await openWorkspace('Purchases');
  await clickText('New form');
  await fill('input[name="purchase_date"]', '2026-01-15');
  await fill('textarea[name="description"]', 'Incomplete browser purchase');
  await clickText('Add line');
  await fill('input[data-line-field="quantity"]', '2');
  await clickText('Save form');
  await waitText('Form saved.');
  await clickText('Cancel');
  await clickText('Open form');
  await until(() => evaluate('document.querySelector(\'textarea[name="description"]\')?.value === "Incomplete browser purchase"'),
    'purchase form resumed');
  assert.equal(await evaluate('document.querySelector(\'input[data-line-field="quantity"]\').value'), '2');
  await chooseDraftReference('Supplier', 'Browser seed');
  await chooseDraftReference('Currency', 'AFN · Afghani');
  await chooseDraftReference('Warehouse', 'Browser warehouse');
  await chooseDraftReference('Product · Line 1', 'BROWSER-ITEM · Browser product');
  await fill('input[data-line-field="unit_price"]', '12.3456');
  await clickText('Save form');
  await clickText('Create draft document');
  await waitText('Draft document created.');
  await fill('textarea[name="description"]', 'Reviewed purchase draft');
  await clickText('Save document changes');
  await waitText('Document changes saved.');
  await until(() => evaluate('document.querySelector(\'textarea[name="description"]\')?.value === "Reviewed purchase draft"'),
    'saved purchase reloaded');
  await waitText('Browser seed');
  await waitText('Browser warehouse');
  await evaluate('document.querySelector("h3").scrollIntoView()');
  await screenshot('purchase-draft-en');
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await clickText('ارسال خرید برای بررسی');
  await waitText('سند خرید برای بررسی ارسال شد.');
  await waitText('در انتظار فاکتور تأمین‌کننده');
  await waitText('سابقه ارسال');
  assert.equal(await evaluate('document.querySelector(\'textarea[name="description"]\').closest("fieldset").disabled'), true);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'submitted purchase fits narrow RTL screens');
  await evaluate('document.querySelector(".review-trace").scrollIntoView({block:"center"})');
  await screenshot('purchase-submitted-mobile-dari');
  const purchaseNumber = await evaluate('document.querySelector("h3").textContent.trim()');
  const warehouseReceiptName = 'رسید گدام نمونه.pdf';
  const warehouseReceiptPath = join(profile, warehouseReceiptName);
  const warehouseReceiptBytes = fixtureInvoice(purchaseNumber + ' receipt');
  await writeFile(warehouseReceiptPath, warehouseReceiptBytes);
  await selectValue('.sale-evidence select[name="kind"]', 'WAREHOUSE_RECEIPT');
  await chooseFixtureInvoice(warehouseReceiptPath);
  await clickText('پیوست مدرک');
  await until(() => evaluate('Boolean(document.querySelector(\'.sale-evidence a[href*="/receipts/"]\'))'),
    'optional warehouse receipt attached');
  await waitText('در انتظار فاکتور تأمین‌کننده');
  assert.equal(await evaluate('document.querySelector(".sale-evidence").dataset.pending'), 'true');
  const supplierInvoiceName = 'فاکتور خرید نمونه.pdf';
  const supplierInvoicePath = join(profile, supplierInvoiceName);
  const supplierInvoiceBytes = fixtureInvoice(purchaseNumber);
  await writeFile(supplierInvoicePath, supplierInvoiceBytes);
  await chooseFixtureInvoice(supplierInvoicePath);
  await waitText(supplierInvoiceName);
  await clickText('پیوست مدرک');
  await waitText('فاکتور پیوست شد');
  await waitText(supplierInvoiceName);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'supplier invoice fits narrow RTL screens');
  await evaluate('document.querySelector(".sale-evidence").scrollIntoView({block:"center"})');
  await screenshot('purchase-invoice-mobile-dari');
  const purchaseDownloads = join(profile, 'purchase-invoice-downloads');
  await mkdir(purchaseDownloads);
  await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: purchaseDownloads });
  await evaluate('document.querySelector(\'.sale-evidence a[href*="/invoices/"]\').click()');
  const downloadedSupplierInvoice = await until(() => readFile(join(purchaseDownloads, supplierInvoiceName)), 'supplier invoice download');
  assert.deepEqual(downloadedSupplierInvoice, supplierInvoiceBytes);
  await evaluate('document.querySelector(\'.sale-evidence a[href*="/receipts/"]\').click()');
  const downloadedWarehouseReceipt = await until(() => readFile(join(purchaseDownloads, warehouseReceiptName)), 'optional warehouse receipt download');
  assert.deepEqual(downloadedWarehouseReceipt, warehouseReceiptBytes);
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await waitText('Submission record');
  await waitText('Supplier invoice');
  console.log('REAL PURCHASE SUBMISSION PASS: exact draft, read-only review and pending evidence on mobile.');
  console.log('REAL PURCHASE INVOICE PASS: optional receipt leaves the invoice pending; both files download exactly on mobile Dari.');

  await openWorkspace('Sales');
  await clickText('New form');
  await fill('input[name="sale_date"]', '2026-01-15');
  await selectValue('select[name="channel"]', 'RETAIL');
  await selectValue('select[name="payment_mode"]', 'CREDIT');
  await chooseDraftReference('Customer', 'Browser created');
  await chooseDraftReference('Currency', 'AFN · Afghani');
  await clickText('Add line');
  await chooseDraftReference('Product · Line 1', 'BROWSER-ITEM · Browser product');
  await chooseDraftReference('Unit · Line 1', 'Browser unit');
  await fill('input[data-line-field="quantity"]', '۳');
  await fill('input[data-line-field="unit_price"]', '۲۳٫۴۵۶۷');
  await clickText('Save form');
  await clickText('Create draft document');
  await waitText('Draft document created.');
  await fill('input[data-line-field="unit_price"]', '24.5678');
  await clickText('Save document changes');
  await waitText('Document changes saved.');
  await until(() => evaluate('document.querySelector(\'input[data-line-field="unit_price"]\')?.value === "24.5678"'),
    'saved sale reloaded');
  await waitText('Browser created');
  await clickText('دری');
  assert.equal(await evaluate('document.querySelector("main").dir'), 'rtl');
  await waitText('ویرایش مرورگر');
  await evaluate('document.querySelector("h3").scrollIntoView()');
  await screenshot('sale-draft-fa');
  await call('Emulation.setDeviceMetricsOverride', { width: 412, height: 900, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'draft form fits the mobile viewport');
  await evaluate('document.querySelector("h3").scrollIntoView()');
  await screenshot('sale-draft-fa-mobile');
  await evaluate('window.scrollTo(0, 0)');
  assert.equal(await evaluate('getComputedStyle(document.querySelector("nav")).display'), 'none');
  await clickText('منو');
  assert.equal(await evaluate('document.querySelector(".rail-toggle").getAttribute("aria-expanded")'), 'true');
  assert.equal(await evaluate('document.querySelector("nav [aria-current=page]").getAttribute("href")'), '/sales');
  await screenshot('balkh-mobile-navigation-dari');
  await evaluate('document.querySelector("nav [aria-current=page]").dispatchEvent(new KeyboardEvent(' +
    '"keydown", { key: "Escape", bubbles: true }))');
  await until(() => evaluate('document.querySelector(".rail-toggle") === document.activeElement && ' +
    'document.querySelector(".rail-toggle").getAttribute("aria-expanded") === "false"'), 'mobile navigation restores focus');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await clickText('Submit for review');
  await waitText('Sale submitted for review.');
  await until(() => evaluate('Array.from(document.querySelectorAll("button[aria-pressed=true]")).some(' +
    'button => button.textContent.trim() === "Submitted for review")'), 'the review queue is active');
  await waitText('24.5678');
  const submittedNumber = await evaluate('document.querySelector("h3").textContent.trim()');
  assert.match(submittedNumber, /^SI-/);
  await waitText('Submission record');
  assert.equal(await evaluate('document.querySelector(".review-total dd").textContent.trim()'), '73.70 AFN');
  await waitText('Sales invoice pending');
  const invoiceName = 'فاکتور فروش نمونه.pdf';
  const invoicePath = join(profile, invoiceName);
  const invoiceBytes = fixtureInvoice(submittedNumber);
  await writeFile(invoicePath, invoiceBytes);
  await chooseFixtureInvoice(invoicePath);
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await waitText('انتخاب فایل');
  await waitText(invoiceName);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'invoice upload fits narrow RTL screens');
  await evaluate('document.querySelector(\'input[type="file"]\').focus()');
  assert.equal(await evaluate('getComputedStyle(document.querySelector(".sale-evidence-file-control")).outlineStyle'), 'solid');
  await evaluate('document.querySelector(".sale-evidence").scrollIntoView({block:"center"})');
  await screenshot('balkh-sale-upload-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await clickText('Attach evidence');
  await waitText('Evidence attached to the submitted version.');
  await waitText(invoiceName);
  await waitText('Invoice attached');
  await evaluate('document.querySelector(".review-trace summary").click()');
  assert.match(await evaluate('document.querySelector(".review-trace details[open] code").textContent.trim()'), /^[0-9a-f]{64}$/);
  await clickText('Source form #2');
  await waitText('Back to sale document');
  await until(() => evaluate('document.querySelector(\'input[data-line-field="unit_price"]\')?.value === "23.4567" || ' +
    'document.querySelector(".draft-editor table")?.innerText.includes("23.4567")'), 'original completed form price');
  assert.equal(await evaluate('Array.from(document.querySelectorAll("button")).some(' +
    'button => ["Save form", "Create draft document"].includes(button.textContent.trim()))'), false);
  await clickText('Back to sale document');
  await waitText('24.5678');
  await clickText('دری');
  await waitText('سابقه ارسال');
  await evaluate('document.querySelector(".draft-editor").scrollIntoView({block: "start"})');
  await screenshot('balkh-sale-review-record-dari');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'sale review detail fits narrow screens');
  await evaluate('document.querySelector(".review-totals").scrollIntoView()');
  await screenshot('balkh-sale-review-record-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  assert.equal(await evaluate('Array.from(document.querySelectorAll("button")).some(' +
    'button => ["Save document changes", "Submit for review"].includes(button.textContent.trim()))'), false);
  await clickText('Close details');
  await evaluate('window.scrollTo(0, 0)');
  await waitText('Date submitted');
  await screenshot('balkh-sales-review-english');
  await clickText('دری');
  await waitText('تاریخ ارسال');
  await screenshot('balkh-sales-review-dari');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'review queue fits the narrow viewport');
  assert.equal(await evaluate(`(() => {
    const button = document.querySelector('tbody button');
    const row = document.querySelector('tbody tr');
    const bounds = button.getBoundingClientRect();
    return getComputedStyle(row).display === 'grid' && bounds.left >= 0 && bounds.right <= innerWidth;
  })()`), true);
  await evaluate('document.querySelector("tbody tr").scrollIntoView({block: "end"})');
  await screenshot('balkh-sales-review-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await clickText('Open document');
  await waitText('24.5678');
  assert.equal(await evaluate('document.querySelector("h3").textContent.trim()'), submittedNumber);
  console.log('REAL DRAFT BROWSER PASS: partial resume, scoped references, draft edits, sale review details and source form.');
  await clickText('Sign out');
  await waitText('Sign in');
  assert.equal(await evaluate('document.body.innerText.includes("Browser created")'), false);
  await login('browser-keeper');
  // Direct URL cannot bypass the access gate. Reload preserves real cookies.
  await call('Page.navigate', { url: url + '/parties' });
  await waitText('دسترسی مجاز نیست یا نشست پایان یافته است.');
  assert.equal(await evaluate('Array.from(document.querySelectorAll("nav a")).some(a => a.getAttribute("href") === "/parties")'), false);
  assert.equal(await evaluate('document.body.innerText.includes("Browser created") || document.body.innerText.includes("private-fixture")'), false);
  await screenshot('keeper-denied');
  for (const resource of ['categories', 'uom']) {
    await call('Page.navigate', { url: url + '/' + resource });
    const heading = resource === 'categories' ? 'دسته‌بندی کالاها' : 'واحدهای اندازه‌گیری';
    await until(() => evaluate('location.pathname === ' + literal('/' + resource) +
      ' && Array.from(document.querySelectorAll("h2")).some(e => e.textContent.trim() === ' + literal(heading) +
      ') && Array.from(document.querySelectorAll("[role=alert]")).some(e => e.textContent.includes("دسترسی مجاز نیست یا نشست پایان یافته است."))'), 'keeper denied ' + resource);
    assert.equal(await evaluate('Array.from(document.querySelectorAll("nav a")).some(a => a.getAttribute("href") === ' + literal('/' + resource) + ')'), false);
    assert.equal(await evaluate('document.body.innerText.includes("Browser category") || document.body.innerText.includes("Browser unit")'), false);
  }
  for (const resource of ['purchases', 'sales']) {
    await call('Page.navigate', { url: url + '/' + resource });
    await waitText('دسترسی مجاز نیست یا نشست پایان یافته است.');
    assert.equal(await evaluate('Array.from(document.querySelectorAll("nav a")).some(a => a.getAttribute("href") === ' +
      literal('/' + resource) + ')'), false);
  }
  await clickText('English');
  await clickText('Products');
  await waitText('Browser product');
  await openMaster('Browser product');
  await waitText('Private details or editing are unavailable for this user.');
  assert.equal(await evaluate('document.body.innerText.includes("123.4567") || document.body.innerText.includes("345.6789") || document.body.innerText.includes("Reference purchase price")'), false);
  assert.equal(await evaluate('Array.from(document.querySelectorAll("button")).some(e => ["Edit","Deactivate","New record"].includes(e.textContent.trim()))'), false);
  assert.equal(await evaluate(`Boolean(document.querySelector('select[name="active"]'))`), false);
  assert.equal(await evaluate('document.querySelector("main").innerText.includes("Browser category") || document.querySelector("main").innerText.includes("Browser unit")'), false);
  await screenshot('keeper-product-minimum');
  await clickText('Warehouses');
  await waitText('Keeper assigned warehouse');
  assert.equal(await evaluate('document.body.innerText.includes("Restricted warehouse") || document.body.innerText.includes("Browser warehouse")'), false);
  await openMaster('Keeper assigned warehouse');
  await until(() => evaluate('Boolean(document.querySelector("main dl"))'), 'Keeper warehouse details');
  assert.equal(await evaluate('Array.from(document.querySelectorAll("main button")).some(button => ["New record", "Edit", "Deactivate", "Activate"].includes(button.textContent.trim()))'), false);
  await screenshot('keeper-warehouse-scope');
  console.log('REAL BROWSER PASS: accountant create/edit/deactivate/reactivate, EN/LTR, FA/RTL, logout clearing, Keeper direct route denial and master projections.');

  await clickText('Sign out');
  await login('browser-gm');
  await openWorkspace('Purchases');
  await clickText('Submitted for review');
  await waitText(purchaseNumber);
  await clickText('Open document');
  await fill('input[name="reviewer"]', 'browser-reviewer');
  await fill('textarea[name="reason"]', 'Check the supplier invoice');
  await clickText('Assign review');
  await waitText('Review assignment saved.');
  await openWorkspace('Sales');
  await clickText('Submitted for review');
  await fill('input[name="jalali_from"]', '1406/01/01');
  await clickText('Search');
  await waitText('No records.');
  await fill('input[name="jalali_from"]', '۱۴۰۴/۱۰/۲۵');
  await fill('input[name="jalali_to"]', '1404/10/25');
  await fill('input[name="counterparty"]', 'Browser created');
  await clickText('Search');
  await waitText(submittedNumber);
  await clickText('Open document');
  await fill('input[name="reviewer"]', 'browser-reviewer');
  await fill('textarea[name="reason"]', 'Check the commercial terms');
  await clickText('Assign review');
  await waitText('Review assignment saved.');
  await waitText('browser-reviewer');
  await clickText('Sign out');
  await login('browser-reviewer');
  await clickText('Assigned purchase reviews');
  await waitText(purchaseNumber);
  assert.equal(await evaluate('Boolean(document.querySelector(\'nav a[href="/purchases"]\'))'), false);
  await clickText('Open document');
  await waitText('Check the supplier invoice');
  await waitText('Browser seed');
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[name="reviewer"], input[type="file"]\'))'), false);
  await clickText('دری');
  await waitText('خریدهای واگذارشده برای بررسی');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'assigned purchase fits narrow Dari screens');
  await evaluate('document.querySelector(".review-assignment").scrollIntoView({block:"center"})');
  await screenshot('purchase-assigned-review-mobile-dari');
  const purchaseReviewDownloads = join(profile, 'purchase-reviewer-downloads');
  await mkdir(purchaseReviewDownloads);
  await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: purchaseReviewDownloads });
  for (const [category, filename, content] of [
    ['invoices', supplierInvoiceName, supplierInvoiceBytes],
    ['receipts', warehouseReceiptName, warehouseReceiptBytes],
  ]) {
    await evaluate(`document.querySelector('.sale-evidence a[href*="/reviews/"][href*="/${category}/"]').click()`);
    const file = await until(() => readFile(join(purchaseReviewDownloads, filename)), 'assigned purchase ' + category);
    assert.deepEqual(file, content);
  }
  console.log('REAL PURCHASE ASSIGNMENT PASS: GM MFA, independent readonly reviewer and exact evidence downloads in mobile Dari.');
  const originalPurchaseVersion = await evaluate('document.querySelector(".review-trace details code").textContent.trim()');
  const purchaseReturnReason = 'تعداد خرید را با فاکتور تأمین‌کننده برابر کنید.';
  await evaluate('document.querySelector(".review-return-action summary").click()');
  await fill('textarea[name="return_reason"]', purchaseReturnReason);
  await clickText('ثبت دلیل و بازگرداندن خرید');
  await waitText('خرید برای اصلاح بازگردانده شد.');
  await until(() => evaluate('!document.querySelector(".draft-editor") && !document.querySelector("tbody tr")'),
    'returned purchase leaves the assigned queue');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await clickText('Assigned sale reviews');
  await waitText(submittedNumber);
  assert.equal(await evaluate('Boolean(document.querySelector(\'nav a[href="/sales"]\'))'), false);
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[name="counterparty"]\'))'), false);
  await clickText('Open document');
  await waitText('Check the commercial terms');
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[name="reviewer"]\'))'), false);
  await clickText('دری');
  await waitText('اسناد واگذارشده برای بررسی');
  await waitText(invoiceName);
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[type="file"]\'))'), false);
  const downloadDir = join(profile, 'fixture-downloads');
  await mkdir(downloadDir);
  await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: downloadDir });
  await clickText('دانلود');
  const downloaded = await until(() => readFile(join(downloadDir, invoiceName)), 'downloaded invoice');
  assert.deepEqual(downloaded, invoiceBytes);
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'invoice evidence fits narrow RTL screens');
  await evaluate('document.querySelector(".sale-evidence").scrollIntoView({block:"center"})');
  await screenshot('balkh-sale-evidence-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await evaluate('document.querySelector(".draft-editor").scrollIntoView({block:"start"})');
  await screenshot('balkh-assigned-review-dari');
  console.log('REAL SALE ASSIGNMENT PASS: Jalali and customer search, MFA-confirmed GM assignment, and independent reviewer queue.');

  const returnReason = 'قیمت واحد سند را با توافق مشتری برابر کنید.';
  await evaluate('document.querySelector(".review-return-action summary").click()');
  await fill('textarea[name="return_reason"]', returnReason);
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'return form fits narrow RTL screens');
  await evaluate('document.querySelector(".review-return-action").scrollIntoView({block:"center"})');
  await screenshot('balkh-return-sale-mobile-dari');
  await clickText('ثبت دلیل و بازگرداندن');
  await waitText('سند برای اصلاح بازگردانده شد.');
  await until(() => evaluate('!document.querySelector(".draft-editor") && !document.querySelector("tbody tr")'),
    'returned sale leaves the assigned queue');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await clickText('Sign out');
  await login('browser-accountant');
  await openWorkspace('Purchases');
  await clickText('Draft documents');
  await waitText('Returned for correction');
  await clickText('Open document');
  await waitText(purchaseReturnReason);
  await waitText(supplierInvoiceName);
  await waitText(warehouseReceiptName);
  await fill('input[data-line-field="quantity"]', '3');
  await fill('textarea[name="description"]', 'Corrected purchase after review');
  await clickText('Save document changes');
  await waitText('Document changes saved.');
  await until(() => evaluate('document.querySelector(\'textarea[name="description"]\')?.value === "Corrected purchase after review"'),
    'saved purchase correction reloaded');
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'returned purchase fits narrow screens');
  await evaluate('document.querySelector(".review-return-note").scrollIntoView({block:"center"})');
  await screenshot('purchase-correction-mobile-dari');
  await clickText('ارسال دوباره برای بررسی');
  await waitText('نسخهٔ اصلاح‌شدهٔ خرید برای بررسی ارسال شد.');
  await waitText('در انتظار فاکتور تأمین‌کننده');
  await waitText(purchaseReturnReason);
  await waitText(supplierInvoiceName);
  const revisedPurchaseVersion = await evaluate('document.querySelector(".review-trace details code").textContent.trim()');
  assert.match(revisedPurchaseVersion, /^[0-9a-f]{64}$/);
  assert.notEqual(revisedPurchaseVersion, originalPurchaseVersion);
  console.log('REAL PURCHASE CORRECTION PASS: assigned return, Dari history, corrected quantity, and a new version awaiting its invoice.');
  const correctedPurchaseInvoiceName = 'فاکتور خرید اصلاح شده.pdf';
  const correctedPurchaseInvoicePath = join(profile, correctedPurchaseInvoiceName);
  const correctedPurchaseInvoiceBytes = fixtureInvoice(purchaseNumber + ' corrected');
  await writeFile(correctedPurchaseInvoicePath, correctedPurchaseInvoiceBytes);
  await chooseFixtureInvoice(correctedPurchaseInvoicePath);
  await clickText('پیوست مدرک');
  await waitText(correctedPurchaseInvoiceName);
  await waitText('فاکتور پیوست شد');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await openWorkspace('Sales');
  await clickText('Draft documents');
  await waitText('Returned for correction');
  await clickText('Open document');
  await waitText(returnReason);
  await fill('input[data-line-field="unit_price"]', '25.5000');
  await clickText('Save document changes');
  await waitText('Document changes saved.');
  await until(() => evaluate('document.querySelector(\'input[data-line-field="unit_price"]\')?.value === "25.5000"'),
    'saved correction reloaded');
  await clickText('دری');
  await evaluate('document.querySelector(".draft-editor").scrollIntoView({block:"start"})');
  await screenshot('balkh-returned-sale-dari');
  await clickText('ارسال دوباره برای بررسی');
  await waitText('نسخه‌ی اصلاح‌شده برای بررسی ارسال شد.');
  await until(() => evaluate('document.querySelector(".review-total dd")?.textContent.trim() === "76.50 AFN"'),
    'resubmitted sale reflects corrected total');
  await waitText(returnReason);
  await waitText('در انتظار فاکتور فروش');
  await waitText('مدارک نسخه‌ی برگشتی');
  await waitText(invoiceName);
  console.log('REAL SALE EVIDENCE PASS: invoice upload and verified byte-for-byte download, mobile RTL, and a fresh requirement after resubmission.');
  console.log('REAL SALE CORRECTION PASS: mobile RTL return, writer reason and correction, and a newly submitted version.');

  assert.equal(await evaluate('Boolean(document.querySelector(\'input[name="invoice_matches"]\'))'), false);
  await clickText('English');
  await clickText('Sign out');
  await login('browser-gm');
  await openWorkspace('Purchases');
  await clickText('Submitted for review');
  await waitText(purchaseNumber);
  await clickText('Open document');
  await waitText('Approve this purchase version');
  await waitText(correctedPurchaseInvoiceName);
  assert.equal(await evaluate('document.querySelector(\'input[name="invoice_matches"]\').validity.valueMissing'), true);
  await evaluate('document.querySelector(\'input[name="invoice_matches"]\').click()');
  await clickText('Approve this purchase version');
  await waitText('Commercial approval recorded.');
  await until(() => evaluate('document.querySelector(".commercial-approval")?.dataset.approved === "true"'),
    'approved purchase dossier');
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[type="file"]\'))'), false);
  assert.equal(await evaluate('document.querySelector(\'.draft-stages button[aria-pressed="true"]\').textContent.trim()'),
    'Approved purchases');
  await call('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: purchaseReviewDownloads });
  await evaluate('document.querySelector(".commercial-approval-facts a").click()');
  const confirmedPurchaseInvoice = await until(() =>
    readFile(join(purchaseReviewDownloads, correctedPurchaseInvoiceName)), 'approved purchase invoice download');
  assert.deepEqual(confirmedPurchaseInvoice, correctedPurchaseInvoiceBytes);
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'purchase approval fits narrow Dari screens');
  await evaluate('document.querySelector(".commercial-approval").scrollIntoView({block:"center"})');
  await screenshot('purchase-commercial-approved-mobile-dari');
  await evaluate('document.querySelector(".commercial-revocation summary").click()');
  const revokePurchaseReason = 'شرایط حمل خرید باید بازبینی شود.';
  await fill('textarea[name="revoke_approval_reason"]', revokePurchaseReason);
  await clickText('لغو تأیید و بازگرداندن خرید');
  await waitText('آخرین لغو تأیید');
  await waitText(revokePurchaseReason);
  await until(() => evaluate('document.querySelector(\'textarea[name="description"]\')?.closest("fieldset")?.disabled === false'),
    'the revoked purchase is editable again');
  console.log('REAL PURCHASE APPROVAL PASS: exact supplier invoice alone, verified GM, mobile Dari, and revocation history.');
  await clickText('ارسال دوباره برای بررسی');
  await waitText('در انتظار فاکتور تأمین‌کننده');
  const finalPurchaseInvoice = join(profile, 'فاکتور خرید نهایی.pdf');
  await writeFile(finalPurchaseInvoice, fixtureInvoice(purchaseNumber + ' final'));
  await chooseFixtureInvoice(finalPurchaseInvoice);
  await clickText('پیوست مدرک');
  await until(() => evaluate('Boolean(document.querySelector(\'input[name="invoice_matches"]\'))'),
    'supplier invoice ready for the final purchase approval');
  await evaluate('document.querySelector(\'input[name="invoice_matches"]\').click()');
  await clickText('تأیید تجاری این خرید');
  await until(() => evaluate('document.querySelector(".commercial-approval")?.dataset.approved === "true"'),
    'final purchase approved');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await openWorkspace('Sales');
  await clickText('Submitted for review');
  await clickText('Open document');
  await waitText('Attach this version’s invoice before approving it.');
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[name="invoice_matches"]\'))'), false);
  const correctedInvoice = join(profile, 'فاکتور اصلاح شده.pdf');
  await writeFile(correctedInvoice, fixtureInvoice(submittedNumber + ' corrected'));
  await chooseFixtureInvoice(correctedInvoice);
  await clickText('Attach evidence');
  await waitText('Evidence attached to the submitted version.');
  await clickText('دری');
  await waitText('تأیید تجاری این نسخه');
  assert.equal(await evaluate('document.querySelector(\'input[name="invoice_matches"]\').validity.valueMissing'), true);
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'commercial approval fits narrow RTL screens');
  await evaluate('document.querySelector(\'input[name="invoice_matches"]\').click()');
  await evaluate('document.querySelector(".commercial-approval").scrollIntoView({block:"center"})');
  await screenshot('balkh-commercial-approve-mobile-dari');
  await clickText('تأیید تجاری این نسخه');
  await waitText('تأیید تجاری این نسخه ثبت شد.');
  await waitText('تأیید تجاری شده');
  await until(() => evaluate('document.querySelector(".commercial-approval")?.dataset.approved === "true"'), 'approved dossier');
  assert.equal(await evaluate('Boolean(document.querySelector(\'input[type="file"]\'))'), false);
  await evaluate('document.querySelector(".commercial-approval").scrollIntoView({block:"center"})');
  await screenshot('balkh-commercial-approved-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await evaluate('document.querySelector(".commercial-revocation summary").click()');
  const revokeReason = 'مقدار یکی از اقلام فاکتور باید اصلاح شود.';
  await fill('textarea[name="revoke_approval_reason"]', revokeReason);
  await clickText('لغو تأیید و بازگرداندن سند');
  await waitText('تأیید لغو شد و سند برای اصلاح بازگشت.');
  await waitText('آخرین لغو تأیید');
  await waitText(revokeReason);
  await until(() => evaluate('Boolean(document.querySelector(\'input[data-line-field="unit_price"]\'))'), 'editing restored after revocation');
  console.log('REAL COMMERCIAL APPROVAL PASS: GM MFA, exact invoice attestation, mobile RTL, and revocation with preserved reason.');

  await clickText('ارسال دوباره برای بررسی');
  await waitText('برای تأیید، فاکتور همین نسخه را پیوست کنید.');
  await chooseFixtureInvoice(correctedInvoice);
  await clickText('پیوست مدرک');
  await waitText('تأیید تجاری این نسخه');
  await evaluate('document.querySelector(\'input[name="invoice_matches"]\').click()');
  await clickText('تأیید تجاری این نسخه');
  await waitText('تأیید تجاری این نسخه ثبت شد.');
  await clickText('English');
  await clickText('Sign out');
  await login('browser-accountant');
  await openWorkspace('Sales');
  await clickText('Approved sales');
  await clickText('Open document');
  await waitText('Allocate warehouses and post');
  await evaluate('document.querySelector(".sale-posting summary").click()');
  assert.equal(await evaluate('document.querySelector(".posting-quantity bdi").textContent'), '0 / 3');
  await chooseDraftReference('Warehouse · Line 1 · 1', 'Keeper assigned warehouse');
  await fill('.posting-allocation:first-of-type [data-allocation-quantity]', '1');
  await clickText('Add warehouse');
  await chooseDraftReference('Warehouse · Line 1 · 2', 'Restricted warehouse');
  await fill('.posting-allocation:last-of-type [data-allocation-quantity]', '2');
  await clickText('Post this sale');
  await waitText('The sale date must be in an open fiscal period.');
  execFileSync(process.env.ERP_BROWSER_TEST_PY, [process.env.ERP_BROWSER_POSTING_SEED]);
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'warehouse allocation fits narrow RTL screens');
  await evaluate('document.querySelector(".sale-posting").scrollIntoView({block:"center"})');
  await screenshot('balkh-sale-posting-mobile-dari');
  await clickText('ثبت مالی این فروش');
  await waitText('فروش ثبت مالی شد.');
  await waitText('ثبت مالی شده');
  await waitText('JE-' + submittedNumber);
  await until(() => evaluate('Boolean(document.querySelector(".posting-receipt"))'), 'posted financial receipt');
  await evaluate('document.querySelector(".posting-receipt").scrollIntoView({block:"center"})');
  await screenshot('balkh-sale-posted-mobile-dari');
  await waitText('وضعیت چک خروج گدام');
  assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('.warehouse-execution progress'),
    progress => [progress.max, progress.value]).sort((a, b) => a[0] - b[0])`), [[1, 0], [2, 0]]);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'warehouse checks fit narrow RTL screens');
  await evaluate('document.querySelector(".warehouse-execution").scrollIntoView({block:"center"})');
  await screenshot('balkh-warehouse-checks-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await waitText('Warehouse check progress');
  await waitText('Remaining to check');
  console.log('REAL FINANCIAL SALE POSTING PASS: accountant authorization, fiscal-period rejection, split allocation in RTL, and journal receipt.');
  await openWorkspace('Purchases');
  await clickText('Approved purchases');
  await openRegisterDocument(purchaseNumber);
  await waitText('Financial purchase posting');
  await waitText('فاکتور خرید نهایی.pdf');
  assert.equal(await evaluate('Boolean(document.querySelector(".commercial-revocation"))'), false);
  await clickText('دری');
  await evaluate('document.querySelector(".purchase-posting summary").click()');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'purchase posting fits narrow Dari screens');
  await evaluate('document.querySelector(".purchase-posting").scrollIntoView({block:"center"})');
  await screenshot('purchase-posting-mobile-dari');
  await clickText('ثبت مالی این خرید');
  await waitText('خرید ثبت مالی شد.');
  await until(() => evaluate('Boolean(document.querySelector(".purchase-posting.posting-receipt"))'), 'posted purchase receipt');
  assert.equal(await evaluate('document.querySelector(\'.draft-stages button[aria-pressed="true"]\').textContent.trim()'),
    'خریدهای ثبت‌شده');
  assert.match(await evaluate('document.querySelector(".purchase-posting .commercial-approval-facts").textContent'), /JE-/);
  assert.equal(await evaluate('Boolean(document.querySelector(".purchase-posting form, .commercial-revocation"))'), false);
  await evaluate('document.querySelector(".purchase-posting").scrollIntoView({block:"center"})');
  await screenshot('purchase-posted-mobile-dari');
  await waitText('ثبت برگشت کالا');
  await evaluate('document.querySelector(".purchase-return-action summary").click()');
  const receiptSource = await evaluate('document.querySelector(\'select[name="return_source"] option:nth-child(2)\').value');
  await selectValue('select[name="return_source"]', receiptSource);
  await fill('input[name="return_quantity"]', '۴');
  await fill('input[name="purchase_return_date"]', '2026-01-16');
  const physicalReturnReason = 'یک قلم از خرید آسیب دیده بود.';
  await fill('textarea[name="purchase_return_reason"]', physicalReturnReason);
  assert.equal(await evaluate('document.querySelector(".purchase-return-action button[type=submit]").disabled'), true);
  await fill('input[name="return_quantity"]', '۱');
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'purchase return fits narrow Dari screens');
  await evaluate('document.querySelector(".purchase-return-action").scrollIntoView({block:"center"})');
  await screenshot('purchase-return-mobile-dari');
  await clickText('ثبت مالی برگشت');
  await waitText('برگشت خرید ثبت شد.');
  await waitText(physicalReturnReason);
  assert.match(await evaluate('document.querySelector(".purchase-return-history").textContent'), /PRTN-.*12\.35 AFN/);
  await evaluate('document.querySelector(".purchase-return-history").scrollIntoView({block:"center"})');
  await screenshot('purchase-return-history-mobile-dari');
  console.log('REAL PURCHASE RETURN PASS: posted original receipt, Dari quantity, excess guard, and linked accounting history.');
  await evaluate('document.querySelector(".purchase-refund-history > summary").click()');
  await waitText('ثبت دریافت بازپرداخت');
  await evaluate('document.querySelector(".purchase-refund-create > summary").click()');
  await fill('input[name="purchase_refund_amount"]', '۱۳');
  await selectValue('select[name="purchase_refund_currency"]', 'USD');
  await fill('input[name="purchase_refund_rate"]', '۷۰');
  await fill('input[name="purchase_refund_date"]', '2026-01-16');
  await fill('textarea[name="purchase_refund_reason"]', 'بازپرداخت آزمایشی تأمین‌کننده.');
  await waitText('مبلغ از ماندهٔ این برگشت بیشتر است.');
  assert.equal(await evaluate('document.querySelector(".purchase-refund-create button").disabled'), true);
  await fill('input[name="purchase_refund_amount"]', '۷');
  assert.match(await evaluate('document.querySelector(".purchase-refund-create .posting-quantity").textContent'), /0\.10 USD/);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'supplier refund posting fits narrow Dari screen');
  await evaluate('document.querySelector(".purchase-refund-create").scrollIntoView({block:"center"})');
  await screenshot('purchase-refund-posting-mobile-dari');
  await clickText('ثبت مالی بازپرداخت');
  await waitText('دریافت بازپرداخت ثبت شد.');
  await waitText('ابتدا بازپرداخت ثبت‌شده');
  assert.equal(await evaluate('Boolean(document.querySelector(".purchase-return-reverse-action"))'), false);
  await waitText('بازپرداخت آزمایشی تأمین‌کننده.');
  const refundText = await evaluate('document.querySelector(".purchase-refund-history").textContent');
  assert.match(refundText, /7\.00 AFN/);
  assert.match(refundText, /0\.10 USD/);
  assert.match(refundText, /USD → AFN/);
  assert.match(refundText, /5\.35 AFN/);
  console.log('REAL SUPPLIER REFUND POSTING PASS: Dari decimal input, cap, exact currency conversion and posted accounting history.');
  await evaluate('document.querySelector(".purchase-refund-reverse-action > summary").click()');
  assert.equal(await evaluate('document.querySelector(".purchase-refund-reverse-action button").disabled'), true);
  const refundReversalReason = 'پرداخت به اشتباه برای این برگشت ثبت شده بود.';
  await fill('textarea[name="purchase_refund_reversal_reason"]', refundReversalReason);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'supplier refund reversal fits narrow Dari screens');
  await evaluate('document.querySelector(".purchase-refund-reverse-action").scrollIntoView({block:"center"})');
  await screenshot('purchase-refund-reversal-mobile-dari');
  await clickText('ثبت سند معکوس بازپرداخت');
  await waitText('سند معکوس بازپرداخت ثبت شد.');
  await waitText(refundReversalReason);
  await waitText('بازپرداخت معکوس شده');
  const refundRecord = await evaluate('document.querySelector(".purchase-refund-reversal-record").textContent');
  assert.match(refundRecord, /سند دریافت نقدی.*JE-.*سند حساب تأمین‌کننده.*JE-/);
  await evaluate('document.querySelector(".purchase-refund-reversal-record").scrollIntoView({block:"center"})');
  await screenshot('purchase-refund-reversal-record-mobile-dari');
  console.log('REAL SUPPLIER REFUND REVERSAL PASS: scoped history, exact currencies, two reversal journals and unblocked return on mobile Dari.');
  await waitText('معکوس‌کردن برگشت');
  await evaluate('document.querySelector(".purchase-return-reverse-action summary").click()');
  assert.equal(await evaluate('document.querySelector(".purchase-return-reverse-action button").disabled'), true);
  const reversalReason = 'بازبینی رسید نشان داد قلم سالم است.';
  await fill('textarea[name="purchase_return_reversal_reason"]', reversalReason);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'purchase return reversal fits narrow Dari screens');
  await evaluate('document.querySelector(".purchase-return-reverse-action").scrollIntoView({block:"center"})');
  await screenshot('purchase-return-reversal-mobile-dari');
  await clickText('ثبت سند معکوس برگشت');
  await waitText('سند معکوس برگشت ثبت شد.');
  await waitText(reversalReason);
  await waitText('برگشت معکوس شده');
  assert.equal(await evaluate('Boolean(document.querySelector(".purchase-return-reverse-action"))'), false);
  await evaluate('document.querySelector(".purchase-return-reversal-record").scrollIntoView({block:"center"})');
  await screenshot('purchase-return-reversal-record-mobile-dari');
  console.log('REAL PURCHASE RETURN REVERSAL PASS: required reason, preserved history and compensating journal on mobile Dari.');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await waitText('Posted purchases');
  console.log('REAL FINANCIAL PURCHASE POSTING PASS: supplier invoice alone, accountant posting, mobile Dari and journal receipt.');
  await clickText('Approved purchases');
  await openRegisterDocument('PI-CANCEL-BROWSER');
  await waitText('Cancel purchase');
  await waitText('فاکتور خرید لغوشده.pdf');
  await clickText('دری');
  await evaluate('document.querySelector(".purchase-cancellation summary").click()');
  assert.equal(await evaluate('document.querySelector(".purchase-cancellation form button").disabled'), true);
  const cancellationReason = 'تأمین‌کننده سفارش را لغو کرد.';
  await fill('textarea[name="purchase_cancellation_reason"]', cancellationReason);
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'purchase cancellation fits narrow Dari screens');
  await evaluate('document.querySelector(".purchase-cancellation").scrollIntoView({block:"center"})');
  await screenshot('purchase-cancellation-mobile-dari');
  await clickText('تأیید لغو خرید');
  await waitText('خرید لغو شد.');
  await until(() => evaluate('Boolean(document.querySelector("section.purchase-cancellation"))'), 'cancelled purchase record');
  await waitText(cancellationReason);
  await waitText('فاکتور خرید لغوشده.pdf');
  assert.equal(await evaluate('document.querySelector(\'.draft-stages button[aria-pressed="true"]\').textContent.trim()'),
    'خریدهای لغوشده');
  assert.equal(await evaluate('Boolean(document.querySelector(".purchase-posting, .commercial-revocation, .purchase-cancellation form"))'), false);
  await evaluate('document.querySelector(".purchase-cancellation").scrollIntoView({block:"center"})');
  await screenshot('purchase-cancelled-mobile-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await waitText('Cancelled purchases');
  console.log('REAL PURCHASE CANCELLATION PASS: authorized accountant, required reason, preserved invoice and read-only Dari register.');
  await clickText('Customers and suppliers');
  await until(() => evaluate('Boolean(document.querySelector(\'button[aria-label="Details: Browser seed"]\'))'), 'supplier detail');
  await evaluate('document.querySelector(\'button[aria-label="Details: Browser seed"]\').click()');
  await waitText('Account statement');
  await evaluate('document.querySelector(".party-ledger-panel > summary").click()');
  await waitText('Supplier payable');
  const ledgerBalance = kind => evaluate('document.querySelector("[data-ledger-balance=' + kind + ']")?.textContent');
  await until(async () => (await ledgerBalance('closing'))?.includes('37.04 AFN'), 'supplier payable including reversals');
  const ledgerRows = await evaluate('document.querySelector(".party-ledger-register tbody").textContent');
  for (const reference of ['PI-', 'PRTN-', 'SRF-']) assert.ok(ledgerRows.includes(reference), reference);
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await fill('input[name="ledger_from"]', '2026-01-16');
  await clickText('نمایش گردش');
  await until(async () => (await ledgerBalance('opening'))?.includes('37.04 AFN'), 'opening balance from the original purchase');
  assert.match(await ledgerBalance('closing'), /37\.04 AFN/);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'party ledger fits narrow Dari screens');
  await evaluate('document.querySelector(".party-ledger-balances").scrollIntoView({block:"center"})');
  await screenshot('supplier-ledger-mobile-dari');
  const relatedPurchase = await evaluate('document.querySelector(".party-ledger-source-link").getAttribute("href")');
  assert.match(relatedPurchase, /^\/purchases\/posted\/\d+$/);
  await clickText('باز کردن خرید مرتبط');
  await until(() => evaluate(`document.querySelector(".draft-editor h3")?.textContent.trim() === ${literal(purchaseNumber)}`),
    'exact purchase opened from the refund or return');
  assert.equal(await evaluate('location.pathname'), relatedPurchase);
  await waitText('فاکتور خرید نهایی.pdf');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await clickText('Customers and suppliers');
  await until(() => evaluate('Boolean(document.querySelector(\'button[aria-label="Details: Browser created"]\'))'), 'customer detail');
  await evaluate('document.querySelector(\'button[aria-label="Details: Browser created"]\').click()');
  await waitText('Account statement');
  await evaluate('document.querySelector(".party-ledger-panel > summary").click()');
  await waitText('Customer receivable');
  await clickText('Open source document');
  await until(() => evaluate(`document.querySelector(".draft-editor h3")?.textContent.trim() === ${literal(submittedNumber)}`),
    'exact posted sale opened from the receivable');
  assert.match(await evaluate('location.pathname'), /^\/sales\/posted\/\d+$/);
  await waitText('Warehouse check progress');
  console.log('REAL LEDGER SOURCE LINKS PASS: related supplier purchase on mobile Dari and exact posted customer sale.');
  console.log('REAL SUPPLIER LEDGER PASS: currency/type, opening and closing balances, source references and mobile Dari.');
  execFileSync(process.env.ERP_BROWSER_TEST_PY, [process.env.ERP_BROWSER_TRANSIT_SEED]);
  await openWorkspace('Purchases');
  await clickText('Approved purchases');
  await openRegisterDocument('PI-TRANSIT-BROWSER');
  await waitText('transit-invoice.pdf');
  await evaluate('document.querySelector(".purchase-posting summary").click()');
  await waitText('Posting records the supplier payable and the goods in transit.');
  await clickText('Post this purchase');
  await waitText('Purchase posted.');
  await until(() => evaluate('Boolean(document.querySelector(".purchase-posting.posting-receipt"))'), 'transit purchase posting receipt');
  console.log('REAL TRANSIT PURCHASE POSTING PASS: approved supplier invoice, multi-line purchase, and Transit posting receipt.');
  await clickText('Sign out');
  await login('browser-keeper');
  await clickText('Warehouses');
  await waitText('Keeper assigned warehouse');
  await clickText('Details');
  await waitText('Warehouse check queue');
  await waitText(submittedNumber);
  assert.equal(await evaluate('document.querySelector(".warehouse-execution").textContent.includes("Restricted warehouse")'), false);
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await waitText('موجودی گدام');
  await evaluate('document.querySelector(".warehouse-stock-panel > summary").click()');
  await until(() => evaluate('Boolean(document.querySelector(\'[data-stock-on-hand="4"]\'))'), 'assigned warehouse recorded stock');
  await clickText('گردش کالا');
  await until(() => evaluate('Array.from(document.querySelectorAll(".warehouse-movement-history [data-movement-quantity]")).map(row => Number(row.dataset.movementQuantity)).join() === "-1,5"'),
    'assigned warehouse movements with exact signed quantities');
  assert.equal(await evaluate('document.querySelector(".warehouse-stock-panel").textContent.includes("Restricted warehouse")'), false);
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'warehouse stock fits narrow Dari screens');
  await evaluate('document.querySelector(".warehouse-movement-register").scrollIntoView({block:"center"})');
  await screenshot('warehouse-stock-mobile-dari');
  await evaluate('document.querySelector(".warehouse-stock-panel > summary").click()');
  console.log('REAL WAREHOUSE STOCK PASS: assigned warehouse stock and signed movement history on mobile Dari.');
  await clickText('انتخاب مقدار');
  await fill('.warehouse-execution input[inputmode="numeric"]', '۱');
  await evaluate('document.querySelector(".warehouse-execution-list form").scrollIntoView({block:"center"})');
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'keeper queue fits narrow RTL screens');
  await screenshot('balkh-warehouse-keeper-mobile-dari');
  await clickText('صدور چک خروج');
  await waitText('چک خروج صادر شد');
  await waitText('قلمی برای صدور چک در این گدام پیدا نشد.');
  console.log('REAL WAREHOUSE CHECK PASS: scoped Keeper queue, Dari quantity input, check issuance and updated availability.');
  await waitText('کالای در راه');
  await evaluate(`document.querySelector('.warehouse-transit-panel > summary').click()`);
  await waitText('کالای خشک در راه');
  await until(() => evaluate(`document.querySelector('.warehouse-transit-list').children.length === 2`), 'only the two assigned lots');
  await fill('input[name="transit_search"]', 'TRANSIT-DRY');
  await evaluate(`document.querySelector('.warehouse-transit-panel form').requestSubmit()`);
  await until(() => evaluate(`document.querySelector('.warehouse-transit-list')?.children.length === 1`), 'product search within warehouse');
  await evaluate('document.querySelector(".warehouse-stock-panel > summary").click()');
  const transitStock = () => evaluate(`Array.from(document.querySelectorAll('.warehouse-stock-items > li')).find(row =>
    row.textContent.includes('TRANSIT-DRY'))?.querySelector('[data-stock-on-hand]').dataset.stockOnHand`);
  await until(() => evaluate(`Boolean(document.querySelector('.warehouse-stock-items'))`), 'stock before physical receipts');
  assert.equal(await transitStock(), undefined);
  for (const [quantity, date, balance] of [['۲', '2026-01-19', '2'], ['۳', '2026-01-20', '5']]) {
    await clickText('ثبت دریافت واقعی');
    await fill('input[name="transit_receive_quantity"]', quantity);
    await fill('input[name="transit_receive_date"]', date);
    await clickText('ثبت رسید');
    await waitText('رسید ثبت شد.');
    await until(async () => await transitStock() === balance, 'open stock panel refreshed from the receipt');
  }
  await until(() => evaluate(`document.querySelector('.warehouse-transit-list')?.children.length === 1`), 'receipt totals refreshed');
  const lotNumbers = await evaluate(`Array.from(document.querySelectorAll('.warehouse-transit-quantities dd bdi:first-child')).map(item => item.textContent)`);
  assert.deepEqual(lotNumbers, ['۹', '۴', '۵']);
  assert.equal(await evaluate(`document.querySelector('.warehouse-transit-list').children.length`), 1);
  await clickText('رسیدهای محموله');
  await until(() => evaluate(`document.querySelectorAll('.warehouse-transit-receipts tbody tr').length === 2`), 'both partial receipts');
  assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('.warehouse-transit-receipts tbody tr')).map(row =>
    Array.from(row.querySelectorAll('td > bdi')).map(cell => cell.textContent))`), [['۳', '۳', '۰'], ['۲', '۲', '۰']]);
  await until(() => evaluate(`(() => { const receipts = document.querySelector('.warehouse-transit-receipt-table');
    return document.documentElement.scrollWidth <= innerWidth && receipts.scrollWidth <= receipts.clientWidth; })()`),
  'transit receipts fit narrow Dari screens');
  await evaluate(`document.querySelector('.warehouse-transit-list li').scrollIntoView({block:'center'})`);
  await screenshot('warehouse-transit-dari');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await waitText('Transit dry goods');
  await waitText('Customer custody');
  console.log('REAL TRANSIT REGISTER PASS: exact partial receipts, warehouse scope, bilingual labels and quantities.');
  await clickText('Sign out');
  await login('browser-gm');
  await clickText('Warehouses');
  await waitText('Keeper assigned warehouse');
  await until(() => evaluate(`Boolean(document.querySelector('button[aria-label="Details: Keeper assigned warehouse"]'))`), 'GM warehouse details');
  await evaluate(`document.querySelector('button[aria-label="Details: Keeper assigned warehouse"]').click()`);
  await waitText('Warehouse checks awaiting handover');
  await waitText(submittedNumber);
  await clickText('دری');
  await call('Emulation.setDeviceMetricsOverride', { width: 360, height: 800, deviceScaleFactor: 1, mobile: false });
  await clickText('بررسی تحویل');
  assert.equal(await evaluate('document.querySelector(".warehouse-execution-list form button[type=submit]").disabled'), true);
  await evaluate('document.querySelector(".warehouse-execution-list form input[type=checkbox]").click()');
  await evaluate('document.querySelector(".warehouse-execution-list form").scrollIntoView({block:"center"})');
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'handover confirmation fits narrow RTL screens');
  await screenshot('balkh-warehouse-handover-mobile-dari');
  await clickText('ثبت تحویل واقعی');
  await waitText('تحویل واقعی ثبت شد');
  await waitText('چکی در انتظار تأیید تحویل نیست.');
  await evaluate('document.querySelector(".warehouse-stock-panel > summary").click()');
  await clickText('انتقال به گدام دیگر');
  await clickText('انتخاب گدام مقصد');
  await clickText('گدام محدود');
  await fill('input[name="transfer_quantity"]', '۵');
  await fill('input[name="transfer_date"]', '2026-01-17');
  await fill('input[name="transfer_reference"]', 'TRF-BROWSER');
  await fill('textarea[name="transfer_reason"]', 'انتقال کالا به گدام دوم.');
  await waitText('تعداد از موجودی مبدأ بیشتر است.');
  assert.equal(await evaluate('document.querySelector(".warehouse-transfer-form button[type=submit]").disabled'), true);
  await fill('input[name="transfer_quantity"]', '۲');
  await until(() => evaluate('document.documentElement.scrollWidth <= innerWidth'), 'warehouse transfer fits narrow Dari screens');
  await evaluate('document.querySelector(".warehouse-transfer-form").scrollIntoView({block:"center"})');
  await screenshot('warehouse-transfer-mobile-dari');
  await clickText('ثبت انتقال');
  await waitText('انتقال ثبت شد.');
  await until(() => evaluate('Boolean(document.querySelector(\'[data-stock-on-hand="2"]\'))'), 'source stock refreshed after transfer');
  await clickText('گردش کالا');
  await until(() => evaluate(`Array.from(document.querySelectorAll('.warehouse-movement-history tbody tr'))
    .some(row => row.textContent.includes('انتقال خروجی') && row.querySelector('[data-movement-quantity="-2"]'))`),
  'outgoing transfer appears in movement history with signed quantity');
  console.log('REAL WAREHOUSE TRANSFER PASS: mobile Dari input, scoped destination, source-stock guard and refreshed movement history.');
  await until(() => evaluate(`(() => { const register = document.querySelector('.warehouse-movement-register');
    return register.scrollWidth <= register.clientWidth; })()`), 'transfer actions fit the narrow movement register');
  await evaluate('document.querySelector(".warehouse-movement-actions button").focus()');
  await clickText('جزئیات انتقال');
  await until(() => evaluate(`Boolean(document.querySelector('.warehouse-transfer-detail[open] dl'))`), 'posted transfer detail');
  assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('.warehouse-transfer-detail dd')).map(item => item.textContent)`),
    ['گدام مجاز', 'گدام محدود', '۲', '۱۴۰۴/۱۰/۲۷', 'TRF-BROWSER', 'انتقال کالا به گدام دوم.']);
  assert.equal(await evaluate(`document.querySelector('.warehouse-transfer-detail').contains(document.activeElement)`), true);
  await until(() => evaluate(`(() => { const dialog = document.querySelector('.warehouse-transfer-detail');
    return dialog.getBoundingClientRect().width <= innerWidth && dialog.scrollWidth <= dialog.clientWidth; })()`),
  'transfer detail fits narrow Dari screens');
  await screenshot('warehouse-transfer-details-mobile-dari');
  await clickText('بستن');
  await until(() => evaluate(`!document.querySelector('.warehouse-transfer-detail') &&
    document.activeElement === document.querySelector('.warehouse-movement-actions button')`), 'transfer details restores focus');
  await call('Emulation.clearDeviceMetricsOverride');
  await clickText('English');
  await evaluate(`document.querySelector('button[aria-label="Details: Restricted warehouse"]').click()`);
  await until(() => evaluate(`Boolean(document.querySelector('.warehouse-stock-panel:not([open]) > summary'))`), 'destination stock panel');
  await evaluate(`document.querySelector('.warehouse-stock-panel > summary').click()`);
  await clickText('Stock movements');
  await clickText('Transfer details');
  await until(() => evaluate(`Boolean(document.querySelector('.warehouse-transfer-detail[open] time'))`), 'incoming transfer detail');
  assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('.warehouse-transfer-detail dd')).map(item => item.textContent)`),
    ['Keeper assigned warehouse', 'Restricted warehouse', '2', '2026-01-17', 'TRF-BROWSER', 'انتقال کالا به گدام دوم.']);
  await clickText('Close');
  console.log('REAL WAREHOUSE TRANSFER DETAIL PASS: exact source and destination from both legs, bilingual details, mobile layout and focus.');
  console.log('REAL WAREHOUSE HANDOVER PASS: GM MFA, explicit confirmation, and pending queue update on mobile.');
} catch (error) {
  if (ws?.readyState === WebSocket.OPEN) {
    await screenshot('failure').catch(() => {});
    await writeFile(join(evidence, 'failure.txt'), String(error.stack || error)).catch(() => {});
  }
  throw error;
} finally {
  ws?.close();
  chrome.kill();
  await Promise.race([new Promise(resolve => chrome.once('exit', resolve)), sleep(2000)]);
  await writeFile(join(evidence, 'api-trace.json'), JSON.stringify(apiTrace, null, 2)).catch(() => {});
  console.log('Browser API trace (method/path/status only):', JSON.stringify(apiTrace));
  await rm(profile, { recursive: true, force: true, maxRetries: 3 }).catch(() => {});
}
