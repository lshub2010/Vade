import test from 'node:test';
import assert from 'node:assert/strict';

const storage = new Map([['vade.admin.csrf', 'original-csrf']]);
Object.defineProperty(globalThis, 'window', {
  value: { location: { protocol: 'https:', search: '?mode=webview' } },
});
Object.defineProperty(globalThis, 'sessionStorage', { value: {
  getItem: (k: string) => storage.get(k) ?? null,
  setItem: (k: string, v: string) => storage.set(k, v),
  removeItem: (k: string) => storage.delete(k),
} });

const { api, setAccessToken, getAccessToken, getCsrfToken, setCsrfToken } = await import('../src/app/api.ts');
const { readAdminEvents } = await import('../src/canvas/state/readAdminEvents.ts');

test('浏览器只用同源 Cookie，重载后退出仍带 CSRF；不接受设备令牌或写操作', async t => {
  const send = t.mock.method(globalThis, 'fetch', async (_: string, init: RequestInit) => {
    assert.equal(init.mode, 'same-origin');
    assert.equal(init.credentials, 'same-origin');
    assert.equal(init.redirect, 'error');
    const headers = new Headers(init.headers);
    assert.equal(headers.get('Authorization'), null);
    assert.equal(headers.get('X-CSRF-Token'), 'original-csrf');
    return Response.json({ok:true});
  });
  assert.equal(getCsrfToken(), 'original-csrf');
  assert.throws(() => setAccessToken('device'));
  window.__AC_HOST__ = { mode: 'webview', session: {access_token:'late'} };
  assert.equal(getAccessToken(), null);
  await api('/admin/api/logout', {method:'POST'});
  await assert.rejects(api('/admin/api/local-modules/install', {method:'POST'}));
  await assert.rejects(api('/admin/api/logout-all', {method:'POST'}), {status:403});
  await assert.rejects(api('/admin/api/password', {method:'POST'}), {status:403});
  await assert.rejects(api('/admin/api/skills/name/review', {method:'POST'}), {status:403});
  await assert.rejects(api('/admin/api/config', {method:'PUT'}));
  await assert.rejects(api('/admin/api/token/refresh', {method:'POST'}));
  await assert.rejects(readAdminEvents('device', new AbortController().signal, {
    open(){}, event(){}, activity(){},
  }));
  assert.equal(send.mock.callCount(), 1);
  setAccessToken(null);
  assert.equal(storage.size, 0);
});

test('浏览器仅通过同源 Cookie 读取清单，非 200 成功码不当在线', async t => {
  let status = 202;
  t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
    assert.equal(url, '/admin/api/local-modules');
    assert.equal(init.method, 'GET');
    assert.equal(init.credentials, 'same-origin');
    assert.equal(new Headers(init.headers).get('Authorization'), null);
    assert.equal(init.body, undefined);
    assert.equal(init.cache, 'no-store');
    return Response.json({items:[]}, {status});
  });
  await assert.rejects(api('/admin/api/local-modules'), {code:'PROTOCOL_MISMATCH'});
  status = 200;
  assert.deepEqual(await api('/admin/api/local-modules'), {items:[]});
});

test('旧探测的延迟 401 不能清除新登录的 CSRF', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json({}, { status:401 }));
  const old = api('/admin/api/nodes', { anonymous:true, quietAuthFailure:true });
  setCsrfToken('new-csrf');
  await assert.rejects(old);
  assert.equal(storage.get('vade.admin.csrf'), 'new-csrf');
  assert.equal(getCsrfToken(), 'new-csrf');
});
