import assert from 'node:assert/strict';
import test from 'node:test';
import { dangerOf, validateNumber } from '../src/app/configMeta.ts';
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
