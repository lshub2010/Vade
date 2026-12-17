import test from 'node:test';
import assert from 'node:assert/strict';

test('本地资产文档没有受信网络来源，禁止 Cookie、管理请求、存储和事件流', async t => {
  Object.defineProperty(globalThis,'window',{value:{location:{protocol:'file:'}}});
  let storageRead=false;
  Object.defineProperty(globalThis,'sessionStorage',{get(){
    storageRead=true;
    throw new Error('unexpected storage');
  }});
  const { unsupportedDocument } = await import('../src/app/host.ts');
  const { api, getCsrfToken } = await import('../src/app/api.ts');
  const { probeSetup } = await import('../src/app/setup.ts');
  const { readAdminEvents } = await import('../src/canvas/state/readAdminEvents.ts');
  const send=t.mock.method(globalThis,'fetch',async()=>Response.json({}));
  assert.equal(unsupportedDocument,true);
  assert.equal(getCsrfToken(),null);
  assert.equal(storageRead,false);
  await assert.rejects(probeSetup());
  await assert.rejects(api('/admin/api/health',{anonymous:true}));
  await assert.rejects(api('/admin/api/nodes'));
  await assert.rejects(readAdminEvents('synthetic-device',new AbortController().signal,{
    open(){},event(){},activity(){},
  }));
  assert.equal(send.mock.callCount(),0);
});
