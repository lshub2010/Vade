import test from 'node:test';
import assert from 'node:assert/strict';
import { readAdminEvents } from '../src/canvas/state/readAdminEvents.ts';

const headers = { 'Content-Type': 'text/event-stream; charset=utf-8', 'X-Content-Type-Options': 'nosniff' };
const encoder = new TextEncoder();
const frames = ': ping\n\nid: 3\r\ndata: {"type":"node.upsert",\r\ndata: "label":"设备"}\r\n\r\ndata: {"type":"resync"}\n\nid: 4\ndata: incomplete';

for (const token of ['synthetic-device', null]) {
  test(token ? 'WebView 用请求头而非 URL 或 Cookie' : '浏览器只带同源 Cookie', async t => {
    const input = encoder.encode(frames);
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const b of input) controller.enqueue(Uint8Array.of(b));
        controller.close();
      },
    });
    t.mock.method(globalThis, 'fetch', async (url: string, init: RequestInit) => {
      assert.equal(url, '/admin/api/stream');
      const h = new Headers(init.headers);
      assert.equal(h.get('Authorization'), token ? 'Bearer synthetic-device' : null);
      assert.equal(h.get('Accept'), 'text/event-stream');
      assert.equal(init.method, 'GET');
      assert.equal(init.redirect, 'error');
      assert.equal(init.mode, 'same-origin');
      assert.equal(init.credentials, token ? 'omit' : 'same-origin');
      assert.equal(init.cache, 'no-store');
      return new Response(stream, { headers });
    });
    const rows: string[][] = [];
    let opened = 0;
    let keepalive = 0;
    await readAdminEvents(token, new AbortController().signal, {
      open() { opened++; }, activity() { keepalive++; }, event(data, id) { rows.push([id, data]); },
    });
    assert.equal(opened, 1);
    assert.equal(keepalive, 3);
    assert.deepEqual(rows, [['3', '{"type":"node.upsert",\n"label":"设备"}'], ['', '{"type":"resync"}']]);
  });
}

test('非 SSE、非正常响应、无 nosniff、超长、错误编码与序号不能进入状态', async t => {
  const mocked = t.mock.method(globalThis, 'fetch');
  for (const response of [
    new Response(frames, { headers, status: 401 }), new Response(frames),
    new Response(frames, { headers: { 'Content-Type': 'text/event-stream' } }),
    new Response('data: ' + 'x'.repeat(65_536), { headers }),
    new Response('id: 2\nid: 3\ndata: {}\n\n', { headers }),
    new Response(Uint8Array.of(100, 97, 116, 97, 58, 255, 10, 10), { headers }),
  ]) {
    mocked.mock.mockImplementationOnce(async () => response);
    let delivered = false;
    await assert.rejects(() => readAdminEvents(null, new AbortController().signal, {
      open() {}, event() { delivered = true; }, activity() {},
    }));
    assert.equal(delivered, false);
    assert.equal(response.body?.locked, false);
  }
});

test('组件卸载或身份改变会停止消费，已到达的同块尾部也不得继续投递', async t => {
  let cancelled = false;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) { controller.enqueue(encoder.encode(frames)); },
    cancel() { cancelled = true; },
  });
  t.mock.method(globalThis, 'fetch', async () => new Response(stream, { headers }));
  const controller = new AbortController();
  let seen = 0;
  await readAdminEvents('synthetic-device', controller.signal, {
    open() {}, activity() {}, event() { seen++; controller.abort(); },
  });
  assert.equal(seen, 1);
  assert.ok(cancelled);
  assert.equal(stream.locked, false);
});
