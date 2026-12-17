/**
 * 拓扑流归并的回归测试。
 *
 * 零依赖：`node:test` + `node:assert/strict`，靠 Node 原生 type stripping 直接跑
 * `.ts`（Node ≥ 23.6 默认开启；22.x 需要 `--experimental-strip-types`）。
 * 不渲染 React、不装 jsdom——被测的是 `topologyStream.ts` 里的纯函数。
 *
 * 跑法：`cd admin-ui && npm test`（即 `node --test test/`）。
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import {
  applySnapshot,
  applyStreamEvent,
  emptyStreamState,
  parseStreamEvent,
  whitelistNode,
  type ParsedEvent,
  type StreamState,
} from '../src/canvas/state/topologyStream.ts';
import type { NodeView } from '../src/app/types.ts';

function node(id: string, overrides: Record<string, unknown> = {}): NodeView {
  const view = whitelistNode({ id, kind: 'module', state: 'online', ...overrides });
  if (!view) throw new Error(`节点 ${id} 必须能白名单化`);
  return view;
}

function seeded(ids: string[], appliedSeq = 0): StreamState {
  const base = emptyStreamState();
  const byId: StreamState['byId'] = {};
  for (const id of ids) byId[id] = node(id);
  return { ...base, byId, appliedSeq, revision: 1 };
}

/** 走真实解析路径（含「resync 帧没有 id 行时 lastEventId 沿用上一条」的语义）。 */
function frame(payload: unknown, lastEventId = ''): ParsedEvent {
  const parsed = parseStreamEvent(JSON.stringify(payload), lastEventId);
  if (!parsed) throw new Error('事件必须能解析');
  return parsed;
}

test('P0-1 resync 无 id 行、lastEventId 沿用上一条 seq 时，仍必须触发整表重拉', () => {
  const before = seeded(['a', 'b'], 7);
  // stream.py 故意不给 resync 帧写 `id:`，浏览器沿用上一条帧的 lastEventId。
  const resync = frame({ type: 'resync', reason: 'gap', cursor: 7 }, '7');
  assert.equal(resync.seq, 7, '前提：lastEventId 被继承成上一条的 seq（等于 appliedSeq）');

  const outcome = applyStreamEvent(before, resync);
  assert.equal(outcome.needsSnapshot, true, 'resync 不能被 seq 去重吃掉，必须置 needsSnapshot');
  assert.equal(outcome.state.appliedSeq, 0, 'resync 必须把水位归 0，否则后续帧全被丢');
});

test('正常帧的 seq 去重仍然生效：重复与更小的 seq 丢弃，更大的接收', () => {
  const base = seeded(['a'], 5);

  const duplicate = applyStreamEvent(base, frame({ type: 'edge.state', id: 'a', state: 'rejected' }, '5'));
  assert.equal(duplicate.state, base, 'seq === appliedSeq 应原样返回（同一引用）');

  const older = applyStreamEvent(base, frame({ type: 'edge.state', id: 'a', state: 'rejected' }, '4'));
  assert.equal(older.state, base, 'seq < appliedSeq 应原样返回');
  assert.equal(duplicate.state.edgeStates['a'], undefined, '被丢弃的帧不能改状态');

  const newer = applyStreamEvent(base, frame({ type: 'edge.state', id: 'a', state: 'rejected' }, '6'));
  assert.equal(newer.state.appliedSeq, 6, '更新的 seq 要推进水位');
  assert.equal(newer.state.edgeStates['a']?.state, 'rejected');
});

test('resync 之后紧接的 node.remove 不会被去重误丢', () => {
  const before = seeded(['a', 'b'], 9);
  const afterResync = applyStreamEvent(before, frame({ type: 'resync' }, '9')).state;
  assert.equal(afterResync.appliedSeq, 0);

  // 下一条帧的 seq 与 resync 撞车（都是被继承的那条），但水位已归 0 → 必须落地。
  const removed = applyStreamEvent(afterResync, frame({ type: 'node.remove', id: 'b' }, '9'));
  assert.equal(removed.state.byId['b'], undefined, 'node.remove 必须生效（否则幽灵节点）');
  assert.ok(removed.state.byId['a'], '无关节点不能被牵连');
});

test('P1-E 快照在途期间应用了 node.remove，落地时不得复活该节点', () => {
  const before = seeded(['a', 'b']);
  const issuedRevision = before.revision;
  const buffered: ParsedEvent[] = [];
  const remove = frame({ type: 'node.remove', id: 'b' }, '3');
  buffered.push(remove);
  const live = applyStreamEvent(before, remove).state;
  assert.equal(live.byId['b'], undefined);

  // 服务端在快照请求发出的那一刻还认为 b 存在 → 旧全量里带着 b。
  const snapshotMap = { a: node('a'), b: node('b') };
  const during = live.revision === issuedRevision ? [] : buffered;
  const merged = applySnapshot(live, snapshotMap, during);
  assert.equal(merged.byId['b'], undefined, '旧快照不能把已删节点复活');
  assert.ok(merged.byId['a']);
});

test('P1-E 快照在途期间新增的节点，落地时不得被旧全量抹掉', () => {
  const before = seeded(['a']);
  const buffered: ParsedEvent[] = [frame({ type: 'node.upsert', id: 'c', state: 'pending' }, '4')];
  const live = applyStreamEvent(before, buffered[0]).state;
  assert.ok(live.byId['c']);

  // 快照是「c 出现之前」的全量。
  const merged = applySnapshot(live, { a: node('a') }, buffered);
  assert.ok(merged.byId['c'], '在途新增的节点不能被旧快照抹掉');
  assert.ok(merged.byId['a']);
});

test('没有在途增量时快照仍是整表替换（服务端已删的节点要消失）', () => {
  const before = seeded(['a', 'b'], 5);
  const merged = applySnapshot(before, { a: node('a') }, []);
  assert.deepEqual(Object.keys(merged.byId), ['a']);
  assert.equal(merged.appliedSeq, 0, '快照落地后水位归 0');
  assert.deepEqual(merged.edgeStates, {}, '全量视图是权威值，旧的 edge 叠加退场');
});

test('停用清单与离线状态独立；刷新、旧版本与 SSE 在途竞态', () => {
  const items = { a: node('a', { state: 'offline' }), b: node('b', { state: 'offline' }) };
  const disabled = applySnapshot(emptyStreamState(), items, [], ['a', 'unknown']);
  assert.equal(disabled.enabledById?.get('a'), false);
  assert.equal(disabled.enabledById?.get('b'), true);
  assert.equal(disabled.enabledById?.has('unknown'), false);
  assert.equal(applySnapshot(disabled, items).enabledById?.get('a'), undefined);
  assert.equal(applySnapshot(disabled, items, [], [false]).enabledById?.get('a'), undefined);
  const enable = frame({ type: 'node.upsert', id: 'a', node: items.a, changes: { enabled: true } }, '10');
  const disable = frame({ type: 'node.upsert', id: 'b', changes: { enabled: false } });
  const next = applySnapshot(disabled, items, [enable, disable], ['a']);
  assert.equal(next.enabledById?.get('a'), true);
  assert.equal(next.byId.a.state, 'offline');
  assert.equal(next.enabledById?.get('b'), false);
  const removed = applyStreamEvent(next, frame({ type: 'node.remove', id: 'b' }, '11')).state;
  assert.equal(removed.enabledById?.has('b'), false);
  const stale = applyStreamEvent(removed, enable).state;
  assert.equal(stale, removed);
  assert.equal(disabled.enabledById?.get('a'), false);
});

test('SSE 建连补抓相同快照不重建画布；工具、状态、心跳和权限变化仍可见', () => {
  const initial = seeded(['a', 'b'], 11);
  const same = applySnapshot(initial, { a: node('a'), b: node('b') }, [], ['a']);
  assert.equal(same.byId, initial.byId);
  assert.equal(same.edgeStates, initial.edgeStates);
  assert.equal(same.appliedSeq, 0);
  assert.equal(same.enabledById?.get('a'), false);
  for (const difference of [
    { tool_names: ['open'] }, { capabilities: ['tools'] }, { state: 'degraded' }, { last_seen: 1234.5 },
  ]) {
    const changed = applySnapshot(initial, { a: node('a', difference), b: node('b') });
    assert.notEqual(changed.byId, initial.byId);
  }
  const replaced = applySnapshot(initial, { a: node('a'), c: node('c') });
  assert.equal(replaced.byId.b, undefined);
  assert.ok(replaced.byId.c);
});
