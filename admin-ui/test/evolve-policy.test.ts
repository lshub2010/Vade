import assert from 'node:assert/strict';
import test from 'node:test';
import { dangerOf, policyWrite, isEditable, isPolicyRow, formatConfigValue, sourceLabel, validateNumber } from '../src/app/configMeta.ts';
import type { ConfigItem } from '../src/app/types.ts';

const key = 'evolve.nudge_interval';
const row: ConfigItem = { key, value: 10, default: 10, source: 'default', mode: 'hot', min: 1 };

test('间隔 5–50；只有最短间隔需要额外确认，即使旧内核仍报 min=1', () => {
  for (const invalid of ['4', '51', '-1', '5.1', '']) {
    assert.ok(validateNumber(row, invalid).error);
  }
  assert.deepEqual(validateNumber(row, '5'), { value: 5 });
  assert.deepEqual(validateNumber(row, '50'), { value: 50 });
  assert.equal(dangerOf(key, 5), 'nudge-low');
  assert.equal(dangerOf(key, 6), null);
  assert.equal(dangerOf(key, 50), null);
  assert.equal(dangerOf('evolve.enabled', false), 'evolve-off');
  assert.equal(dangerOf('evolve.daily_token_budget', 0), 'budget-zero');
});

test('只读、环境和命令行覆盖仍在策略组显示当前值和来源，不提供写入', () => {
  for (const item of [row, { ...row, key: 'evolve.enabled', value: false, default: true }]) {
    for (const source of ['overrides', 'cli', 'env'] as const) {
      const effective = { ...item, source, writable: false };
      assert.equal(isPolicyRow(effective), true);
      assert.equal(isEditable(effective), false);
      assert.ok(formatConfigValue(effective));
      assert.ok(sourceLabel(source));
      if (source !== 'overrides') assert.equal(isEditable({ ...effective, writable: true }), false);
    }
    assert.equal(isEditable({ ...item, writable: true }), true);
  }
  // The model picker, restart group and mirrors retain their dedicated slots.
  for (const key of ['llm.default_model', 'policy.approval_timeout_s', 'e2e.enabled', 'audit.retention_days']) {
    assert.equal(isPolicyRow({ ...row, key }), false);
  }
  assert.equal(isPolicyRow({ ...row, mode: 'restart' }), false);
});

test('复盘开关与间隔绑定原行版本；确认不替代版本，旧端保持兼容', () => {
  const etag = '"limit-v1-0123456789abcdef0123456789abcdef"';
  const interval = { ...row, writable: true, etag };
  const enabled = { ...interval, key: 'evolve.enabled', value: true };
  for (const [item, value] of [[enabled, false], [interval, 5]] as const) {
    assert.equal(isEditable(item), true);
    assert.equal(isEditable({ ...item, etag: '*' }), false);
    assert.equal(policyWrite(item, value, etag, true, true), null);
    assert.equal(policyWrite(item, value, 'stale', false, true), null);
    assert.equal(policyWrite(item, value, etag, false), null);
    assert.deepEqual(policyWrite(item, value, etag, false, true), {
      method: 'PUT', ifMatch: etag, body: { key: item.key, value, confirm: true },
    });
    assert.ok(policyWrite({ ...item, etag: undefined }, value, undefined, false, true));
  }
  assert.equal(policyWrite(enabled, 0, etag, false, true), null);
  assert.equal(policyWrite(interval, false, etag, false, true), null);
  assert.equal(policyWrite(interval, 4, etag, false, true), null);
});
