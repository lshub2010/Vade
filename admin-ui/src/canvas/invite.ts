/** C-08 module invitations. The launch command contains neither the code nor
 * an untrusted module ID interpolated as a shell command. */
export interface Target {
  moduleId: string;
  instanceId: string;
  endpoint: string;
  entry: string;
}

export interface Invitation {
  id: string;
  nodeId: string;
  expires: number;
  deadline: number;
}

const MODULE = /^[a-z][a-z0-9]*(?:\.[a-z][a-z0-9_-]*)+$/;
const INSTANCE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const ENTRY = /^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$/;
const CODE = /^[\u4e00-\u9fff]{2}-[A-HJ-NP-Z2-9]{6}$/;

function endpointParts(endpoint: string) {
  // This is a user-confirmed data endpoint, never inferred from the admin URL.
  const parts = /^wss:\/\/([a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\]):([1-9]\d{0,4})\/ws$/.exec(endpoint);
  if (!parts || endpoint.length > 280 || Number(parts[2]) > 65535) return null;
  try {
    const host = new URL(endpoint).hostname;
    if (host !== parts[1].toLowerCase() || host === '0.0.0.0' || host === '[::]') return null;
    if (!host.startsWith('[') &&
        !host.split('.').every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label))) return null;
    return { host, port: parts[2] };
  } catch {
    return null;
  }
}

export function invalidTarget(target: Target): string {
  if (target.moduleId.length > 128 || !MODULE.test(target.moduleId)) return '请填写清单里的完整模块 ID。';
  if (!INSTANCE.test(target.instanceId)) return '实例 ID 需为 1–32 位小写英数或短横线，首位不能为短横线。';
  if (target.endpoint && !endpointParts(target.endpoint)) return '请核对数据地址，格式为 wss://主机:端口/ws。';
  if (target.entry && (!target.endpoint || target.entry.length > 128 || !ENTRY.test(target.entry))) {
    return '生成启动命令需填写可信数据地址和有效的 Python 包入口。';
  }
  return '';
}

export function parseInvitation(raw: unknown, target: Target, nowMs: number, began: number) {
  const value = raw as Record<string, unknown>;
  const nodeId = target.moduleId + '#' + target.instanceId;
  if (!value || invalidTarget(target) || value.purpose !== 'module' || value.node_id !== nodeId ||
      typeof value.invite_id !== 'string' || !/^[A-Za-z0-9_-]{16}$/.test(value.invite_id) ||
      typeof value.pair_code !== 'string' || !CODE.test(value.pair_code) ||
      typeof value.expires_at !== 'number' || !Number.isSafeInteger(value.expires_at) ||
      value.expires_at <= 0 || value.expires_at > Number.MAX_SAFE_INTEGER / 1000) return null;
  // Use both clocks, so changing the system time never extends display beyond
  // 180 seconds from starting this request; never display if already expired.
  const invitation: Invitation = {
    id: value.invite_id,
    nodeId,
    expires: value.expires_at * 1000,
    deadline: began + 180_000,
  };
  return { invitation, code: invitation.expires > nowMs ? value.pair_code : '' };
}

export function secondsLeft(invite: Invitation, nowMs: number, monotonicMs: number): number {
  return Math.max(0, Math.ceil(Math.min(invite.expires - nowMs, invite.deadline - monotonicMs) / 1000));
}

export function localQr(target: Target, fp8: string | null, code: string): string | null {
  const endpoint = endpointParts(target.endpoint);
  if (invalidTarget(target) || !endpoint || !fp8 || !/^[a-f0-9]{16}$/.test(fp8) || !CODE.test(code)) return null;
  // T6 data-plane handoff. Never follow qr_payload as a URL, render it with
  // a third-party QR service, or treat the short display ID as a trust pin.
  return 'vade://pair?' + new URLSearchParams({ h: endpoint.host, p: endpoint.port, c: code, fp: fp8 });
}

export function launchCommand(target: Target): string | null {
  if (!target.entry || invalidTarget(target)) return null;
  // A one-shot Bash subshell avoids putting a live code in clipboard,
  // shell history or command-line arguments. The SDK accepts VADE_PAIR_CODE.
  return `(IFS= read -r -s -p 'Pair code: ' vade_code && printf '\\n' && VADE_PAIR_CODE="$vade_code" python -m '${target.entry}' --core '${target.endpoint}' --instance-id '${target.instanceId}')`;
}

export interface InviteRow {
  invite_id: string;
  purpose: 'browser' | 'module';
  node_id: string | null;
  expires_at: number;
}

function publicRow(value: unknown): InviteRow {
  const row = value as InviteRow;
  if (!row || typeof row.invite_id !== 'string' || !/^[A-Za-z0-9_-]{16}$/.test(row.invite_id) ||
      !Number.isSafeInteger(row.expires_at) || row.expires_at < 1 || row.expires_at > 8_640_000_000_000 ||
      !(row.purpose === 'browser' && row.node_id === null || row.purpose === 'module' &&
        typeof row.node_id === 'string' && row.node_id.length <= 161 && row.node_id.split('#').length === 2 &&
        MODULE.test(row.node_id.split('#')[0]) && INSTANCE.test(row.node_id.split('#')[1]))) {
    throw new Error('无效邀请记录');
  }
  const { invite_id, purpose, node_id, expires_at } = row;
  return { invite_id, purpose, node_id, expires_at };
}

export function inviteRows(payload: unknown): InviteRow[] {
  const items = (payload as { items?: unknown })?.items;
  if (!Array.isArray(items)) throw new Error('缺少邀请清单');
  const rows = items.map(publicRow);
  if (new Set(rows.map(row => row.invite_id)).size !== rows.length) throw new Error('邀请编号冲突');
  return rows;
}

export function browserInvitation(value: unknown, began: number, now: number, monotonic: number) {
  const row = publicRow(value);
  const code = (value as { pair_code: unknown }).pair_code;
  if (row.purpose !== 'browser' || typeof code !== 'string' || !CODE.test(code) ||
      row.expires_at * 1000 <= now || began + 180_000 <= monotonic) throw new Error('无法显示配对码');
  return { row, code, deadline: began + 180_000 };
}
