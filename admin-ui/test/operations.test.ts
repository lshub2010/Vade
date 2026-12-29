import { test } from 'node:test';
import assert from 'node:assert/strict';
import { browserInvitation, inviteRows } from '../src/canvas/invite.ts';
import { registryPage } from '../src/canvas/state/topologyLimit.ts';
import { summarizeNodes, nodeReport } from '../src/pages/nodeSummary.ts';
import { auditHealth } from '../src/pages/settings/auditHealth.ts';
import type { NodeView } from '../src/app/types.ts';

const invite = { invite_id: '12345678ABCDEF_-', purpose: 'browser', node_id: null, expires_at: 181 };
const grant = { ...invite, pair_code: '青松-A7K2M9', qr_payload: 'private' };

test('清单仅保留四个公开字段，拒绝重复编号、无效目标和路径', () => {
  assert.deepEqual(inviteRows({ items: [grant] }), [invite]);
  assert.throws(() => inviteRows({ items: [invite, invite] }));
  for (const bad of [{ invite_id: '../other' }, { purpose: 'module' }, { node_id: 'wrong' }, { expires_at: null }]) {
    assert.throws(() => inviteRows({ items: [{ ...invite, ...bad }] }));
  }
  const mod = { ...invite, purpose: 'module', node_id: 'org.example.addon#main' };
  assert.deepEqual(inviteRows({ items: [mod] }), [mod]);
  assert.throws(() => browserInvitation({ ...mod, pair_code: grant.pair_code }, 0, 0, 0));
});

test('浏览器码在任一时钟到期后不再展示，响应不接受 URL 或任意文本', () => {
  assert.equal(browserInvitation(grant, 10, 1000, 20).code, grant.pair_code);
  assert.throws(() => browserInvitation(grant, 10, 181000, 20));
  assert.throws(() => browserInvitation(grant, 10, 1, 180010));
  assert.throws(() => browserInvitation({ ...grant, pair_code: grant.qr_payload }, 0, 1, 1));
});

test('节点分组互斥，工具搜索和匿名统计不会导出业务信息', () => {
  const rows = ['online', 'online', 'degraded', 'pending', 'offline', 'rejected', 'new', 'online']
    .map((state, i) => ({ id:'private' + i, state, revoked:i === 7, label:'private-label',
      tool_names:i ? [] : ['PRIVATE_TOOL'], tool_count:2, endpoint:'private-endpoint' } as NodeView));
  const data = summarizeNodes(rows, new Set(['private1', 'private7']));
  assert.deepEqual(registryPage(rows, 'private_tool', 2).items, [rows[0]]);
  assert.equal(data.tools, 2);
  const report = nodeReport(data, 1000);
  assert.doesNotMatch(report, /private/i);
  assert.deepEqual(JSON.parse(report).counts, { all:8, online:1, attention:4, pending:1, disabled:1, revoked:1 });
});

test('审计写入计数不泄露路径，远端和不完整数据不会误报正常', () => {
  assert.equal(auditHealth(undefined), null);
  const counts = { installed:true, degraded:false, total_failures:0, dead_letters:0, overflow_dropped:0,
    write_retries:1, overflow_written:0, rejected_suppressed:0, deadletter_path:'private-file' };
  assert.equal(auditHealth(counts)?.warn, false);
  for (const diff of [{ installed:false }, { degraded:true }, { dead_letters:1 }, { overflow_dropped:1 },
    { total_failures:1 }, { total_failures:null }, { write_retries:-1 }]) {
    const health = auditHealth({ ...counts, ...diff });
    assert.equal(health?.warn, true);
    assert.doesNotMatch(JSON.stringify(health), /private-file/);
  }
});
