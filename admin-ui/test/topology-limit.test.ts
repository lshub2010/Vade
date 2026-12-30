import assert from 'node:assert/strict';
import test from 'node:test';
import { preferList, registryPage } from '../src/canvas/state/topologyLimit.ts';
import type { NodeView } from '../src/app/types';

test('200 节点或 500 连线可以显示画布，超过任一阈值才自动降级', () => {
  assert.ok(!preferList(200, 500));
  assert.ok(preferList(200, 501));
  assert.ok(preferList(201, 199));
});

test('大表分页不漏节点，实时删除后夹紧页数，并可按实例或标签精确查找', () => {
  const rows = Array.from({ length: 201 }, (_, index) => ({
    id: 'com.example.demo#inst-' + index, label: index === 199 ? '拣选' : null,
  } as NodeView));
  const found = [];
  const first = registryPage(rows, '', 0);
  for (let i = 0; i < first.pages; i++) found.push(...registryPage(rows, '', i).items);
  assert.deepEqual(found, rows);
  assert.equal(registryPage(rows.slice(0, 31), '', 6).page, 0);
  assert.deepEqual(registryPage(rows, ' 拣选 ', 6).items, [rows[199]]);
  assert.deepEqual(registryPage(rows, '#INST-200', 0).items, [rows[200]]);
  assert.equal(registryPage(rows, '无此记录', 0).total, 0);
});

test('节点卡片和拓扑列表共享 32 行上限，独立模块或实例字段不依赖 id 的格式', () => {
  const rows = Array.from({ length: 33 }, (_, i) => ({
    id: 'opaque-' + i,
    label: null,
    module_id: 'com.example.reading',
    instance_id: 'slot-' + i,
  } as NodeView));
  assert.deepEqual(registryPage(rows, '', 0).items, rows.slice(0, 32));
  assert.deepEqual(registryPage(rows, '', 1).items, [rows[32]]);
  assert.equal(registryPage(rows, ' READING ', 0).total, rows.length);
  assert.deepEqual(registryPage(rows, 'SLOT-32', 1).items, [rows[32]]);
  assert.equal(registryPage(rows, 'SLOT-32', 1).page, 0);
  assert.deepEqual(registryPage(rows, 'OpaQUE-0', 0).items, [rows[0]]);
});

test('节点搜索始终报告结果数，只在跨页时提供翻页操作', async () => {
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
    const { RegistryToolbar } = await server.ssrLoadModule('/src/canvas/RegistryToolbar.tsx');
    const rows = Array.from({ length: 33 }, (_, i) => ({ id: 'module#' + i } as NodeView));
    const render = (filter: string, page: number) => renderToStaticMarkup(createElement(RegistryToolbar, {
      result: registryPage(rows, filter, page), filter, onFilter() {}, onPage() {},
      children: createElement('button', { type: 'button' }, '列表视图'),
    }));
    const single = render('#32', 1);
    assert.match(single, /aria-label="筛选节点"/);
    assert.match(single, /role="status">1 个节点/);
    assert.match(single, /列表视图/);
    assert.doesNotMatch(single, /上一页|下一页/);
    assert.match(render('missing', 1), /role="status">0 个节点/);
    const last = render('', 1);
    assert.match(last, /33 个节点 · 2\/2 页/);
    assert.match(last, /<button[^>]*disabled=""[^>]*>下一页/);
    assert.doesNotMatch(last, /<button[^>]*disabled=""[^>]*>上一页/);
  } finally {
    await server.close();
  }
});
