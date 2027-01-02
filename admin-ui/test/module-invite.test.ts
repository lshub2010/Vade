import test from 'node:test';
import assert from 'node:assert/strict';
import { invalidTarget, launchCommand, localQr, parseInvitation, secondsLeft } from '../src/canvas/invite.ts';

const target = {
  moduleId: 'com.example.local', instanceId: 'main', endpoint: 'wss://example.invalid:8443/ws', entry: 'demo.local',
};
const code = '青松-A7K2M9';
const fp = 'ab1234567890cdef';
const now = 1_800_000_000_000;
const data = { invite_id: 'aBcde1234_-abcde', node_id: 'com.example.local#main', pair_code: code,
  purpose: 'module', expires_at: now / 1000 + 180 };

test('只接受这一次、精确匹配清单与实例的模块邀请；仅保留撤销所需的非码字段', () => {
  const issued = parseInvitation(data, target, now, 400);
  assert.ok(issued);
  assert.equal(issued.code, code);
  assert.ok(!JSON.stringify(issued.invitation).includes(code));
  for (const bad of [
    { purpose: 'browser' }, { node_id: 'com.example.other#main' }, { node_id: 'com.example.local#pending' },
    { invite_id: 'not/a/path' }, { pair_code: '青松-OIL1X0' }, { pair_code: code + '\n' }, { expires_at: NaN },
  ]) assert.equal(parseInvitation({ ...data, ...bad }, target, now, 0), null);
  assert.equal(parseInvitation(data, target, now + 180_000, 0)?.code, '');
});

test('本机回拨不延长展示，服务器时间提前到期也要清空', () => {
  const issued = parseInvitation(data, target, now, 400)!;
  assert.equal(secondsLeft(issued.invitation, now, 400), 180);
  assert.equal(secondsLeft(issued.invitation, now + 179_500, 1000), 1);
  assert.equal(secondsLeft(issued.invitation, now + 180_000, 1000), 0);
  assert.equal(secondsLeft(issued.invitation, now - 300_000, 180_400), 0);
});

test('扫码数据必须来自明确提供的数据端点，不能臆测管理地址，也不输出可直接打开的外链', () => {
  const qr = localQr(target, fp, code)!;
  assert.match(qr, /^vade:\/\/pair\?h=example\.invalid&p=8443&c=%/);
  const parsed = new URL(qr);
  assert.equal(parsed.searchParams.get('c'), code);
  assert.equal(parsed.searchParams.get('fp'), fp);
  assert.ok(!qr.includes(code));
  assert.equal(localQr(target, null, code), null);
  const manual = { ...target, endpoint: '', entry: '' };
  assert.equal(invalidTarget(manual), '');
  assert.equal(localQr(manual, fp, code), null);
  assert.equal(launchCommand(manual), null);
  assert.equal(invalidTarget({ ...target, endpoint: 'wss://[::1]:8443/ws' }), '');
});

test('启动行只在交互提示读取配对码；模块、实例、地址和入口须各自合法', () => {
  const shell = launchCommand(target)!;
  assert.ok(!shell.includes(code));
  assert.ok(!shell.includes('--pair-code'));
  assert.ok(shell.includes('VADE_PAIR_CODE="$vade_code"'));
  assert.ok(shell.includes("python -m 'demo.local' --core 'wss://example.invalid:8443/ws' --instance-id 'main'"));
  for (const invalid of [
    { endpoint: 'ws://local:8443/ws' }, { endpoint: 'https://test.invalid:8444/admin' },
    { endpoint: 'wss://host:8443/ws?query=x' }, { endpoint: 'wss://user@host:8443/ws' },
    { endpoint: 'wss://host:65536/ws' }, { endpoint: 'wss://127.1:8443/ws' },
    { endpoint: 'wss://host:8443/ws#part' }, { endpoint: 'wss://[::]:8443/ws' },
    { moduleId: 'not_valid' }, { instanceId: 'Upper' }, { instanceId: 'foo bar' }, { entry: 'not a command' },
  ]) {
    const changed = { ...target, ...invalid };
    assert.ok(invalidTarget(changed));
    assert.equal(localQr(changed, fp, code), null);
    assert.equal(launchCommand(changed), null);
  }
});
