import assert from 'node:assert/strict';
import test from 'node:test';
import {
  formatConfigValue, isEditable, isPolicyRow, isRestartRow, policyWrite,
} from '../src/app/configMeta.ts';
import type { ConfigItem } from '../src/app/types.ts';

const rows: ConfigItem[] = Object.entries({
  'memory.global_capacity': 5000, 'memory.ttl_days': 0,
  'memory.embedding_model': '[redacted]', 'memory.embedding_dim': 128,
  'compaction.tail_mode': 'full', 'skills.body_max_chars': 4096, 'skills.active_limit': 16,
}).map(([key, value]) => ({ key, value, default: null, source: 'core.toml', mode: 'restart' }));

test('七项重启配置不受旧端可写标志影响；不会透出未核验的名称或路径', () => {
  for (const item of rows) {
    const forged = { ...item, mode: 'hot' as const, writable: true, etag: '"limit-v1-0123456789abcdef0123456789abcdef"' };
    assert.equal(isRestartRow(forged), true);
    assert.equal(isPolicyRow(forged), false);
    assert.equal(isEditable(forged), false);
    assert.equal(policyWrite(forged, 1, forged.etag, false, true), null);
    for (const value of [null, undefined, false, -1, '/private/model', { path: 'private' }]) {
      assert.equal(formatConfigValue({ ...item, value }), '未能核验');
    }
  }
  assert.equal(formatConfigValue({ ...rows[2], value: '' }), '未指定');
  assert.equal(formatConfigValue(rows[1]), '0 天');
});

test('实际只读卡片逐项显示来源与需重启标签，旧 Core 缺项不补默认值', async () => {
  const { createServer } = await import('vite');
  const { createElement } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({
    configFile: false,
    server: { middlewareMode: true, watch: null, hmr: false, ws: false },
    appType: 'custom', optimizeDeps: { noDiscovery: true }, oxc: { jsx: { runtime: 'automatic' } },
  });
  try {
    const { AuthProvider } = await server.ssrLoadModule('/src/app/auth.tsx');
    const { ReadOnlyCard } = await server.ssrLoadModule('/src/pages/settings/ReadOnlyCard.tsx');
    const render = (items: ConfigItem[]) =>
      renderToStaticMarkup(createElement(AuthProvider, null, createElement(ReadOnlyCard, { items })));
    const html = render(rows);
    assert.equal(html.match(/>需重启<\/span>/g)?.length, 7);
    assert.equal(html.match(/>core.toml<\/dd>/g)?.length, 7);
    for (const { key } of rows) assert.ok(html.includes(key));
    assert.match(html, /已配置（名称已隐藏）/);
    assert.match(html, /模块实际使用的值可能不同/);
    // Only the read-only status check and local filters may be interactive.
    assert.deepEqual(html.match(/<(?:input|select|button|textarea|form)\b[^>]*>/g)?.map(tag =>
      tag.match(/(?:type|aria-label)="([^"]+)"/)?.[1]), ['button', 'search', '配置来源']);
    assert.match(html, />重新检查<\/button>/);
    assert.match(html, /type="search"[^>]+aria-label="筛选只读配置"/);
    assert.doesNotMatch(html.slice(html.indexOf('需重启组')), /<input|<select|<button|<textarea|contenteditable/);
    assert.doesNotMatch(render(rows.slice(0, 2)), /向量模型|embedding_dim|active_limit/);
  } finally {
    await server.close();
  }
});
