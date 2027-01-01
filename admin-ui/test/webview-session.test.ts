import test from 'node:test';
import assert from 'node:assert/strict';

let storageTouched = false;
const grant = { access_token:'synthetic-device', csrf_token:'synthetic-csrf', expires_in:30 };
const host = { mode:'webview', session:{...grant} };
Object.defineProperty(globalThis, 'window', {
  value:{ location:{protocol:'https:'}, __AC_HOST__:host },
});
for (const key of ['sessionStorage','localStorage']) {
  Object.defineProperty(globalThis, key, {
    get(){ storageTouched=true; throw new Error('unexpected storage access'); },
  });
}
const { api, getAccessToken, getCsrfToken, logoutSession, onUnauthorized } = await import('../src/app/api.ts');
const { injectedSession, parseProjection } = await import('../src/app/nativeBridge.ts');
const { readAdminEvents } = await import('../src/canvas/state/readAdminEvents.ts');
const { probeSetup, initializeSetup, unlockSetup } = await import('../src/app/setup.ts');
const sink = { open(){}, event(){}, activity(){} };
const signal = new AbortController().signal;

test('设备只接受窄投影，拒绝整对令牌、非法过期时间或换形态，初始凭据不随窗口变化', () => {
  assert.equal(host.session,undefined);
  assert.deepEqual(parseProjection(grant),grant);
  for (const session of [
    {...grant, refresh_token:'not-for-js'}, {...grant, refresh_jti:'not-for-js'},
    {...grant, access_token:''}, {...grant, expires_in:0}, {...grant, csrf_token:'wrong\nvalue'},
  ]) {
    assert.equal(parseProjection(session),null);
  }
  host.session={...grant,access_token:'later'};
  assert.equal(injectedSession(),null);
  host.mode='browser';
  assert.equal(getAccessToken(),grant.access_token);
  assert.equal(getCsrfToken(),grant.csrf_token);
  assert.equal(storageTouched,false);
});

test('设备不发 setup、密码、刷新、设备票据、安装、审批或跨源请求', async t => {
  const send=t.mock.method(globalThis,'fetch',async()=>Response.json({}));
  await assert.rejects(probeSetup());
  await assert.rejects(unlockSetup('synthetic'));
  await assert.rejects(initializeSetup({password:'synthetic'}));
  for (const path of ['/admin/setup', '/admin/api/login', '/admin/api/login/challenge',
    '/admin/api/token/refresh', '/admin/api/password', '/admin/api/logout-all', '/admin/api/logout-all?test=1',
    '/admin/api/devices', '/admin/api/devices/ticket',
    '/admin/api/local-modules/install', '/admin/api/local-modules',
    '/admin/api/skills/install', '/admin/api/skills/name/review', '/admin/api/skills/name/approve', '/admin/api/approvals/decide',
    '/admin/api/skills/name/reject', '/admin/api/lo%67in', '/admin/api/nodes/../login']) {
    await assert.rejects(api(path,{method:'POST'}));
  }
  await assert.rejects(api('/admin/api/local-modules/install'));
  await assert.rejects(api('/admin/api/local-modules?other=1'));
  await assert.rejects(api('/admin/api/invites?other=1'));
  await assert.rejects(api('/admin/api/invites/other'));
  await assert.rejects(api('https://other.invalid/admin/api/nodes'));
  await assert.rejects(api('//other.invalid/admin/api/health',{anonymous:true}));
  await assert.rejects(api('/admin/api/nodes',{anonymous:true}));
  await assert.rejects(readAdminEvents(null,signal,sink));
  assert.equal(send.mock.callCount(),0);
  assert.equal(storageTouched,false);
});

test('设备设置实际渲染原生操作说明，不渲染改密或登出全部按钮', async () => {
  const { createServer } = await import('vite');
  const { createElement } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({
    configFile: false,
    server: { middlewareMode: true, watch: null, hmr: false, ws: false },
    appType: 'custom',
    optimizeDeps: { noDiscovery: true },
    oxc: { jsx: { runtime: 'automatic' } },
  });
  try {
    host.mode = 'webview';
    const { AuthProvider } = await server.ssrLoadModule('/src/app/auth.tsx');
    const { SettingsPage } = await server.ssrLoadModule('/src/pages/SettingsPage.tsx');
    const markup = renderToStaticMarkup(createElement(AuthProvider, { children: createElement(SettingsPage) }));
    assert.match(markup, />可写</);
    assert.match(markup, /请在 Vade 原生管理界面更改管理员密码、登出全部设备/);
    assert.doesNotMatch(markup, /<button[^>]*>[^<]*(登出全部|改密码)|type="password"/);
  } finally {
    await server.close();
  }
});

test('设备退出不调用浏览器恢复接口，拒绝时不丢失设备会话', async t => {
  const send = t.mock.method(globalThis, 'fetch', async (path: string, init: RequestInit) => {
    assert.equal(path, '/admin/api/logout');
    assert.equal(init.method, 'POST');
    assert.equal(init.credentials, 'omit');
    assert.equal(new Headers(init.headers).get('Authorization'), 'Bearer ' + grant.access_token);
    return Response.json({}, {status:403});
  });
  await assert.rejects(logoutSession(), {status:403});
  assert.equal(send.mock.callCount(), 1);
  assert.equal(getAccessToken(), grant.access_token);
  assert.equal(storageTouched, false);
});

test('设备 JSON 与事件流仅同源 Bearer；401 后清空，重连不借用 Cookie', async t => {
  let expired=0;
  const off=onUnauthorized(()=>expired++);
  t.after(off);
  const send=t.mock.method(globalThis,'fetch',async(path:string,init:RequestInit)=>{
    assert.equal(init.mode,'same-origin');
    assert.equal(init.credentials,'omit');
    assert.equal(init.redirect,'error');
    assert.equal(init.cache,'no-store');
    const h=new Headers(init.headers);
    assert.equal(h.get('Authorization'),path.endsWith('health')?null:'Bearer '+grant.access_token);
    assert.equal(h.get('X-CSRF-Token'),init.method==='PUT'||init.method==='POST'?grant.csrf_token:null);
    if (path.endsWith('/stream')) return new Response('data: test\n\n',{headers:{
      'Content-Type':'text/event-stream','X-Content-Type-Options':'nosniff',
    }});
    return Response.json({}, {status:path.endsWith('logout')?401:200});
  });
  await api('/admin/api/health',{anonymous:true});
  await api('/admin/api/config',{method:'PUT',body:{key:'test',value:false}});
  await api('/admin/api/devices');
  await api('/admin/api/invites');
  await api('/admin/api/local-modules');
  await readAdminEvents(getAccessToken(),signal,sink);
  await assert.rejects(api('/admin/api/logout',{method:'POST',quietAuthFailure:true}),{status:401});
  assert.equal(expired,1);
  assert.equal(getAccessToken(),null);
  assert.equal(getCsrfToken(),null);
  await assert.rejects(api('/admin/api/nodes'));
  await assert.rejects(readAdminEvents(null,signal,sink));
  await assert.rejects(readAdminEvents(grant.access_token,signal,sink));
  assert.equal(send.mock.callCount(),7);
  assert.equal(storageTouched,false);
});
