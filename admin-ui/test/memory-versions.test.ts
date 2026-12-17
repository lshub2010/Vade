import assert from 'node:assert/strict';
import test from 'node:test';
import type { MemoryItem } from '../src/app/types.ts';
import { memoryVersions } from '../src/app/memoryVersions.ts';

const id = (number: number) => String(number).padStart(26, '0');
const row: MemoryItem = {
  id: id(10), layer: 'global', namespace: 'test', status: 'active', created_at: 10,
};

test('只将 supersedes 明列的条目标成直接前任，不根据链序或时间猜关系', () => {
  const item: MemoryItem = {
    ...row, supersedes: [id(1), id(1), id(10), id(7)],
    chain: [
      { id: id(11), status: 'active', created_at: 1 },
      { id: id(10), status: 'active', created_at: 10 },
      { id: id(1), status: 'superseded', created_at: 15 },
      { id: id(1), status: 'active', created_at: 30 },
      { id: id(9), status: 'archived', created_at: 0 },
    ],
  };
  assert.deepEqual(memoryVersions(item), [
    { id: id(1), direct: true, status: 'superseded', createdAt: 15 },
    { id: id(7), direct: true },
    { id: id(11), direct: false, status: 'active', createdAt: 1 },
    { id: id(9), direct: false, status: 'archived', createdAt: undefined },
  ]);
  assert.deepEqual(memoryVersions(row), []);
  assert.deepEqual(memoryVersions({ ...row, supersedes: [id(3)] }), [{ id: id(3), direct: true }]);
});

test('仅展示有界版本引用；不转发正文、未知路径或无效状态', () => {
  const chain = Array.from({ length: 150 }, (_, i) => ({
    id: id(100 + i), status: 'active' as const, created_at: i + 1, text: 'unrelated body',
  }));
  const versions = memoryVersions({ ...row, chain });
  assert.equal(versions.length, 100);
  assert.ok(!JSON.stringify(versions).includes('unrelated body'));
  const malformed = { ...row, supersedes: ['..', 'other/name'], chain: [
    null, { id: id(14), status: 'unknown' }, { id: '../x', status: 'active' },
  ] } as unknown as MemoryItem;
  assert.deepEqual(memoryVersions(malformed), []);
});
