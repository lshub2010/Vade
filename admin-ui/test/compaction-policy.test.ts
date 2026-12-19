import assert from 'node:assert/strict';
import test from 'node:test';
import { api, ApiError, setAccessToken, setCsrfToken } from '../src/app/api.ts';
import {
  policyRule, policyWrite, isEditable, validateNumber,
} from '../src/app/configMeta.ts';
import type { ConfigItem } from '../src/app/types.ts';

const row: ConfigItem = {
  key: 'compaction.threshold', value: 0.5, default: 0.5, source: 'default', mode: 'hot',
  min: 0, max: 1, writable: true, etag: '"compact-v1-0123456789abcdef0123456789abcdef"',
};
const target = { ...row, key: 'compaction.target_ratio', value: 0.2 };
const tail = { ...row, key: 'compaction.protect_last_n', value: 20, max: undefined };

test('比例允许符合策略的小数；末尾消息数和其它整数项不接受小数', () => {
  assert.deepEqual(validateNumber(row, '0.3'), { value: 0.3 });
  assert.deepEqual(validateNumber(row, '0.9'), { value: 0.9 });
  assert.deepEqual(validateNumber(target, '.125'), { value: 0.125 });
  assert.deepEqual(validateNumber(target, '0.4'), { value: 0.4 });
  assert.deepEqual(validateNumber(tail, '50'), { value: 50 });
  for (const v of ['0.29', '0.91', '0,3', '30%', '', 'NaN', 'Infinity', '-0.4', '1e-1']) {
    assert.ok(validateNumber(row, v).error, v);
  }
  for (const v of ['0.099', '0.41']) assert.ok(validateNumber(target, v).error);
  for (const v of ['4', '51', '7.5']) assert.ok(validateNumber(tail, v).error);
  assert.ok(validateNumber({ ...tail, key: 'policy.approval_timeout_s' }, '5.2').error);
  assert.equal(policyRule('core.log_level'), null);
});

test('压缩设置拒绝旧版本、旧内核、外部策略和只读会话写入', () => {
  assert.equal(isEditable(row), true);
  assert.equal(policyWrite(row, 0.4, row.etag, true), null);
  assert.equal(policyWrite(row, 0.4, '"old"', false), null);
  for (const value of [NaN, Infinity, 0.91, '0.5', null, false]) {
    assert.equal(policyWrite(row, value, row.etag, false), null);
  }
  for (const item of [
    { ...row, etag: undefined }, { ...row, etag: 'W/"weak"' }, { ...row, etag: '*' },
    { ...row, source: 'cli' }, { ...row, source: 'env' }, { ...row, writable: false },
    { ...row, writable: undefined }, { ...row, key: 'compaction.enabled' },
  ]) {
    assert.equal(policyWrite(item, 0.4, item.etag, false), null);
  }
});

test('真实请求按组版本有条件提交小数；并发冲突不会重放', async (t) => {
  const old = globalThis.fetch;
  let attempts = 0;
  t.after(() => {
    globalThis.fetch = old;
    setAccessToken(null);
    setCsrfToken(null);
  });
  setAccessToken('unit-device');
  setCsrfToken('unit-csrf');
  globalThis.fetch = async (_url, init) => {
    attempts++;
    const headers = new Headers(init?.headers);
    assert.equal(headers.get('If-Match'), row.etag);
    assert.equal(headers.get('Authorization'), 'Bearer unit-device');
    assert.equal(headers.get('X-CSRF-Token'), 'unit-csrf');
    assert.deepEqual(JSON.parse(String(init?.body)), { key: row.key, value: 0.35 });
    return Response.json({ code: 'TOOL_CONFLICT', message: 'stale' }, { status: 409 });
  };
  const request = policyWrite(row, 0.35, row.etag, false)!;
  await assert.rejects(api('/admin/api/config', request),
    (e: unknown) => e instanceof ApiError && e.status === 409 && e.code === 'TOOL_CONFLICT');
  assert.equal(attempts, 1);
});

test('真实策略组件显示费用提示、比例小数键盘与整数范围；只读时只展示现值', async () => {
  const { createServer } = await import('vite');
  const { createElement } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({
    configFile: false,
    server: { middlewareMode: true, watch: null, hmr: false, ws: false },
    appType: 'custom', optimizeDeps: { noDiscovery: true }, oxc: { jsx: { runtime: 'automatic' } },
  });
  try {
    const { PolicyCard } = await server.ssrLoadModule('/src/pages/settings/PolicyCard.tsx');
    function render(items: ConfigItem[], readOnly = false) {
      return renderToStaticMarkup(createElement(PolicyCard, {
        items, readOnly, fp8: null, usage: null, usageError: '',
        onSaved: async () => {}, reloadConfig: async () => items, onUsageRefresh: () => {},
      }));
    }
    const html = render([row, target, tail, injection]);
    assert.match(html, /会改变费用曲线/);
    assert.match(html, /不会删除或改写记忆/);
    assert.match(html, /不会放宽记忆模块的返回上限/);
    assert.match(html, /inputMode="numeric" step="1" min="600" max="20000"/i);
    for (const page of [render([injection], true), render([{ ...injection, etag: undefined }]),
      render([{ ...injection, source: 'env' }])]) {
      assert.match(page, /会话注入预算/);
      assert.doesNotMatch(page, /<input|<select/);
    }
    assert.match(html, /inputMode="decimal" step="any" min="0.3" max="0.9"/i);
    assert.match(html, /inputMode="decimal" step="any" min="0.1" max="0.4"/i);
    assert.match(html, /inputMode="numeric" step="1" min="5" max="50"/i);
    for (const page of [render([row], true), render([{ ...row, writable: false }]),
      render([{ ...row, source: 'env' }]), render([{ ...row, etag: undefined }])]) {
      assert.match(page, /压缩触发阈值/);
      assert.doesNotMatch(page, /<input|<select/);
    }
  } finally {
    await server.close();
  }
});

const injection: ConfigItem = {
  key: 'memory.session_inject_char_limit', value: 4200, default: 4200, source: 'default',
  mode: 'hot', min: 0, writable: true, etag: '"inject-v1-0123456789abcdef0123456789abcdef"',
};

test('会话注入整数预算只允许设备针对当前版本写入，不能混用压缩版本', () => {
  for (const raw of ['599', '20001', '0', '600.0', '6e2', 'NaN', 'Infinity', '']) {
    assert.ok(validateNumber(injection, raw).error);
  }
  for (const value of [600, 4200, 20000]) {
    assert.deepEqual(policyWrite(injection, value, injection.etag, false), {
      method: 'PUT', ifMatch: injection.etag, body: { key: injection.key, value },
    });
  }
  assert.equal(policyWrite(injection, 600, injection.etag, true), null);
  assert.equal(policyWrite(injection, 600, row.etag, false), null);
  for (const item of [
    { ...injection, etag: row.etag }, { ...injection, etag: undefined },
    { ...injection, writable: false }, { ...injection, source: 'cli' },
    { ...injection, source: 'env' }, { ...row, etag: injection.etag },
  ]) {
    assert.equal(isEditable(item), false);
  }
});
