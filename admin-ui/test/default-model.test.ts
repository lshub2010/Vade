import assert from 'node:assert/strict';
import test from 'node:test';
import { api, ApiError, setAccessToken, setCsrfToken } from '../src/app/api.ts';
import {
  DEFAULT_MODEL_KEY, defaultModelChoices, defaultModelWrite, formatConfigValue, isEditable,
} from '../src/app/configMeta.ts';
import type { ConfigItem } from '../src/app/types.ts';

const row: ConfigItem = {
  key: DEFAULT_MODEL_KEY, value: '', default: '', source: 'default', mode: 'hot',
  writable: true, etag: '"model-v1-012345"', values: ['', 'builtin/a', 'org.example.chat/b'],
};
const draft = { value: 'builtin/a', etag: row.etag! };

test('全局模型不走普通配置写入，空选项表示按优先级自动选择', () => {
  assert.equal(isEditable(row), false);
  assert.equal(isEditable({ ...row, key: 'core.log_level' }), true);
  assert.deepEqual(defaultModelChoices(row, false), row.values);
  assert.match(formatConfigValue(row), /优先级/);
  assert.equal(defaultModelWrite(row, { ...draft, value: '' }, false), null);
  const clear = defaultModelWrite({ ...row, value: 'removed/old' }, { ...draft, value: '' }, false);
  assert.equal(clear?.body.value, '');
});

test('浏览器、外部覆盖、旧版或异常元数据一律只读', () => {
  assert.equal(defaultModelChoices(row, true), null);
  assert.equal(defaultModelWrite(row, draft, true), null);
  for (const patch of [
    { etag: undefined }, { etag: '*' }, { etag: 'W/"weak"' }, { etag: '"a"\n' },
    { writable: false }, { writable: undefined }, { source: 'env' }, { source: 'cli' },
    { mode: 'restart' as const }, { values: undefined }, { values: [] },
    { values: ['', 'not-an-id'] }, { values: ['', 'x/\na'] }, { values: ['builtin/a'] },
  ]) {
    assert.equal(defaultModelChoices({ ...row, ...patch }, false), null);
    assert.equal(defaultModelWrite({ ...row, ...patch }, draft, false), null);
  }
});

test('确认前更新目录或版本会使旧草稿失效，不会把旧选择套到新 ETag 上', () => {
  assert.equal(defaultModelWrite(row, null, false), null);
  assert.equal(defaultModelWrite({ ...row, etag: '"new"' }, draft, false), null);
  assert.equal(defaultModelWrite({ ...row, values: [''] }, draft, false), null);
  assert.equal(defaultModelWrite(row, { ...draft, value: 'not/listed' }, false), null);
});

test('条件 PUT 保留设备认证和 CSRF，原样发送强 ETag；冲突不重放', async (t) => {
  const fetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = fetch;
    setAccessToken(null);
  });
  let sends = 0;
  globalThis.fetch = async (path, options) => {
    sends += 1;
    assert.equal(path, '/admin/api/config');
    assert.equal(options?.method, 'PUT');
    const headers = new Headers(options?.headers);
    assert.equal(headers.get('Authorization'), 'Bearer test-device');
    assert.equal(headers.get('X-CSRF-Token'), 'test-csrf');
    if (sends === 1) {
      assert.equal(headers.get('If-Match'), row.etag);
      assert.deepEqual(JSON.parse(String(options?.body)), { key: row.key, value: draft.value });
      return Response.json({ code: 'TOOL_CONFLICT' }, { status: 409 });
    }
    assert.equal(headers.get('If-Match'), null, '其它配置不带模型版本');
    return Response.json({ applied: true, needs_restart: false });
  };
  setAccessToken('test-device');
  setCsrfToken('test-csrf');
  const request = defaultModelWrite(row, draft, false)!;
  await assert.rejects(api('/admin/api/config', request),
    (e: unknown) => e instanceof ApiError && e.status === 409 && e.code === 'TOOL_CONFLICT');
  assert.equal(sends, 1);
  await assert.rejects(api('/admin/api/config', { ...request, ifMatch: '*' }));
  assert.equal(sends, 1);
  await api('/admin/api/config', { method: 'PUT', body: { key: 'core.log_level', value: 'info' } });
  assert.equal(sends, 2);
});

test('真实设置组件：不可用的旧配置不会自动改选第一项，浏览器及旧内核不渲染写控件', async () => {
  // Vite transpiles the actual TSX graph; middleware mode, no listener or browser storage.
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
    const { PolicyCard } = await server.ssrLoadModule('/src/pages/settings/PolicyCard.tsx');
    function render(item?: ConfigItem, readOnly = false) {
      return renderToStaticMarkup(createElement(PolicyCard, {
        items: item ? [item] : [], readOnly, fp8: null, usage: null, usageError: '',
        onSaved: async () => {}, reloadConfig: async () => [row], onUsageRefresh: () => {},
      }));
    }
    const markup = render({ ...row, value: 'gone/unavailable' });
    assert.match(markup, /select.+aria-label="全局默认模型"/);
    assert.match(markup, /<option [^>]*selected[^>]*>gone\/unavailable（不可用）/);
    assert.match(markup, /按模型优先级自动选择/);
    assert.match(markup, /value="builtin\/a"/);
    for (const page of [
      render(row, true), render({ ...row, writable: false }), render({ ...row, source: 'cli' }),
      render({ ...row, etag: undefined }), render(),
    ]) {
      assert.doesNotMatch(page, /<select|<input|更改默认模型/);
    }
  } finally {
    await server.close();
  }
});
