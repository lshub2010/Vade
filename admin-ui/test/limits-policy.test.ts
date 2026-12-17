import assert from 'node:assert/strict';
import test from 'node:test';
import { isEditable, isModuleLimit, isPolicyRow, policyRule, policyWrite, validateNumber } from '../src/app/configMeta.ts';
import type { ConfigItem } from '../src/app/types.ts';

const etag = '"limit-v1-0123456789abcdef0123456789abcdef"';
const daily = 'evolve.daily_token_budget';
const expected = [
  ['memory.recall_k_max', 1, 20], ['memory.recall_token_limit', 200, 2_000],
  ['evolve.flush_min_turns', 2, 20], ['evolve.session_char_limit', 600, 20_000],
  [daily, 0, 1_000_000], ['evolve.daily_budget_skills', 0, 20], ['evolve.session_budget_skills', 0, 3],
  ['skills.l0_token_budget', 1_000, 8_000],
] as const;

test('§7.9 的模块和目录限额只使用已核对的设备权限、来源、版本和严格整数范围', () => {
  for (const [key, min, max] of expected) {
    const row: ConfigItem = { key, min, max, source: 'default', value: max, default: max,
      mode: 'hot', etag, writable: true };
    assert.equal(isModuleLimit(key), key !== 'skills.l0_token_budget');
    assert.deepEqual(policyRule(key), { min, max, decimal: false });
    assert.ok(isEditable(row));
    for (const override of [{ writable: false }, { etag: undefined }, { source: 'env' },
      { source: 'cli' }, { etag: etag.replace('limit', 'compact') }]) {
      const blocked = { ...row, ...override };
      assert.equal(isPolicyRow(blocked), true);
      assert.equal(isEditable(blocked), false);
      assert.equal(policyWrite(blocked, min, blocked.etag, false, true), null);
    }
    for (const invalid of [min - 1, max + 1, min + 0.5, false, String(max)]) {
      assert.equal(policyWrite(row, invalid, etag, false, true), null);
    }
    assert.equal(policyWrite(row, min, '"old"', false, true), null);
    assert.equal(policyWrite(row, min, etag, true, true), null);
    assert.ok(validateNumber(row, String(max + 1)).error);
    if (key === daily) assert.equal(policyWrite(row, min, etag, false), null);
    assert.deepEqual(policyWrite(row, min, etag, false, true), {
      method: 'PUT', ifMatch: etag, body: { key, value: min, ...(key === daily ? { confirm: true } : {}) },
    });
  }
});
