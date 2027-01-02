import test from 'node:test';
import assert from 'node:assert/strict';
import { readLocalModules } from '../src/app/localModules.ts';

const item = { module_id: 'org.example.echo', instance_id: 'main-1', version: '1.0.0+sdk8',
  source: 'curated-v1', sha256: 'a'.repeat(64), state: 'available' };
const etag = '"local-v1-' + 'a'.repeat(32) + '"';

test('只有 Core 的 ready 才表示经过身份验证的在线连接', () => {
  for (const state of ['available', 'installing', 'failed', 'offline', 'blocked', 'ready']) {
    const row = readLocalModules({ items: [{...item, state}] }, false)?.[0];
    assert.ok(row);
    assert.equal(row.label === '已认证连接', state === 'ready');
    assert.equal(row.tone === 'ok', state === 'ready');
    assert.equal(row.installing, state === 'installing');
    assert.equal(row.id, 'org.example.echo#main-1');
  }
});

test('只投影展示字段；设备验证标签不进入 React 状态，浏览器不接收此标签', () => {
  const data = { items: [{...item, etag}] };
  assert.equal(readLocalModules(data, false), null);
  const projection = readLocalModules(data, true);
  assert.ok(projection);
  assert.deepEqual(projection, readLocalModules({ items: [item] }, false));
  assert.ok(!JSON.stringify(projection).includes('local-v1'));
  assert.equal(readLocalModules({items:[{...item, state:'ready', etag}]}, true), null);
});

test('清单损坏、重复、路径、命令、额外凭据或伪状态一律不显示', () => {
  assert.deepEqual(readLocalModules({ items: [] }, false), []);
  const invalid = [
    { state: 'toString' }, { state: 'started' }, { state: 'ready\n' }, { source: 'file:///tmp' },
    { sha256: 'A'.repeat(64) }, { instance_id: 'unsafe;cmd' }, { module_id: 'x.y#main' },
    { version: '1.0\u202e' }, { path: 'file' }, { pair_code: 'secret' }, { etag: '*' },
  ];
  for (const change of invalid) {
    assert.equal(readLocalModules({ items: [{...item, ...change}] }, true), null);
  }
  assert.equal(readLocalModules({ items: [item, {...item,instance_id:'other'}] }, false), null);
  assert.equal(readLocalModules({ items: Array.from({length:17}, (_, i) =>
    ({ ...item, module_id: `a.b${i}` })) }, false), null);
});
