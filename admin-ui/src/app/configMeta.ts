/**
 * `/settings` 的配置元信息与纯计算。
 *
 * 页面不硬编码「10 项」的键表：`GET /admin/api/config` 返回什么就渲染什么，
 * 这里只负责给已知键配人话标签、分组与危险判定。core 还没下发的键不会画空控件。
 */

import type { AuditRow, ConfigItem, ConfigSource } from './types';

export type ConfigGroup = 'evolve' | 'memory' | 'other';

export interface ConfigMeta {
  label: string;
  hint?: string;
  unit?: string;
  group: ConfigGroup;
  restartOnly?: boolean;
}

export const DEFAULT_MODEL_KEY = 'llm.default_model';

const META: Record<string, ConfigMeta> = {
  [DEFAULT_MODEL_KEY]: {
    label: '全局默认模型',
    hint: '影响这台内核上所有跟随默认设置的会话，从下一轮开始生效。单独选过模型的会话不变。',
    group: 'other',
  },
  'evolve.enabled': {
    label: '自进化总开关',
    hint: '关闭后不再产生新记忆与提案；已有记忆与技能保留，已排队的复盘不再执行。',
    group: 'evolve',
  },
  'evolve.nudge_interval': {
    label: '复盘间隔',
    hint: '每 5–50 轮对话复盘一次。间隔越短，复盘越频繁，费用也越高。',
    unit: '轮',
    group: 'evolve',
  },
  'evolve.daily_token_budget': {
    label: '日 token 预算',
    hint: '复盘、会话收尾与提案共用。0 表示取消内核上限，不会解除模块本地的预算限制。',
    unit: 'token',
    group: 'evolve',
  },
  'evolve.review_interval': {
    label: '会话复盘间隔',
    hint: '会话收尾复盘（session_close）的轮数间隔。',
    unit: '轮',
    group: 'evolve',
  },
  'evolve.flush_min_turns': {
    label: '短会话门槛',
    hint: '低于这个轮数的会话不调 LLM 做收尾，只走规则抽取。',
    unit: '轮',
    group: 'evolve',
  },
  'evolve.session_char_limit': {
    label: '会话写入上限',
    hint: '写入侧预算：超顶返回 MEMORY_FULL，由 evolver 当轮整理。',
    unit: '字符',
    group: 'evolve',
  },
  'evolve.daily_budget_skills': {
    label: '每日提案上限',
    hint: '超了记 evolve_budget_exceeded，不排队。',
    unit: '个/天',
    group: 'evolve',
  },
  'evolve.session_budget_skills': {
    label: '单会话提案上限',
    unit: '个',
    group: 'evolve',
  },
  'memory.session_inject_char_limit': {
    label: '会话注入预算',
    hint: '从下一轮开始，内核按整条记忆截取，换行也计入字符数。不会删除或改写记忆。调高此值不会放宽记忆模块的返回上限。',
    unit: '字符',
    group: 'memory',
  },
  'memory.recall_k_max': {
    label: '召回条数上限',
    hint: '单次 recall 最多返回几条。',
    unit: '条',
    group: 'memory',
  },
  'memory.recall_token_limit': {
    label: '召回 token 上限',
    hint: '单次 recall 的返回预算。',
    unit: 'token',
    group: 'memory',
  },
  'memory.global_capacity': {
    label: '全局记忆上限', unit: '条', group: 'memory', restartOnly: true,
  },
  'memory.ttl_days': {
    label: '记忆保留天数', unit: '天', group: 'memory', restartOnly: true,
  },
  'memory.embedding_model': {
    label: '记忆向量模型', group: 'memory', restartOnly: true,
  },
  'memory.embedding_dim': {
    label: '记忆向量维度', group: 'memory', restartOnly: true,
  },
  'compaction.tail_mode': {
    label: '上下文尾部模式', group: 'memory', restartOnly: true,
  },
  'skills.body_max_chars': {
    label: '技能正文上限', unit: '字符', group: 'memory', restartOnly: true,
  },
  'skills.active_limit': {
    label: '启用技能数量上限', unit: '个', group: 'memory', restartOnly: true,
  },
  'skills.l0_token_budget': {
    label: '技能目录预算',
    hint: '下一轮优先保留已激活技能，其余按触发词命中数从高到低保留。不会删除技能。',
    unit: 'token',
    group: 'memory',
  },
  'compaction.threshold': {
    label: '压缩触发阈值',
    hint: '达到此比例后开始压缩。调整阈值会改变费用曲线：越低，越早压缩。',
    group: 'memory',
  },
  'compaction.target_ratio': {
    label: '压缩目标比例',
    hint: '压缩后尽量保留的上下文占比，必须低于触发阈值。',
    group: 'memory',
  },
  'compaction.protect_last_n': {
    label: '保留最近的消息',
    hint: '最近的这些消息不压缩。同一组工具调用和结果会一起保留。',
    unit: '条',
    group: 'memory',
  },
  'policy.approval_timeout_s': {
    label: '审批超时',
    hint: '高危工具无人决策时的等待上限，超时按拒绝处理并写审计 approval_timeout。',
    unit: '秒',
    group: 'other',
  },
  'audit.retention_days': {
    label: '审计保留天数',
    hint: '清理任务按天调度，改完需重启。',
    unit: '天',
    group: 'other',
  },
  'core.log_level': {
    label: '日志级别',
    group: 'other',
  },
  'e2e.enabled': {
    label: '端到端加密',
    hint: '数据面 Noise 通道开关，改完需重启。',
    group: 'other',
  },
};

export function groupOf(key: string): ConfigGroup {
  if (key.startsWith('evolve.')) return 'evolve';
  if (key.startsWith('memory.') || key.startsWith('compaction.') || key.startsWith('skills.')) {
    return 'memory';
  }
  return 'other';
}

export function metaOf(key: string): ConfigMeta {
  return META[key] ?? { label: key, group: groupOf(key) };
}

export const GROUP_TITLE: Record<ConfigGroup, string> = {
  evolve: '进化',
  memory: '记忆',
  other: '其它热生效项',
};

/**
 * design §7.9 的「只读镜像」：这几项在只读区显示 `value + source`，不给编辑框。
 * 它们仍然会出现在 `GET /admin/api/config` 里，页面按这个集合把它们从可改区摘掉。
 */
export const READ_ONLY_MIRROR: ReadonlySet<string> = new Set([
  'policy.approval_timeout_s',
  'audit.retention_days',
  'e2e.enabled',
]);

// The editor's policy ranges (§7.9) are narrower than older C-18 files.
// C-16 ConfigItem.min/max are integers; ratio controls need decimal bounds.
const LIMITS = new Map<string, readonly [number, number]>([
  ['memory.recall_k_max', [1, 20]],
  ['memory.recall_token_limit', [200, 2_000]],
  ['evolve.flush_min_turns', [2, 20]],
  ['evolve.session_char_limit', [600, 20_000]],
  ['evolve.daily_token_budget', [0, 1_000_000]],
  ['evolve.daily_budget_skills', [0, 20]],
  ['evolve.session_budget_skills', [0, 3]],
  ['skills.l0_token_budget', [1_000, 8_000]],
]);

export function isModuleLimit(key: string): boolean {
  return LIMITS.has(key) && key !== 'skills.l0_token_budget';
}

export function policyRule(key: string) {
  const limit = LIMITS.get(key);
  if (limit) return { min: limit[0], max: limit[1], decimal: false };
  switch (key) {
    case 'memory.session_inject_char_limit': return { min: 600, max: 20_000, decimal: false };
    case 'compaction.threshold': return { min: 0.3, max: 0.9, decimal: true };
    case 'compaction.target_ratio': return { min: 0.1, max: 0.4, decimal: true };
    case 'compaction.protect_last_n': return { min: 5, max: 50, decimal: false };
    default: return null;
  }
}

// FR-9.68: a stale or inconsistent write capability must not move these
// settings into the editor. Never invent rows not sent by an older Core.
export function isRestartRow(item: ConfigItem): boolean {
  return item.mode === 'restart' || META[item.key]?.restartOnly === true;
}

// Visibility is independent of edit authority. Browser sessions and higher
// priority overrides can still inspect the actual value and its provenance.
export function isPolicyRow(item: ConfigItem): boolean {
  return item.mode === 'hot' && !isRestartRow(item) && item.key !== DEFAULT_MODEL_KEY && !READ_ONLY_MIRROR.has(item.key);
}

export function isEvolveControl(key: string): boolean {
  return key === 'evolve.enabled' || key === 'evolve.nudge_interval';
}

export function isEditable(item: ConfigItem): boolean {
  if (isRestartRow(item)) return false;
  if (item.source === 'env' || item.source === 'cli') return false;
  if (isEvolveControl(item.key)) {
    return item.mode === 'hot' && item.writable === true &&
      ['default', 'core.toml', 'overrides'].includes(item.source) &&
      (item.etag === undefined || (typeof item.etag === 'string' && /^"limit-v1-[0-9a-f]{32}"$/.test(item.etag))) &&
      (item.key === 'evolve.enabled' ? typeof item.value === 'boolean' : Number.isInteger(item.value));
  }
  if (policyRule(item.key)) {
    const tag = LIMITS.has(item.key) ? /^"limit-v1-[0-9a-f]{32}"$/ :
      item.key === 'memory.session_inject_char_limit'
      ? /^"inject-v1-[0-9a-f]{32}"$/ : /^"compact-v1-[0-9a-f]{32}"$/;
    return item.mode === 'hot' && item.writable === true &&
      ['default', 'core.toml', 'overrides'].includes(item.source) &&
      typeof item.etag === 'string' && tag.test(item.etag) &&
      typeof item.value === 'number' && Number.isFinite(item.value);
  }
  // Global model edits use a dedicated, versioned picker. Never fall through
  // to the generic, unconditional PUT, even against a partially upgraded Core.
  return item.key !== DEFAULT_MODEL_KEY && !READ_ONLY_MIRROR.has(item.key) && item.writable !== false;
}

export type ConfigKind = 'bool' | 'enum' | 'number' | 'text';

export function kindOf(item: ConfigItem): ConfigKind {
  if (typeof item.value === 'boolean') return 'bool';
  if (Array.isArray(item.values) && item.values.length > 0) return 'enum';
  if (typeof item.value === 'number') return 'number';
  return 'text';
}

export type DangerKind = 'evolve-off' | 'budget-zero' | 'nudge-low' | null;

/** 三项必须二次确认：关总开关、预算归零、复盘间隔调到最短的 5 轮。 */
export function dangerOf(key: string, value: unknown): DangerKind {
  if (key === 'evolve.enabled' && value === false) return 'evolve-off';
  if (key === 'evolve.daily_token_budget' && value === 0) return 'budget-zero';
  if (key === 'evolve.nudge_interval' && value === 5) return 'nudge-low';
  return null;
}

export function sourceLabel(source: ConfigSource | string | undefined): string {
  switch (source) {
    case 'default':
      return '默认值';
    case 'core.toml':
      return 'core.toml';
    case 'overrides':
      return '管理配置（config.overrides.json）';
    case 'env':
      return '环境变量';
    case 'cli':
      return '命令行';
    case undefined:
    case '':
      return '未提供';
    default:
      return '来源未知';
  }
}

export function formatNumber(value: number): string {
  return value.toLocaleString('zh-CN');
}

/** 紧凑数字：估算里的 token 量级不需要千分位。 */
export function formatCompact(value: number): string {
  if (!Number.isFinite(value)) return '—';
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(1)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}k`;
  return `${Math.round(value)}`;
}

export function formatConfigValue(item: ConfigItem): string {
  const value = item.value;
  if (item.key === DEFAULT_MODEL_KEY && value === '') return '按模型优先级自动选择';
  const meta = metaOf(item.key);
  if (meta.restartOnly) {
    if (item.key === 'memory.embedding_model') {
      if (value === '') return '未指定';
      return value === '[redacted]' ? '已配置（名称已隐藏）' : '未能核验';
    }
    if (item.key === 'compaction.tail_mode') {
      return value === 'lean' || value === 'full' ? value : '未能核验';
    }
    const min = item.key === 'memory.ttl_days' ? 0 : item.key === 'skills.body_max_chars' ? 256 : 1;
    if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < min) return '未能核验';
  }
  if (typeof value === 'boolean') return value ? '开' : '关';
  if (typeof value === 'number') {
    return meta.unit ? `${formatNumber(value)} ${meta.unit}` : formatNumber(value);
  }
  if (Array.isArray(value)) return value.length === 0 ? '（空）' : value.join(', ');
  if (value === null || value === undefined) return '—';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

/** 表单里的数字校验；与后端 `_coerce` 保持同一区间。 */
export function validateNumber(item: ConfigItem, raw: string): { value?: number; error?: string } {
  const text = raw.trim();
  if (text.length === 0) return { error: '请输入数字' };
  const rule = policyRule(item.key);
  if (rule?.decimal) {
    if (!/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(text)) return { error: '请输入小数比例，例如 0.35' };
  } else if (!/^-?\d+$/.test(text)) {
    return { error: '只接受整数' };
  }
  const value = Number(text);
  if (rule && !(value >= rule.min && value <= rule.max)) {
    return { error: `请输入 ${rule.min}–${rule.max} 之间的值` };
  }
  if (!Number.isFinite(value)) return { error: '请输入数字' };
  // The older frozen config schema accepts >=1. The policy editor and
  // Memory both require 5–50 (FR-9.67), even against an older Core.
  if (item.key === 'evolve.nudge_interval' && (value < 5 || value > 50)) {
    return { error: '复盘间隔需为 5–50 轮' };
  }
  if (item.min !== undefined && value < item.min) return { error: `不能小于 ${item.min}` };
  if (item.max !== undefined && value > item.max) return { error: `不能大于 ${item.max}` };
  return { value };
}

/** An edit is still bound to the policy the operator actually saw. */
export function policyWrite(
  item: ConfigItem, value: unknown, draftTag: string | undefined, readOnly: boolean,
  confirmed = false,
) {
  if (readOnly || (!policyRule(item.key) && !isEvolveControl(item.key)) ||
    !isEditable(item) || draftTag !== item.etag) return null;
  if (item.key === 'evolve.enabled') {
    if (typeof value !== 'boolean') return null;
  } else if (typeof value !== 'number' || validateNumber(item, String(value)).value !== value) return null;
  const requiresConfirmation = dangerOf(item.key, value) !== null && value !== item.value;
  if (requiresConfirmation && !confirmed) return null;
  return {
    method: 'PUT' as const, ifMatch: draftTag,
    body: { key: item.key, value, ...(requiresConfirmation ? { confirm: true } : {}) },
  };
}

// ------------------------------------------------------------- 复盘成本估算

export interface NudgeEstimate {
  days: number;
  /** 近 7 天按 `llm.call` 的 `purpose=chat` 行估算的对话轮数。 */
  turnsPerDay: number;
  reviewsPerDay: number;
  /** 没有实测样本时为 null —— 不编一个 0 当成本。 */
  tokensPerDay: number | null;
  truncated: boolean;
}

function purposeOf(row: AuditRow): string {
  const extra = row.extra ?? {};
  const purpose = extra['purpose'];
  return typeof purpose === 'string' && purpose.length > 0 ? purpose : 'chat';
}

function tokensOf(row: AuditRow): number {
  const extra = row.extra ?? {};
  const raw = extra['total_tokens'] ?? extra['tokens'];
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : 0;
}

/**
 * 「按近 7 天均值 ≈ N 次/天、≈ M token/天」。
 *
 * 轮数用 `llm.call` 里 `purpose=chat` 的行数估算（一轮至少一次主模型调用）；
 * 单次复盘成本用 `purpose!=chat` 的行做实测均值。没有样本就如实回 null。
 */
export function estimateNudge(rows: AuditRow[], interval: number, days = 7): NudgeEstimate {
  const chat = rows.filter((row) => purposeOf(row) === 'chat').length;
  const aux = rows.filter((row) => purposeOf(row) !== 'chat');
  const auxTokens = aux.reduce((sum, row) => sum + tokensOf(row), 0);
  const turnsPerDay = chat / days;
  const reviewsPerDay = interval > 0 ? turnsPerDay / interval : 0;
  const perReview = aux.length > 0 ? auxTokens / aux.length : null;
  return {
    days,
    turnsPerDay,
    reviewsPerDay,
    tokensPerDay: perReview === null ? null : Math.round(reviewsPerDay * perReview),
    truncated: false,
  };
}

/** The model allow-list is scoped to the admin target, not the paired chat endpoint. */
export function defaultModelChoices(item: ConfigItem, readOnly: boolean): string[] | null {
  if (
    readOnly || item.key !== DEFAULT_MODEL_KEY || item.mode !== 'hot' || item.writable !== true ||
    item.source === 'env' || item.source === 'cli' || typeof item.value !== 'string' ||
    typeof item.etag !== 'string' || !/^"[!#-~]{1,256}"$/.test(item.etag) ||
    !Array.isArray(item.values) || !item.values.includes('') ||
    !item.values.every((id) => typeof id === 'string' && (
      id === '' || (id === id.trim() && /^[^/\x00-\x1f\x7f]+\/[^\x00-\x1f\x7f]+$/.test(id) && !id.endsWith('/'))
    ))
  ) return null;
  return [...new Set(item.values)];
}

export interface ModelDraft {
  value: string;
  etag: string;
}

/** Pin the edit to exactly what was shown, including while a dialog is open. */
export function defaultModelWrite(item: ConfigItem, draft: ModelDraft | null, readOnly: boolean) {
  if (
    !draft || draft.etag !== item.etag || draft.value === item.value ||
    !defaultModelChoices(item, readOnly)?.includes(draft.value)
  ) return null;
  return { method: 'PUT' as const, ifMatch: draft.etag, body: { key: item.key, value: draft.value } };
}
