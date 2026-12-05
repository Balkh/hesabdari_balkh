import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const read = (path) => readFile(new URL(path, import.meta.url), 'utf8');

test('draft form input preserves partial lines and decimal precision, and sends explicit sale removals', async () => {
  const { draftChanges, draftIsComplete, draftPayload, normalizeDraftDigits, readDraftValues } =
    await import('../src/pages/draftForm.ts');
  const incomplete = readDraftValues('sales', { sale_date: '2026-01-15', lines: [{ quantity: 2 }] });
  assert.deepEqual(draftPayload('sales', incomplete), { sale_date: '2026-01-15', lines: [{ quantity: 2 }] });
  assert.equal(draftIsComplete('sales', draftPayload('sales', incomplete)), false);
  const normalized = normalizeDraftDigits('۱۲٫٣۴۵۶');
  assert.equal(normalized, '12.3456');
  const sale = readDraftValues('sales', {
    customer: 4, currency: 'AFN', sale_date: '2026-01-15', channel: 'RETAIL', payment_mode: 'CREDIT',
    lines: [{ id: 2, product: 4, unit: 1, quantity: 2, unit_price: normalized },
      { id: 3, product: 5, unit: 1, quantity: 1, unit_price: '1.0000' }],
  });
  const before = draftPayload('sales', sale, true);
  const after = draftPayload('sales', { ...sale, lines: [sale.lines[0]] }, true);
  assert.equal(draftIsComplete('sales', after), true);
  assert.deepEqual(draftChanges('sales', before, after), { lines: after.lines, removed_lines: [{ id: 3 }] });
  const invalid = { ...sale, lines: [{ key: 1, fields: { unit_price: '12.34567' } }] };
  assert.equal(draftPayload('sales', invalid), null);
});

test('frontend foundation has bilingual and directional architecture', async () => {
  const source = await read('../src/i18n/translations.ts');
  assert.match(source, /fa:/);
  assert.match(source, /en:/);
  assert.match(source, /rtl/);
  assert.match(source, /ltr/);
});

test('design system exposes shared primitives and tokens', async () => {
  const exports = await read('../src/components/index.ts');
  const tokens = await read('../src/theme/tokens.ts');
  assert.match(exports, /Button/);
  assert.match(exports, /Card/);
  assert.match(exports, /StatusBadge/);
  assert.match(tokens, /colors/);
  assert.match(tokens, /spacing/);
  assert.match(tokens, /radius/);
});

test('api client uses relative api boundary and structured errors', async () => {
  const source = await read('../src/services/api.ts');
  assert.match(source, /\/api\/v1/);
  assert.match(source, /response\.ok/);
  assert.match(source, /ApiError/);
});

test('application shell defines route boundary and avoids business workflows', async () => {
  const source = await read('../src/app/App.tsx');
  assert.match(source, /BrowserRouter/);
  assert.match(source, /Routes/);
  assert.match(source, /path="\/"/);
  assert.match(source, /path="\/about"/);
});

test('real API client sends same-origin CSRF requests and verifies admitted session', async () => {
  const { login, logout, getFiscalPeriods, ApiRequestError } = await import('../src/services/api.ts');
  const originalFetch = globalThis.fetch;
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const requests = [];
  const token = 'A'.repeat(32);
  const rotatedToken = 'C'.repeat(32);
  const user = { id: 7, username: 'fixture' };
  let responder = (path) => {
    if (path.endsWith('/csrf/')) {
      document.cookie = 'csrftoken=' + token;
      return { csrf: 'cookie-set' };
    }
    if (path.endsWith('/login/')) document.cookie = 'csrftoken=' + rotatedToken;
    return path.endsWith('/logout/') ? { status: 'logged_out' } : user;
  };
  Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: '' } });
  globalThis.fetch = async (path, init) => {
    requests.push({ path, init });
    const result = responder(path);
    return new Response(JSON.stringify(result.body ?? result), { status: typeof result.status === 'number' ? result.status : 200 });
  };
  try {
    assert.deepEqual(await login({ username: 'fixture', password: 'synthetic', totp_code: '123456' }), user);
    assert.deepEqual(requests.map(r => r.path), ['/api/v1/security/csrf/', '/api/v1/security/auth/login/', '/api/v1/security/me/']);
    assert.equal(requests[1].init.headers['X-CSRFToken'], token);
    assert.equal(requests[1].init.credentials, 'same-origin');
    assert.equal(requests[1].init.redirect, 'error');
    assert.equal(requests[1].init.cache, 'no-store');
    assert.equal(JSON.parse(requests[1].init.body).totp_code, '123456');
    await logout();
    assert.equal(requests.at(-1).path, '/api/v1/security/auth/logout/');
    assert.equal(requests.at(-1).init.headers['X-CSRFToken'], rotatedToken);
    assert.equal(requests.filter(request => request.path.endsWith('/csrf/')).length, 1);
    const before = requests.length;
    await assert.rejects(login({ username: 'fixture', password: 'synthetic', totp_code: '123456', recovery_code: 'synthetic' }), { code: 'choose_one_mfa' });
    assert.equal(requests.length, before);
    responder = path => path.endsWith('/csrf/') ? {} : { status: 401, body: { error: 'mfa_verification_required' } };
    await assert.rejects(login({ username: 'fixture', password: 'synthetic' }), { status: 401, code: 'mfa_verification_required' });
    assert.equal(requests.at(-1).path, '/api/v1/security/auth/login/');
    responder = path => path.endsWith('/csrf/') ? {} : path.endsWith('/login/') ? user : { id: 8, username: 'other' };
    await assert.rejects(login({ username: 'fixture', password: 'synthetic' }), { code: 'session_mismatch' });
    responder = () => ({ status: 403, body: { error: { code: 'http_403', message: 'Denied' } } });
    await assert.rejects(getFiscalPeriods(), { status: 403, code: 'http_403' });
    responder = () => ({ body: [{ id: 1, name: 'FY', start_date: '2026-01-01', end_date: '2026-12-31', start_date_jalali: '1404-10-11', end_date_jalali: '1405-10-10', status: 'OPEN' }] });
    assert.equal((await getFiscalPeriods())[0].start_date_jalali, '1404-10-11');
    responder = () => ({ body: [{ id: 1 }] });
    await assert.rejects(getFiscalPeriods(), { code: 'invalid_response' });
    document.cookie = '';
    responder = () => ({});
    await assert.rejects(logout(), { code: 'csrf_unavailable' });
    assert.equal(requests.at(-1).path, '/api/v1/security/csrf/');
    document.cookie = 'csrftoken=invalid';
    responder = () => ({ status: 429, body: { error: { code: 'http_429' } } });
    const throttled = requests.length;
    await assert.rejects(logout(), { status: 429 });
    assert.deepEqual(requests.slice(throttled).map(request => request.path), ['/api/v1/security/csrf/']);
    assert.ok(ApiRequestError.prototype instanceof Error);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
    else delete globalThis.document;
  }
});

test('development proxy binds to loopback without broad host or CORS trust', async () => {
  const source = await read('../vite.config.ts');
  assert.match(source, /host: "127\.0\.0\.1"/);
  assert.doesNotMatch(source, /allowedHosts:\s*true/);
  assert.match(source, /cors:\s*false/);
  assert.match(source, /strictPort:\s*true/);
});

test('financial workspace is hidden during pending and unconfirmed logout', async () => {
  const { workspaceVisible } = await import('../src/app/workspaceVisibility.ts');
  assert.equal(workspaceVisible(false, false), true);
  assert.equal(workspaceVisible(true, false), false);
  assert.equal(workspaceVisible(false, true), false);
  assert.equal(workspaceVisible(true, true), false);
  const source = await read('../src/app/App.tsx');
  assert.match(source, /session.state !== "authenticated" \|\| !workspaceVisible\(busy, logoutError\)/);
  assert.ok(source.indexOf('!workspaceVisible(busy, logoutError)') < source.indexOf('<Routes>'));
});

test('party input helpers preserve shared identity and never overwrite absent fields', async () => {
  const { emptyParty, editableParty, changedPartyInput, cleanPartyInput, validPartyInput } = await import('../src/pages/partyForm.ts');
  const input = { ...emptyParty(), name: '  Alpha  ', name_fa: 'الف', is_supplier: true, phone: ' 123 ' };
  assert.equal(validPartyInput(input), true);
  assert.equal(validPartyInput({ ...input, is_customer: false, is_supplier: false }), false);
  assert.equal(validPartyInput({ ...input, name: '  ' }), false);
  assert.equal(validPartyInput({ ...input, phone: 'x'.repeat(51) }), false);
  const cleaned = cleanPartyInput(input);
  assert.equal(cleaned.name, 'Alpha');
  assert.equal(cleaned.phone, '123');
  assert.deepEqual(changedPartyInput(input, { ...input, name_fa: 'جدید' }), { name_fa: 'جدید' });
  assert.deepEqual(changedPartyInput(input, { ...input, is_supplier: false }), { is_supplier: false });
  assert.deepEqual(changedPartyInput(input, cleaned), {});
  const summary = { id: 1, name: 'Alpha', name_fa: '', is_customer: true, is_supplier: false, is_active: true };
  assert.equal(editableParty(summary), null);
  assert.equal(editableParty({ ...summary, phone: '', address: '', note: '' }).name, 'Alpha');
});

test('party transport validates projections, pagination, CSRF, mutations and denied requests', async () => {
  const { getParties, getParty, createParty, updateParty, setPartyActive } = await import('../src/services/api.ts');
  const originalFetch = globalThis.fetch;
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const requests = [];
  const token = 'B'.repeat(32);
  const summary = { id: 7, name: 'Alpha', name_fa: 'الف', is_customer: true, is_supplier: true, is_active: true };
  const page = { count: 1, page: 1, page_size: 25, results: [summary] };
  let responder = path => path.includes('/parties/?') ? page : summary;
  Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: 'csrftoken=' + token } });
  globalThis.fetch = async (path, init) => {
    requests.push({ path, init });
    const result = responder(path, init);
    return new Response(JSON.stringify(result.body ?? result), { status: typeof result.status === 'number' ? result.status : 200 });
  };
  try {
    const controller = new AbortController();
    assert.deepEqual(await getParties({ page: 1, page_size: 25, q: 'الف & x', role: 'both', active: 'true' }, controller.signal), page);
    const url = new URL(requests.at(-1).path, 'https://example.test');
    assert.equal(url.searchParams.get('q'), 'الف & x');
    assert.equal(url.searchParams.get('role'), 'both');
    assert.equal(url.searchParams.get('active'), 'true');
    assert.equal(requests.at(-1).init.signal, controller.signal);
    assert.equal(requests.at(-1).init.cache, 'no-store');
    responder = () => ({ ...page, results: [{ ...summary, phone: 'must not be retained', balance: 12 }] });
    assert.deepEqual(await getParties({ page: 1, page_size: 25 }), page);
    responder = () => ({ ...page, results: [{ ...summary, is_customer: 'true' }] });
    await assert.rejects(getParties({ page: 1, page_size: 25 }), { code: 'invalid_response' });
    responder = () => ({ ...page, page: 2 });
    await assert.rejects(getParties({ page: 1, page_size: 25 }), { code: 'invalid_response' });
    responder = () => summary;
    assert.deepEqual(await getParty(7), summary);
    responder = () => ({ ...summary, phone: '123', address: '', note: '', balance: 12 });
    assert.deepEqual(await getParty(7), { ...summary, phone: '123', address: '', note: '' });
    responder = () => ({ ...summary, phone: '123' });
    await assert.rejects(getParty(7), { code: 'invalid_response' });
    responder = () => ({ ...summary, id: 8 });
    await assert.rejects(getParty(7), { code: 'invalid_response' });
    responder = path => path.endsWith('/csrf/') ? {} : { id: 7 };
    const input = { name: 'Alpha', name_fa: '', is_customer: true, is_supplier: false, phone: '', address: '', note: '' };
    const beforeCreate = requests.length;
    assert.equal(await createParty(input, controller.signal), 7);
    assert.deepEqual(requests.slice(beforeCreate).map(request => request.path), ['/api/v1/parties/']);
    assert.equal(requests.at(-1).init.method, 'POST');
    assert.equal(requests.at(-1).init.headers['X-CSRFToken'], token);
    assert.equal(requests.at(-1).init.credentials, 'same-origin');
    assert.deepEqual(JSON.parse(requests.at(-1).init.body), input);
    assert.equal(await updateParty(7, { name_fa: 'جدید' }), 7);
    assert.equal(requests.at(-1).init.method, 'PATCH');
    assert.deepEqual(JSON.parse(requests.at(-1).init.body), { name_fa: 'جدید' });
    assert.equal(await setPartyActive(7, false, 'test'), 7);
    assert.equal(requests.at(-1).path, '/api/v1/parties/7/active/');
    assert.deepEqual(JSON.parse(requests.at(-1).init.body), { is_active: false, reason: 'test' });
    responder = path => path.endsWith('/csrf/') ? {} : { status: 403, body: { error: { code: 'http_403' } } };
    await assert.rejects(updateParty(7, { name: 'Denied' }), { status: 403 });
    responder = path => path.endsWith('/csrf/') ? {} : { id: 8 };
    await assert.rejects(updateParty(7, { name: 'Mismatch' }), { code: 'invalid_response' });
    const aborted = new AbortController();
    aborted.abort();
    const before = requests.length;
    await assert.rejects(createParty(input, aborted.signal), { name: 'AbortError' });
    assert.equal(requests.length, before);
  } finally {
    globalThis.fetch = originalFetch;
    if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
    else delete globalThis.document;
  }
});

test('party workspace has permission-gated navigation and bilingual controls', async () => {
  const { translations } = await import('../src/i18n/translations.ts');
  assert.deepEqual(Object.keys(translations.fa).sort(), Object.keys(translations.en).sort());
  const shell = await read('../src/app/App.tsx');
  const page = await read('../src/pages/PartiesPage.tsx');
  assert.match(shell, /path: "\/parties", label: t.parties, allowed: partyAccess.state === "allowed"/);
  assert.match(shell, /<PartyAccessGate>/);
  assert.match(page, /getParties\(\{ page: 1, page_size: 1 \}/);
  assert.match(page, /mutation.current\?\.abort\(\)/);
  assert.match(page, /if \(denied\(error\)\) onDenied\(\)/);
  assert.doesNotMatch(page, /localStorage|sessionStorage|setInterval|\/security\/me/);
});


test('shared token styles are reused across login and operational lists', async () => {
  const shared = await read('../src/theme/sharedStyles.ts');
  const shell = await read('../src/app/App.tsx');
  const party = await read('../src/pages/PartiesPage.tsx');
  const lists = await read('../src/pages/OperationalLists.tsx');
  assert.match(shared, /tokens\.spacing/);
  assert.match(shared, /tokens\.colors/);
  assert.match(shared, /tokens\.radius/);
  for (const page of [shell, party, lists]) {
    assert.match(page, /from "\.\.\/theme\/sharedStyles"/);
    assert.doesNotMatch(page, /const (fieldStyle|cellStyle|cell) =/);
  }
  for (const page of [party, lists]) {
    assert.match(page, /style=\{tableStyle\}/);
    assert.match(page, /style=\{cellStyle\}/);
  }
});


test('catalog uses one bounded transport and one workspace for both identities', async () => {
  const { getCatalog, getCatalogIdentity, createCatalogIdentity, updateCatalogIdentity, setCatalogIdentityActive } = await import('../src/services/api.ts');
  const previous = globalThis.fetch;
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const row = { id: 5, name: 'Alpha', name_fa: 'الف', is_active: true };
  const calls = [];
  let reply;
  Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: 'csrftoken=' + 'A'.repeat(32) } });
  globalThis.fetch = async (path, init) => {
    calls.push({ path, init });
    return new Response(JSON.stringify(path.endsWith('/csrf/') ? {} : reply), { status: 200 });
  };
  try {
    for (const resource of ['categories', 'uom']) {
      reply = { count: 1, page: 1, page_size: 25, results: [{ ...row, price: 12 }] };
      assert.deepEqual((await getCatalog(resource, { page: 1, page_size: 25, q: 'الف &' })).results, [row]);
      assert.equal(new URL(calls.at(-1).path, 'https://example.test').searchParams.get('q'), 'الف &');
      reply = row;
      assert.deepEqual(await getCatalogIdentity(resource, 5), row);
      reply = { id: 5 };
      assert.equal(await createCatalogIdentity(resource, { name: 'Alpha', name_fa: '' }), 5);
      assert.equal(await updateCatalogIdentity(resource, 5, { name_fa: 'جدید' }), 5);
      assert.equal(calls.at(-1).init.method, 'PATCH');
      assert.equal(await setCatalogIdentityActive(resource, 5, false, ''), 5);
      assert.equal(calls.at(-1).path, '/api/v1/' + resource + '/5/active/');
      reply = { ...row, id: 6 };
      await assert.rejects(getCatalogIdentity(resource, 5), { code: 'invalid_response' });
    }
    await assert.rejects(getCatalog('../security', { page: 1, page_size: 1 }), { code: 'invalid_catalog_resource' });
  } finally {
    globalThis.fetch = previous;
    if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
    else delete globalThis.document;
  }
  const shell = await read('../src/app/App.tsx');
  const page = await read('../src/pages/CatalogPage.tsx');
  assert.match(shell, /<CatalogRoute resource="categories"/);
  assert.match(shell, /<CatalogRoute resource="uom"/);
  assert.match(page, /from "\.\.\/theme\/sharedStyles"/);
  assert.doesNotMatch(page, /localStorage|sessionStorage|setInterval|#[0-9a-fA-F]{3,8}\b/);
});

test('product transport preserves exact decimals, strips private list fields and rejects incomplete detail', async () => {
  const { getProducts, getProduct, createProduct, updateProduct, setProductActive, editableProduct } = await import('../src/services/api.ts');
  const { emptyProductForm, productInput, productChanges } = await import('../src/pages/productForm.ts');
  const previous = globalThis.fetch, descriptor = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const minimum = { id: 7, code: 'ITEM', name: 'Product', name_fa: 'کالا', primary_uom_id: 2, secondary_uom_id: null };
  const summary = { ...minimum, category_id: 1, is_active: true };
  const full = { ...summary, barcode: '', brand: '', description: '', conversion_factor: '1.2500', min_stock: '0.000', ref_purchase_price: '1234567890123456.1234', ref_sales_price: null, max_stock: null, reorder_point: null };
  let reply; const calls = [];
  Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: 'csrftoken=' + 'A'.repeat(32) } });
  globalThis.fetch = async (path, init) => { calls.push({ path, init }); return new Response(JSON.stringify(path.endsWith('/csrf/') ? {} : reply), { status: 200 }); };
  try {
    const labels = { category_label: { name: 'Category', name_fa: 'دسته' },
      primary_uom_label: { name: 'Unit', name_fa: 'واحد' }, secondary_uom_label: null };
    reply = { count: 1, page: 1, page_size: 25, can_filter_active: false, can_create: false,
      results: [{ ...minimum, ...labels, ref_purchase_price: 'private', can_set_active: true }] };
    const limited = await getProducts({ page: 1, page_size: 25 });
    assert.deepEqual(limited.results, [minimum]);
    assert.equal(limited.can_filter_active, false);
    assert.equal(limited.can_create, false);
    reply = { ...reply, can_filter_active: true, can_create: true, results: [{ ...summary, ...labels }] };
    const normal = await getProducts({ page: 1, page_size: 25, active: 'false' });
    assert.deepEqual(normal.results, [{ ...summary, ...labels }]);
    assert.equal(normal.can_filter_active, true);
    assert.equal(normal.can_create, true);
    assert.match(calls.at(-1).path, /[?&]active=false(&|$)/);
    reply = { ...minimum, ref_purchase_price: 'private' };
    assert.deepEqual(await getProduct(7), minimum);
    assert.equal(editableProduct(await getProduct(7)), false);
    reply = { ...summary, ref_purchase_price: '1.0000' };
    await assert.rejects(getProduct(7), { code: 'invalid_response' });
    reply = full;
    assert.deepEqual(await getProduct(7), full);
    const form = { ...emptyProductForm(), code: 'ITEM', name: 'Product', name_fa: 'کالا', category: '1', primary_uom: '2', ref_purchase_price: full.ref_purchase_price };
    const input = productInput(form);
    assert.equal(input.ref_purchase_price, full.ref_purchase_price);
    assert.equal(input.secondary_uom, null);
    assert.equal(productInput({ ...form, ref_purchase_price: '1.23456' }), null);
    assert.equal(productInput({ ...form, primary_uom: '9007199254740993' }), null);
    assert.equal(productInput({ ...form, min_stock: '1e3' }), null);
    assert.deepEqual(productChanges(input, { ...input, name: 'Edited' }), { name: 'Edited' });
    reply = { id: 7 };
    assert.equal(await createProduct(input), 7);
    assert.equal(JSON.parse(calls.at(-1).init.body).ref_purchase_price, full.ref_purchase_price);
    await updateProduct(7, { ref_sales_price: null });
    assert.equal(calls.at(-1).init.method, 'PATCH');
    await setProductActive(7, false, '');
    assert.equal(calls.at(-1).path, '/api/v1/products/7/active/');
  } finally {
    globalThis.fetch = previous;
    if (descriptor) Object.defineProperty(globalThis, 'document', descriptor);
    else delete globalThis.document;
  }
  const shell = await read('../src/app/App.tsx'), product = await read('../src/pages/ProductPage.tsx');
  assert.match(shell, /<CatalogRoute resource="warehouses"/);
  assert.match(shell, /<ProductRoute/);
  assert.match(product, /from "\.\.\/theme\/sharedStyles"/);
  assert.match(product, /editableProduct\(row\)/);
  assert.doesNotMatch(product, /localStorage|sessionStorage|setInterval|#[0-9a-fA-F]{3,8}\b/);
});
