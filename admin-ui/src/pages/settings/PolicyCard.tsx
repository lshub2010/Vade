import { useCallback, useEffect, useMemo, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, api, describeError } from '../../app/api';
import { DefaultModelRow } from './DefaultModelRow';
import { ConfirmDialog } from '../../app/ConfirmDialog';
import {
  DEFAULT_MODEL_KEY,
  GROUP_TITLE,
  isModuleLimit,
  policyRule,
  policyWrite,
  dangerOf,
  estimateNudge,
  formatCompact,
  formatConfigValue,
  formatNumber,
  groupOf,
  isEditable,
  isEvolveControl,
  isPolicyRow,
  kindOf,
  metaOf,
  sourceLabel,
  validateNumber,
} from '../../app/configMeta';
import type { ConfigGroup, DangerKind } from '../../app/configMeta';
import { formatFingerprint } from '../../app/format';
import type {
  AuditListResponse,
  AuditRow,
  ConfigItem,
  ConfigPutResponse,
  ConfigUsage,
} from '../../app/types';

const ESTIMATE_DAYS = 7;
const AUDIT_PAGE_CAP = 20;

export interface PolicyCardProps {
  items: ConfigItem[];
  reloadConfig: () => Promise<ConfigItem[] | null>;
  readOnly: boolean;
  usage: ConfigUsage | null;
  usageError: string;
  onSaved: () => Promise<void>;
  onUsageRefresh: () => void;
  fp8: string | null;
}

/** 记忆与进化策略：热生效的键才给控件，需重启的项照实标注。 */
export function PolicyCard({
  items,
  reloadConfig,
  readOnly,
  usage,
  usageError,
  onSaved,
  onUsageRefresh,
  fp8,
}: PolicyCardProps): ReactElement {
  const [auditRows, setAuditRows] = useState<AuditRow[] | null>(null);
  const [auditTruncated, setAuditTruncated] = useState(false);
  const [auditError, setAuditError] = useState('');

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const result = await loadLlmCalls(7);
        if (cancelled) return;
        setAuditRows(result.rows);
        setAuditTruncated(result.truncated);
        setAuditError('');
      } catch (cause) {
        if (cancelled) return;
        setAuditRows(null);
        setAuditError(describeError(cause));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const modelRows = items.filter((item) => item.key === DEFAULT_MODEL_KEY);
  const policies = items.filter(isPolicyRow);
  const groups: ConfigGroup[] = ['evolve', 'memory', 'other'];
  const missing = MISSING_DESIGN_KEYS.filter((key) => !items.some((item) => item.key === key));
  const hotCount = items.filter((item) => item.mode === 'hot').length;

  return (
    <section className="card" aria-labelledby="settings-policy">
      <header className="card-head">
        <div>
          <h2 id="settings-policy">默认模型与运行策略</h2>
          <p className="card-sub">
            内核策略从下一轮或下次触发起使用。模块限额只通知已明确选择的实例，已发送不代表模块已采用。每次修改都记入审计{' '}
            <code>config.changed</code>，落 <code>data/config.overrides.json</code>，不回写{' '}
            <code>core.toml</code>。
          </p>
        </div>
      </header>

      {readOnly ? (
        <p className="notice notice-readonly">
          浏览器只读会话：下面是当前生效值，不渲染输入框。要改策略请用 Vade App 打开管理面。
        </p>
      ) : null}

      {modelRows.length === 1 ? (
        <DefaultModelRow item={modelRows[0]} readOnly={readOnly} fp8={fp8} reload={reloadConfig} />
      ) : (
        <p className="hint">此内核未提供可核对的全局默认模型设置。可由管理员在内核配置中指定。</p>
      )}

      {policies.length === 0 && modelRows.length === 0 ? (
        <p className="muted">内核没有提供可显示的策略项。</p>
      ) : null}

      {groups.map((group) => {
        const rows = policies.filter((item) => groupOf(item.key) === group);
        if (rows.length === 0) return null;
        return (
          <div className="config-group" key={group}>
            <h3 className="config-group-title">{GROUP_TITLE[group]}</h3>
            <div className="config-rows">
              {rows.map((item) => (
                <ConfigRow
                  key={item.key}
                  item={item}
                  readOnly={readOnly || !isEditable(item)}
                  usage={usage}
                  usageError={usageError}
                  onUsageRefresh={onUsageRefresh}
                  auditRows={auditRows}
                  auditTruncated={auditTruncated}
                  auditError={auditError}
                  onSaved={onSaved}
                />
              ))}
            </div>
          </div>
        );
      })}

      {auditError && policies.some((item) => item.key === 'evolve.nudge_interval') ? (
        <p className="hint">
          成本估算依赖审计里的 <code>llm.call</code> 行，当前读取失败（{auditError}），先不显示估算。
        </p>
      ) : null}

      {missing.length > 0 ? (
        <p className="hint">
          本版本 core 下发 {hotCount} 项热生效配置。设计文档里的
          「记忆与进化策略 10 项」中，其余键（
          {missing.slice(0, 3).map((key) => (
            <code key={key}>{key}</code>
          ))}{' '}
          …）core 尚未暴露 —— 页面不画空控件，core 提供后会自动出现。需重启的项在下方只读区。
        </p>
      ) : null}

      {fp8 ? (
        <p className="hint">
          设备指纹核对：core <code>{formatFingerprint(fp8)}</code>。
        </p>
      ) : null}
    </section>
  );
}

interface ConfigRowProps {
  item: ConfigItem;
  readOnly: boolean;
  usage: ConfigUsage | null;
  usageError: string;
  onUsageRefresh: () => void;
  auditRows: AuditRow[] | null;
  auditTruncated: boolean;
  auditError: string;
  onSaved: () => Promise<void>;
}

function ConfigRow({
  item,
  readOnly,
  usage,
  usageError,
  onUsageRefresh,
  auditRows,
  auditTruncated,
  auditError,
  onSaved,
}: ConfigRowProps): ReactElement {
  const meta = metaOf(item.key);
  const kind = kindOf(item);
  const rule = policyRule(item.key);
  const min = rule?.min ?? item.min;
  const max = rule?.max ?? item.max;
  const [draftTag, setDraftTag] = useState(item.etag);
  const [draft, setDraft] = useState<string | boolean>(() => draftOf(item));
  const [dirty, setDirty] = useState(false);
  const [error, setError] = useState('');
  const [phase, setPhase] = useState<'idle' | 'saving' | 'applied' | 'restart' | 'sent' | 'stored'>('idle');
  const [danger, setDanger] = useState<DangerKind>(null);
  const [pendingValue, setPendingValue] = useState<number | boolean | null>(null);

  useEffect(() => {
    setDraft(draftOf(item));
    setDraftTag(item.etag);
    setDirty(false);
    setDanger(null);
    setPendingValue(null);
  }, [item.key, item.value, item.etag, readOnly]);

  const save = useCallback(
    async (value: unknown, confirmed: boolean): Promise<void> => {
      setPhase('saving');
      setError('');
      try {
        const body: Record<string, unknown> = { key: item.key, value };
        if (confirmed) body.confirm = true;
        const request = policyRule(item.key) || isEvolveControl(item.key)
          ? policyWrite(item, value, draftTag, readOnly, confirmed)
          : { method: 'PUT' as const, body };
        if (!request || readOnly) {
          setPhase('idle');
          setError('策略设置已变更，请核对最新值后重新编辑。');
          return;
        }
        const result = await api<ConfigPutResponse>('/admin/api/config', request);
        if (result && typeof result.error === 'string' && result.error.length > 0) {
          setError(result.error);
          setPhase('idle');
          return;
        }
        if (result?.applied === result?.needs_restart ||
            (result?.applied !== true && result?.needs_restart !== true)) {
          setPhase('idle');
          setError('内核未确认是否生效，请刷新后核对。');
          return;
        }
        if (isModuleLimit(item.key)) {
          if (result.delivery === 'sent_unconfirmed' && result.applied === true) {
            setPhase('sent');
          } else if (result.delivery === 'not_sent' && result.needs_restart === true) {
            setPhase('stored');
          } else {
            setPhase('idle');
            setError('内核没有返回明确的投递状态，请刷新核对后再操作。');
            await onSaved();
            return;
          }
        } else {
          setPhase(result.needs_restart ? 'restart' : 'applied');
        }
        setDirty(false);
        await onSaved();
      } catch (cause) {
        setPhase('idle');
        if (policyRule(item.key) && cause instanceof ApiError && cause.code === 'TOOL_CONFLICT') {
          setError('策略设置已变更，未覆盖。请核对最新值后重新编辑。');
          await onSaved(); // reload only, never replay a stale write
        } else {
          setError(putError(cause));
        }
      }
    },
    [item, draftTag, readOnly, onSaved],
  );

  const requestSave = (): void => {
    if (readOnly) return;
    setError('');
    if (kind === 'bool') {
      const value = draft === true;
      const rule = dangerOf(item.key, value);
      if (rule) {
        setPendingValue(value);
        setDanger(rule);
        return;
      }
      void save(value, false);
      return;
    }
    if (kind === 'number') {
      const parsed = validateNumber(item, String(draft));
      if (parsed.error) {
        setError(parsed.error);
        return;
      }
      const value = parsed.value ?? 0;
      const rule = dangerOf(item.key, value);
      if (rule) {
        setPendingValue(value);
        setDanger(rule);
        return;
      }
      void save(value, false);
      return;
    }
    void save(String(draft), false);
  };

  const estimate = useMemo(() => {
    if (item.key !== 'evolve.nudge_interval' || auditRows === null) return null;
    const interval =
      typeof draft === 'string' ? Number.parseInt(draft, 10) : Number.parseInt(String(item.value), 10);
    if (!Number.isFinite(interval) || interval <= 0) return null;
    return { ...estimateNudge(auditRows, interval, ESTIMATE_DAYS), truncated: auditTruncated };
  }, [item.key, draft, item.value, auditRows, auditTruncated]);

  const usageRatio =
    usage && usage.tokens_budget > 0 ? Math.min(1, usage.tokens_used / usage.tokens_budget) : 0;

  return (
    <div className="config-row">
      <div className="config-main">
        <div className="config-label">
          <span className="config-name">{meta.label}</span>
          <code className="config-key">{item.key}</code>
          {readOnly ? <span className="badge badge-muted">只读</span> : null}
        </div>
        {meta.hint ? <p className="hint">{meta.hint}</p> : null}
        {isModuleLimit(item.key) && (
          <p className="hint">运行中的模块只会收紧限额。放宽时需核对模块本地设置并重启该模块。</p>
        )}
        {dangerOf(item.key, item.value) && <span className="badge badge-danger">需谨慎</span>}

        {readOnly ? (
          <p className="config-value-line">{formatConfigValue(item)}</p>
        ) : kind === 'bool' ? (
          <div className="switch-row">
            <button
              type="button"
              role="switch"
              aria-checked={draft === true}
              aria-label={meta.label}
              className="switch"
              onClick={() => {
                setDraft(draft !== true);
                setDirty(true);
                setPhase('idle');
              }}
            />
            <span className="muted">{draft === true ? '开' : '关'}</span>
          </div>
        ) : kind === 'enum' ? (
          <select
            className="input input-inline"
            value={String(draft)}
            onChange={(event) => {
              setDraft(event.target.value);
              setDirty(true);
              setPhase('idle');
            }}
          >
            {(item.values ?? []).map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        ) : (
          <div className="number-row">
            <input
              className="input input-number"
              type="number"
              aria-label={meta.label}
              inputMode={rule?.decimal ? 'decimal' : 'numeric'}
              step={rule?.decimal ? 'any' : 1}
              min={min}
              max={max}
              value={String(draft)}
              aria-invalid={error.length > 0}
              onChange={(event) => {
                setDraft(event.target.value);
                setDirty(true);
                setPhase('idle');
              }}
            />
            {meta.unit ? <span className="muted">{meta.unit}</span> : null}
            {min !== undefined && max !== undefined ? (
              <span className="hint">
                范围 {min}–{max}
              </span>
            ) : null}
          </div>
        )}

        {estimate ? (
          <p className="hint estimate-line">
            {auditError
              ? '审计不可用，暂时无法估算复盘成本。'
              : estimate.turnsPerDay < 0.05
                ? '近 7 天没有对话记录，无法估算复盘成本。'
                : `按近 7 天均值（约 ${estimate.turnsPerDay.toFixed(1)} 轮/天）：≈ ${estimate.reviewsPerDay.toFixed(1)} 次复盘/天、≈ ${
                    estimate.tokensPerDay === null
                      ? '无 token 样本'
                      : `${formatCompact(estimate.tokensPerDay)} token/天`
                  }`}
            {estimate.truncated ? '（样本已截断，实际更高）' : ''}
          </p>
        ) : null}

        {item.key === 'evolve.daily_token_budget' ? (
          <div className="usage-block">
            {usage ? (
              <>
                <div className="usage-head">
                  <span>
                    今日（{usage.day}）已用 <strong>{formatNumber(usage.tokens_used)}</strong>
                    {usage.tokens_budget > 0 ? (
                      <>
                        {' / '}
                        {formatNumber(usage.tokens_budget)} token
                      </>
                    ) : (
                      ' token（内核不设上限）'
                    )}
                  </span>
                  <span className="muted">
                    {usage.tokens_budget > 0 ? `${(usageRatio * 100).toFixed(1)}%` : '不限'}
                  </span>
                </div>
                {usage.tokens_budget > 0 ? (
                  <div
                    className={usageRatio >= 1 ? 'progress progress-full' : 'progress'}
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={usage.tokens_budget}
                    aria-valuenow={Math.min(usage.tokens_used, usage.tokens_budget)}
                    aria-label="今日 token 用量"
                  >
                    <span className="progress-fill" style={{ width: `${Math.max(usageRatio * 100, 1)}%` }} />
                  </div>
                ) : null}
              </>
            ) : (
              <p className="hint">
                用量读取失败{usageError ? `：${usageError}` : ''}。
                <button type="button" className="link-button" onClick={onUsageRefresh}>
                  重试
                </button>
              </p>
            )}
          </div>
        ) : null}

        {error ? (
          <p className="form-error" role="alert">
            {error}
          </p>
        ) : null}
      </div>

      <div className="config-side">
        <dl className="triple">
          <div>
            <dt>当前值</dt>
            <dd>{formatConfigValue(item)}</dd>
          </div>
          <div>
            <dt>默认值</dt>
            <dd>{formatDefault(item)}</dd>
          </div>
          <div>
            <dt>来源</dt>
            <dd>{sourceLabel(item.source)}</dd>
          </div>
        </dl>
        <div className="config-side-actions">
          {!readOnly && dirty ? (
            <button
              type="button"
              className="Button Button-sm Button-primary"
              onClick={requestSave}
              disabled={phase === 'saving'}
            >
              {phase === 'saving' ? '保存中…' : '保存'}
            </button>
          ) : null}
          {phase === 'sent' ? <span role="status" className="badge badge-muted">已发送，模块未回执</span> : null}
          {phase === 'stored' ? <span role="status" className="badge badge-warn">内核已保存，未投递。请检查模块连接和授权。</span> : null}
          {phase === 'applied' ? <span className="badge badge-ok">已生效</span> : null}
          {phase === 'restart' ? <span className="badge badge-warn">已保存，重启后生效</span> : null}
        </div>
      </div>

      {danger && !readOnly ? (
        <ConfirmDialog
          title={dangerTitle(danger)}
          confirmLabel={dangerConfirmLabel(danger, pendingValue)}
          danger
          busy={phase === 'saving'}
          onConfirm={() => {
            const value = pendingValue;
            setDanger(null);
            if (value !== null) void save(value, true);
          }}
          onCancel={() => setDanger(null)}
        >
          <p>{dangerBody(danger, pendingValue, usage)}</p>
        </ConfirmDialog>
      ) : null}
    </div>
  );
}

function draftOf(item: ConfigItem): string | boolean {
  if (typeof item.value === 'boolean') return item.value;
  if (item.value === null || item.value === undefined) return '';
  if (typeof item.value === 'object') return JSON.stringify(item.value);
  return String(item.value);
}

function formatDefault(item: ConfigItem): string {
  const value = item.default;
  const meta = metaOf(item.key);
  if (typeof value === 'boolean') return value ? '开' : '关';
  if (typeof value === 'number') {
    return meta.unit ? `${formatNumber(value)} ${meta.unit}` : formatNumber(value);
  }
  if (value === null || value === undefined) return '—';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function putError(cause: unknown): string {
  if (cause instanceof ApiError) {
    if (cause.message.includes('target_ratio must be lower than threshold')) {
      return '压缩目标比例必须低于触发阈值。';
    }
    if (cause.code === 'CONFIRM_REQUIRED') return '这个改动需要二次确认，请重新点保存';
    if (cause.status === 400) return `保存被拒绝：${cause.message}`;
    if (cause.code === 'UNKNOWN_CONFIG_KEY') return 'core 不认识这个键（可能版本不一致）';
    return describeError(cause);
  }
  return describeError(cause);
}

function dangerTitle(kind: DangerKind): string {
  switch (kind) {
    case 'evolve-off':
      return '关闭自进化？';
    case 'budget-zero':
      return '把日预算设为不限？';
    case 'nudge-low':
      return '每 5 轮复盘一次？';
    default:
      return '确认这次修改？';
  }
}

function dangerConfirmLabel(kind: DangerKind, value: number | boolean | null): string {
  switch (kind) {
    case 'evolve-off':
      return '关闭自进化';
    case 'budget-zero':
      return '设为不限';
    case 'nudge-low':
      return `按 ${String(value)} 轮保存`;
    default:
      return '确认';
  }
}

function dangerBody(
  kind: DangerKind,
  value: number | boolean | null,
  usage: ConfigUsage | null,
): string {
  switch (kind) {
    case 'evolve-off':
      return '关闭后不再产生新记忆与新技能提案；已有记忆与技能保留；已排队的复盘不再执行。要恢复需重新打开这个开关。';
    case 'budget-zero':
      return `设为 0 后，内核不再限制每日 token 用量，费用可能增加。模块本地上限仍然有效。今日已用 ${
        usage ? formatNumber(usage.tokens_used) : '未知'
      } token。`;
    case 'nudge-low':
      return `每 ${String(value)} 轮复盘一次是最高频率。相比每 10 轮一次，复盘次数大约翻倍，费用也可能增加。`;
    default:
      return '这项改动会影响成本或行为，确认后立即写入 overrides.json。';
  }
}

/** 设计文档 §7.9 的 10 项策略键（用来提示 core 还缺哪几项，不画空控件）。 */
const MISSING_DESIGN_KEYS = [
  'memory.session_inject_char_limit',
  'memory.recall_k_max',
  'memory.recall_token_limit',
  'evolve.flush_min_turns',
  'evolve.session_char_limit',
  'evolve.daily_budget_skills',
  'evolve.session_budget_skills',
  'compaction.threshold',
  'compaction.target_ratio',
  'compaction.protect_last_n',
  'skills.l0_token_budget',
];

async function loadLlmCalls(days: number): Promise<{ rows: AuditRow[]; truncated: boolean }> {
  const from = Math.floor(Date.now() / 1000) - days * 86_400;
  const rows: AuditRow[] = [];
  let cursor: string | null = null;
  let pages = 0;
  let truncated = false;
  do {
    const params = new URLSearchParams({ kind: 'llm.call', from: String(from), limit: '500' });
    if (cursor) params.set('cursor', cursor);
    const page = await api<AuditListResponse>(`/admin/api/audit?${params.toString()}`);
    rows.push(...page.items);
    cursor = page.next_cursor;
    pages += 1;
    if (pages >= AUDIT_PAGE_CAP && cursor) {
      truncated = true;
      break;
    }
  } while (cursor);
  return { rows, truncated };
}
