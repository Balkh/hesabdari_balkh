import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

const read = (path) => readFile(new URL(path, import.meta.url), 'utf8');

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
  const user = { id: 7, username: 'fixture' };
  let responder = (path) => path.endsWith('/csrf/') ? { csrf: 'cookie-set' } :
    path.endsWith('/logout/') ? { status: 'logged_out' } : user;
  Object.defineProperty(globalThis, 'document', { configurable: true, value: { cookie: 'csrftoken=' + token } });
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
    assert.equal(requests.at(-1).init.headers['X-CSRFToken'], token);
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
  assert.match(source, /!workspaceVisible\(busy, logoutError\) \? <Card>/);
  assert.ok(source.indexOf('!workspaceVisible(busy, logoutError)') < source.indexOf('<Routes>'));
});
