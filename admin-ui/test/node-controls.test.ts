import assert from 'node:assert/strict';
import test from 'node:test';
import { api, ApiError, setAccessToken, setCsrfToken } from '../src/app/api.ts';
import { controlRequest, raises, validPreview, validReceipt } from '../src/canvas/panel/governance.ts';
import type { Intent, Preview } from '../src/canvas/panel/governance.ts';

const id = 'com.example.app#one';
const tag = '"node-v1-0123456789abcdef0123456789abcdef"';
const draft: Preview = {
  id, enabled: true, connected: true, etag: tag, module_node_ids: [id],
  impact: { tool_count: 1, tool_names: ['read_file'], sessions_affected: null },
  revocation: { node_ids: [id, 'com.example.app#two'], tool_count: 1, tool_names: ['com.example.app/read_file'] },
  concurrency: { declared: 'pooled', effective: 'pooled', options: ['pooled', 'exclusive'] },
  risks: [{ name: 'read_file', declared: 'low', effective: 'medium' }],
};

test('不允许预览范围被截断、混入其它节点、风险降低或弱版本', () => {
  assert.ok(validPreview(draft, id));
  assert.ok(!validPreview(draft, 'com.example.app#two'));
  for (const patch of [
    { etag: undefined }, { etag: '*' }, { etag: 'W/' + tag }, { etag: tag + '\n' },
    { enabled: 1 }, { module_node_ids: [] }, { module_node_ids: [id, 'com.other.worker#one'] },
    { impact: { ...draft.impact, tool_count: 2 } },
    { revocation: { ...draft.revocation, node_ids: ['com.example.app#two'] } },
    { revocation: { ...draft.revocation, tool_names: ['read_file'] } },
    { revocation: { ...draft.revocation, node_ids: [id, id] } },
    { risks: [] }, { risks: [{ name: 'read_file', declared: 'high', effective: 'low' }] },
    { concurrency: { ...draft.concurrency, options: ['pooled', 'mirrored'] } },
  ]) assert.ok(!validPreview({ ...draft, ...patch }, id));
  assert.deepEqual(raises('medium'), ['high']);
  assert.deepEqual(raises('high'), []);
  assert.equal(controlRequest(draft, { kind: 'raise', name: 'read_file', risk: 'low' }), null);
  assert.equal(controlRequest(draft, { kind: 'mode', mode: 'mirrored' }), null);
  assert.equal(controlRequest(draft, { kind: 'enable' }), null);
  assert.equal(controlRequest({ ...draft, connected: false }, { kind: 'disconnect' }), null);
});

test('已核对的条件 PATCH/断开/撤销保留设备身份及版本，冲突只发一次', async (t) => {
  const fetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = fetch; setAccessToken(null); setCsrfToken(null); });
  const cases: Array<[Intent, string, Record<string, unknown>]> = [
    [{ kind: 'disable' }, '', { enabled: false }],
    [{ kind: 'raise', name: 'read_file', risk: 'high' }, '', { risk: { read_file: 'high' } }],
    [{ kind: 'mode', mode: 'exclusive' }, '', { concurrency: 'exclusive' }],
    [{ kind: 'disconnect' }, '/disconnect', {}],
    [{ kind: 'revoke' }, '/revoke', {}],
  ];
  setAccessToken('fixture-device');
  setCsrfToken('fixture-token');
  let sends = 0;
  globalThis.fetch = async (path, options) => {
    const [, suffix, body] = cases[sends++]!;
    assert.equal(path, '/admin/api/nodes/com.example.app%23one' + suffix);
    assert.equal(options?.method, suffix ? 'POST' : 'PATCH');
    const headers = new Headers(options?.headers);
    assert.equal(headers.get('Authorization'), 'Bearer fixture-device');
    assert.equal(headers.get('X-CSRF-Token'), 'fixture-token');
    assert.equal(headers.get('If-Match'), tag);
    assert.deepEqual(JSON.parse(String(options?.body)), body);
    return Response.json({ code: 'TOOL_CONFLICT' }, { status: 409 });
  };
  for (const [action] of cases) {
    const { path, options } = controlRequest(draft, action)!;
    await assert.rejects(api(path, options), (e: unknown) => e instanceof ApiError && e.status === 409);
    await assert.rejects(api(path, { ...options, ifMatch: '*' }));
    await assert.rejects(api('/admin/api/invites', options));
  }
  assert.equal(sends, cases.length);
});

test('回执必须覆盖审核过的全部吊销范围，或准确回显目标与变更', () => {
  const r = { ok: true, audit_id: null, connections_closed: 1, unbound: [...draft.revocation.node_ids].reverse() };
  assert.ok(validReceipt(r, draft, { kind: 'revoke' }));
  for (const unbound of [[id], [id, id], [id, 'com.other.x#app'], undefined]) {
    assert.ok(!validReceipt({ ...r, unbound }, draft, { kind: 'revoke' }));
  }
  const patch = { ok: true, id, audit_id: '001', impact: { tool_count: 0, tool_names: [], changes: { enabled: false } } };
  assert.ok(validReceipt(patch, draft, { kind: 'disable' }));
  assert.ok(!validReceipt(patch, draft, { kind: 'enable' }));
  assert.ok(!validReceipt({ ...patch, id: 'com.other.x#app' }, draft, { kind: 'disable' }));
});
