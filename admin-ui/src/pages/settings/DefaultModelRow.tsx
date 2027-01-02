import { useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, api, describeError } from '../../app/api';
import { ConfirmDialog } from '../../app/ConfirmDialog';
import {
  defaultModelChoices, defaultModelWrite, formatConfigValue, metaOf, sourceLabel,
} from '../../app/configMeta';
import type { ModelDraft } from '../../app/configMeta';
import { formatFingerprint } from '../../app/format';
import type { ConfigItem, ConfigPutResponse } from '../../app/types';

interface Props {
  item: ConfigItem;
  readOnly: boolean;
  fp8: string | null;
  reload: () => Promise<ConfigItem[] | null>;
}

export function DefaultModelRow({ item, readOnly, fp8, reload }: Props): ReactElement {
  const [draft, setDraft] = useState<ModelDraft | null>(null);
  const [confirm, setConfirm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState<{ etag?: string; message: string } | null>(null);
  const choices = defaultModelChoices(item, readOnly);
  const meta = metaOf(item.key);
  const current = formatConfigValue(item);
  const unavailable = Array.isArray(item.values) && typeof item.value === 'string'
    && item.value !== '' && !item.values.includes(item.value);
  const request = defaultModelWrite(item, draft, readOnly);
  const stale = draft !== null && request === null;
  const locked = busy || stale || error !== '';
  const label = (value: string): string => formatConfigValue({ ...item, value });

  async function refresh(): Promise<void> {
    setBusy(true);
    setReceipt(null);
    setConfirm(false);
    try {
      const rows = await reload();
      if (!rows) {
        setError('刷新失败，请检查连接后重试。');
        return;
      }
      setDraft(null);
      setError('');
    } finally {
      setBusy(false);
    }
  }

  async function save(): Promise<void> {
    if (!request || locked) return;
    setConfirm(false);
    setBusy(true);
    setReceipt(null);
    try {
      const result = await api<ConfigPutResponse>('/admin/api/config', request);
      const matches = (await reload())?.filter((row) => row.key === item.key);
      if (matches?.length !== 1 || matches[0].value !== request.body.value) {
        setError('未能核对保存结果。请刷新并检查当前值，不会自动重试。');
        return;
      }
      setDraft(null);
      setReceipt({
        etag: matches[0].etag,
        message: result?.error ? '请核对运行时状态' :
          result?.needs_restart === true ? '已保存，重启后生效' :
          result?.applied === true && result.needs_restart === false ? '已生效' :
          '已保存，运行时状态待核对',
      });
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        setError('其他管理员已修改默认模型。请刷新，核对后重新选择。');
      } else if (cause instanceof ApiError && cause.status === 400) {
        setError('该模型已不可用或配置无效。请刷新后重新选择。');
      } else {
        setError(describeError(cause) + '。请刷新并核对当前值。');
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="config-group model-choice">
      <h3 className="config-group-title">模型</h3>
      <div className="config-row">
        <div className="config-main">
          <div className="config-label">
            <span className="config-name">{meta.label}</span>
            <code className="config-key">{item.key}</code>
          </div>
          <p className="hint">{meta.hint}</p>
          {choices ? (
            <select
              className="input input-inline"
              aria-label={meta.label}
              value={stale ? String(item.value) : draft?.value ?? String(item.value)}
              disabled={locked}
              onChange={(event) => {
                const value = event.target.value;
                setReceipt(null);
                setDraft(value === item.value ? null : { value, etag: item.etag! });
              }}
            >
              {unavailable ? <option value={String(item.value)} disabled>{current}（不可用）</option> : null}
              {choices.map((id) => <option key={id} value={id}>{label(id)}</option>)}
            </select>
          ) : !readOnly ? (
            <p className="hint">
              {item.source === 'env' || item.source === 'cli'
                ? '此项由' + sourceLabel(item.source) + '指定，不能在这里修改。'
                : '当前未获写入权限或内核未提供安全的更新条件，此项只读。'}
            </p>
          ) : null}
          {unavailable ? <p className="hint">保存的模型当前不可用，实际选择取决于内核的回退设置。</p> : null}
          {error || (stale && !busy) ? (
            <p className="form-error" role="alert">{error || '配置或可用模型已变化，请刷新后重新选择。'}</p>
          ) : null}
        </div>
        <div className="config-side">
          <dl className="triple">
            <div><dt>当前设置</dt><dd>{current}</dd></div>
            <div><dt>来源</dt><dd>{sourceLabel(item.source)}</dd></div>
          </dl>
          <div className="config-side-actions">
            {request && !locked ? (
              <button type="button" className="Button Button-sm Button-primary" onClick={() => setConfirm(true)}>
                更改默认模型
              </button>
            ) : null}
            <button type="button" className="Button Button-sm" disabled={busy} onClick={() => void refresh()}>
              {busy ? '核对中…' : '刷新配置'}
            </button>
            {receipt && receipt.etag === item.etag ? <span role="status">{receipt.message}</span> : null}
          </div>
        </div>
      </div>
      {confirm && request && !locked ? (
        <ConfirmDialog
          title="更改全局默认模型？" confirmLabel="确认更改"
          onConfirm={() => void save()} onCancel={() => setConfirm(false)}
        >
          {fp8 ? <p>内核指纹：<code>{formatFingerprint(fp8)}</code></p> : null}
          <p>从「{current}」改为「{label(request.body.value)}」。</p>
          <p>{meta.hint}</p>
        </ConfirmDialog>
      ) : null}
    </div>
  );
}
