/**
 * 接线级回归：`ingestStreamEvent`（解析 + 归并 + 落地判定）+ `handleEvent` 的源码守卫。
 *
 * 为什么单独一个文件：`topology-stream.test.ts` 只打 `applyStreamEvent` 这类纯函数，
 * 审查实测过——把 `handleEvent` 恢复成「先自己比一次 seq，再调归并」的旧写法，
 * 那 6 条全绿，P0-1 可以完整复原而测试毫无反应。缺的不是逻辑覆盖，是**接线覆盖**：
 * 归并顺序错了和归并之前有人又插了一刀去重，是两种不同的缺陷。
 *
 * 这里的三条用例全部走 `parseStreamEvent` 真路径（喂真实 SSE 帧文本，含「没有 `id:`
 * 行时沿用上一条 lastEventId」的浏览器语义），第四条扫 `useTopology.ts` 源码。
 *
 * 跑法：`cd admin-ui && node --test test/`
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

import {
  emptyStreamState,
  ingestStreamEvent,
  whitelistNode,
  type IngestResult,
  type StreamState,
} from '../src/canvas/state/topologyStream.ts';
import type { NodeView } from '../src/app/types.ts';

interface Frame {
  /** `MessageEvent.data`：SSE 帧里 `data:` 行拼起来的内容。 */
  data: string;
  /** `MessageEvent.lastEventId`：浏览器记住的最后一条 `id:`。 */
  lastEventId: string;
}

/**
 * 按浏览器的规则解 SSE 帧：`id:` 行更新「最后事件 id」，缺 `id:` 的行**沿用**上一条。
 *
 * 这正是 P0-1 的成因：`stream.py` 对 resync 帧故意不写 `id:`，于是它的
 * lastEventId 等于上一条帧的 seq，与已应用水位撞车。
 */
function readSse(blocks: readonly string[], initialLastEventId = ''): Frame[] {
  let lastEventId = initialLastEventId;
  return blocks.map((block) => {
    const dataLines: string[] = [];
    for (const line of block.split('\n')) {
      if (line.startsWith('id:')) lastEventId = line.slice(3).trim();
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /, ''));
    }
    return { data: dataLines.join('\n'), lastEventId };
  });
}

/**
 * 帧必须能解析：解析失败是测试自己的前提错误，不该被当成「没落地」混过去。
 */
function ingest(state: StreamState, frame: Frame): IngestResult {
  const result = ingestStreamEvent(state, frame.data, frame.lastEventId);
  if (!result) throw new Error('帧必须能解析（JSON 坏了或没有 type）');
  return result;
}

function node(id: string, overrides: Record<string, unknown> = {}): NodeView {
  const view = whitelistNode({ id, kind: 'module', state: 'online', ...overrides });
  if (!view) throw new Error(`节点 ${id} 必须能白名单化`);
  return view;
}

function seeded(ids: string[], appliedSeq = 0): StreamState {
  const byId: StreamState['byId'] = {};
  for (const id of ids) byId[id] = node(id);
  return { ...emptyStreamState(), byId, appliedSeq, revision: 1 };
}

test('接线 P0-1：resync 帧沿用上一条 lastEventId 时，必须 landed 且水位归 0、要求重拉', () => {
  // 两条真实帧文本。第二条没有 `id:` 行 —— 与 stream.py 对 resync 的写法一致。
  const [incremental, resync] = readSse([
    'id: 7\ndata: {"type":"edge.state","id":"a","state":"online"}',
    'data: {"type":"resync","reason":"gap","cursor":7}',
  ]);

  const state0 = seeded(['a'], 0);

  // 第一条普通帧：推进水位到 7。
  const first = ingest(state0, incremental);
  assert.equal(first.landed, true, '水位推进 = 落地');
  assert.equal(first.outcome.state.appliedSeq, 7);

  // 第二条 resync：seq 与水位相等（7），但它是「你的 cursor 追不上了」，不是重放。
  const second = ingest(first.outcome.state, resync);
  assert.equal(second.event.type, 'resync');
  assert.equal(second.event.seq, 7, '前提：lastEventId 被继承成上一条的 seq，与水位撞车');

  // landed 是 handleEvent 是否 commit 的唯一开关：这里为 false 的话水位永远不会归 0。
  assert.equal(second.landed, true, 'resync 必须 landed，否则接线层不 commit，空洞固化');
  assert.equal(second.outcome.needsSnapshot, true, 'resync 必须触发整表重拉');
  assert.equal(second.outcome.state.appliedSeq, 0, 'resync 必须把水位归 0');
  assert.ok(second.outcome.state.byId['a'], 'resync 本身不动画布内容，只丢水位');
});

test('接线 P0-1：resync 的 seq 大于水位时同样必须落地（不是「只有撞车才特殊」）', () => {
  const [resync] = readSse([
    'id: 20\ndata: {"type":"resync","reason":"overflow","cursor":20}',
  ]);
  const before = seeded(['a', 'b'], 7);

  const ingested = ingest(before, resync);
  assert.equal(ingested.outcome.state.appliedSeq, 0);
  assert.equal(ingested.outcome.needsSnapshot, true);
  assert.equal(ingested.landed, true);
});

test('接线：普通帧的 seq 去重仍生效——重复/更旧的帧 landed 为 false', () => {
  const [first, duplicate, older] = readSse([
    'id: 12\ndata: {"type":"node.upsert","id":"c","state":"pending","kind":"module"}',
    'id: 12\ndata: {"type":"node.upsert","id":"c","state":"pending","kind":"module"}',
    'id: 11\ndata: {"type":"node.upsert","id":"c","state":"pending","kind":"module"}',
  ]);

  const state0 = seeded(['a'], 10);
  const applied = ingest(state0, first);
  assert.equal(applied.landed, true);
  assert.equal(applied.outcome.state.appliedSeq, 12);
  assert.ok(applied.outcome.state.byId['c'], '更新的 seq 要真的改状态');

  const again = ingest(applied.outcome.state, duplicate);
  assert.equal(again.landed, false, '相同 seq 必须被判为未落地（去重仍生效）');
  assert.equal(again.outcome.state, applied.outcome.state, '丢弃时返回同一份 state 引用');

  const stale = ingest(applied.outcome.state, older);
  assert.equal(stale.landed, false, '更旧的 seq 必须被判为未落地');
  assert.equal(stale.outcome.state, applied.outcome.state);
});

test('源码守卫：handleEvent 内不得出现任何 seq 比较（否则归并顺序可被接线层推翻）', () => {
  const file = fileURLToPath(new URL('../src/canvas/state/useTopology.ts', import.meta.url));
  const source = readFileSync(file, 'utf8');

  const start = source.indexOf('function handleEvent');
  assert.ok(start >= 0, 'useTopology.ts 里必须还有 function handleEvent（改名就同步改这条守卫）');

  const rest = source.slice(start + 'function handleEvent'.length);
  const nextFunction = rest.search(/\n\s*function\s+\w+\s*\(/);
  const body = stripComments(nextFunction >= 0 ? rest.slice(0, nextFunction) : rest);

  assert.ok(body.includes('ingestStreamEvent('), 'handleEvent 必须走 ingestStreamEvent 这条唯一路径');
  assert.ok(body.includes('landed'), 'commit 必须由 landed 决定');

  assert.doesNotMatch(
    body,
    /event\.seq/,
    'handleEvent 里出现了 event.seq：接线层在做去重，P0-1 会复现',
  );
  assert.doesNotMatch(
    body,
    /\.seq\s*(<=|<|>=|>|===|==|!==|!=)/,
    'handleEvent 里出现了 seq 比较：归并顺序必须只由 applyStreamEvent 决定',
  );
  assert.doesNotMatch(
    body,
    /\bappliedSeq\b/,
    'handleEvent 里碰到了水位字段：接线层不该知道水位存在',
  );
});

/** 去掉注释再扫，避免「注释里提到 event.seq」被误判成代码。 */
function stripComments(code: string): string {
  return code.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/[^\n]*/g, '');
}
