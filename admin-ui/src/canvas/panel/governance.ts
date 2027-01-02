/** RFC-0029. A partial description is not a safe confirmation. */
const MODULE = /^[a-z][a-z0-9]*(?:\.[a-z][a-z0-9_-]*)+$/;
const INSTANCE = /^[a-z0-9][a-z0-9-]{0,31}$/;
const TOOL = /^[a-z][a-z0-9_]{0,63}$/;
const MODE = ['exclusive', 'pooled', 'mirrored'] as const;
const RISK = ['low', 'medium', 'high'] as const;

export type Mode = typeof MODE[number];
export type Risk = typeof RISK[number];
export type Intent = { kind: 'enable' | 'disable' | 'disconnect' | 'revoke' } |
  { kind: 'mode'; mode: Mode } | { kind: 'raise'; name: string; risk: Risk };
export interface Preview {
  id: string;
  etag: string;
  enabled: boolean;
  connected: boolean;
  module_node_ids: string[];
  impact: { tool_count: number; tool_names: string[]; sessions_affected: number | null };
  revocation: { node_ids: string[]; tool_count: number; tool_names: string[] };
  concurrency: { declared: Mode | null; effective: Mode | null; options: Mode[] };
  risks: Array<{ name: string; declared: Risk; effective: Risk }>;
}

function identifier(value: string, kind: 'node' | 'tool'): boolean {
  const parts = value.split(kind === 'node' ? '#' : '/');
  if (parts.length !== 2 || !parts[0] || !parts[1]) return false;
  return parts[0].length <= 128 && MODULE.test(parts[0]) &&
    (kind === 'node' ? INSTANCE : TOOL).test(parts[1]);
}

function unique(values: unknown, max: number, test: (value: string) => boolean): values is string[] {
  return Array.isArray(values) && values.length <= max && new Set(values).size === values.length &&
    values.every(value => typeof value === 'string' && test(value));
}

export function validPreview(raw: unknown, id: string): raw is Preview {
  const p = raw as Preview;
  if (!p || p.id !== id || !identifier(id, 'node') || typeof p.etag !== 'string' ||
      !/^"node-v1-[a-f0-9]{32}"$/.test(p.etag) ||
      typeof p.enabled !== 'boolean' || typeof p.connected !== 'boolean' || !p.impact ||
      !p.revocation || !p.concurrency || !Array.isArray(p.risks)) return false;
  const { module_node_ids: siblings, impact, revocation, concurrency, risks } = p;
  const module = id.split('#')[0]!;
  if (!unique(siblings, 64, value => identifier(value, 'node') && value.startsWith(module + '#')) ||
      !siblings.includes(id) ||
      !unique(revocation.node_ids, 64, value => identifier(value, 'node')) ||
      !revocation.node_ids.includes(id) ||
      !unique(revocation.tool_names, 256, value => identifier(value, 'tool')) ||
      revocation.tool_count !== revocation.tool_names.length ||
      !unique(impact.tool_names, 64, value => TOOL.test(value)) ||
      impact.tool_count !== impact.tool_names.length || risks.length !== impact.tool_count ||
      (impact.sessions_affected !== null && (!Number.isSafeInteger(impact.sessions_affected) ||
        impact.sessions_affected < 0))) return false;
  const names = new Set<string>();
  for (const row of risks) {
    if (!row || !impact.tool_names.includes(row.name) || names.has(row.name) ||
        !revocation.tool_names.includes(module + '/' + row.name) ||
        !RISK.includes(row.declared) || !RISK.includes(row.effective) ||
        RISK.indexOf(row.effective) < RISK.indexOf(row.declared)) return false;
    names.add(row.name);
  }
  const { declared, effective, options } = concurrency;
  if (!unique(options, 2, value => MODE.includes(value as Mode))) return false;
  if (declared === null) return effective === null && options.length === 0 && !risks.length;
  return effective !== null && options.includes(effective) && options.includes(declared) &&
    options.every(value => value === 'exclusive' || value === declared);
}

export function raises(current: Risk): Risk[] {
  return RISK.filter(value => RISK.indexOf(value) > RISK.indexOf(current));
}

export function controlRequest(preview: Preview, action: Intent) {
  if (!validPreview(preview, preview.id)) return null;
  const endpoint = '/admin/api/nodes/' + encodeURIComponent(preview.id);
  const ifMatch = preview.etag;
  if (action.kind === 'disconnect' || action.kind === 'revoke') {
    if (action.kind === 'disconnect' && !preview.connected) return null;
    return { path: endpoint + '/' + action.kind, options: { method: 'POST' as const, ifMatch, body: {} } };
  }
  let body: Record<string, unknown>;
  if (action.kind === 'raise') {
    const current = preview.risks.find(row => row.name === action.name);
    if (!current || !raises(current.effective).includes(action.risk)) return null;
    body = { risk: { [action.name]: action.risk } };
  } else if (action.kind === 'mode') {
    if (action.mode === preview.concurrency.effective || !preview.concurrency.options.includes(action.mode)) return null;
    body = { concurrency: action.mode };
  } else {
    if (action.kind !== 'enable' && action.kind !== 'disable') return null;
    const enabled = action.kind === 'enable';
    if (enabled === preview.enabled) return null;
    body = { enabled };
  }
  return { path: endpoint, options: { method: 'PATCH' as const, ifMatch, body } };
}

export interface Receipt {
  ok: true;
  audit_id: string | null;
  audit_unavailable?: boolean;
}

/** Do not dismiss the module panel after a partial multi-binding revoke. */
export function validReceipt(raw: unknown, preview: Preview, action: Intent): raw is Receipt {
  const r = raw as Record<string, unknown>;
  if (!r || r.ok !== true || (r.audit_id !== null &&
      (typeof r.audit_id !== 'string' || !r.audit_id || r.audit_id.length > 128)) ||
      (r.audit_unavailable !== undefined && typeof r.audit_unavailable !== 'boolean')) return false;
  if (action.kind === 'disconnect') return true;
  if (action.kind === 'revoke') {
    const expected = preview.revocation.node_ids;
    return Number.isSafeInteger(r.connections_closed) && (r.connections_closed as number) >= 0 &&
      unique(r.unbound, 64, id => expected.includes(id)) && r.unbound.length === expected.length;
  }
  if (r.id !== preview.id) return false;
  const impact = r.impact as Record<string, unknown>;
  if (!impact || !unique(impact.tool_names, 64, name => TOOL.test(name)) ||
      impact.tool_names.length !== impact.tool_count || !impact.changes) return false;
  const changes = impact.changes as Record<string, unknown>;
  if (Object.keys(changes).length !== 1) return false;
  if (action.kind === 'mode') return changes.concurrency === action.mode;
  if (action.kind === 'raise') {
    const risk = changes.risk as Record<string, unknown>;
    return !!risk && Object.keys(risk).length === 1 && risk[action.name] === action.risk;
  }
  return changes.enabled === (action.kind === 'enable');
}
