import { useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { api, describeError } from '../../app/api';
import { ConfirmDialog } from '../../app/ConfirmDialog';
import type { NodeView } from '../../app/types';
import { controlRequest, raises, validPreview, validReceipt } from './governance';
import type { Intent, Mode, Preview, Risk } from './governance';

const modes: Record<Mode, string> = { exclusive: '单实例', pooled: '实例池', mirrored: '广播' };
const levels: Record<Risk, string> = { low: '低', medium: '中', high: '高' };
const names = {
  enable: '启用', disable: '停用', disconnect: '断开连接', revoke: '吊销配对',
  mode: '调整实例准入', raise: '上调风险',
};

interface Props {
  node: NodeView;
  enabled?: boolean;
  onClose(): void;
  onEnabledChange(id: string, enabled: boolean): void;
  onNotice(tone: 'ok' | 'error', text: string): void;
  onRefreshNode(id: string): Promise<void>;
}

function Affected({ draft, action }: { draft: Preview; action: Intent }): ReactElement {
  const shared = action.kind === 'revoke';
  const group = action.kind === 'raise' || action.kind === 'mode';
  const bindings = shared ? draft.revocation.node_ids : group ? draft.module_node_ids : [draft.id];
  const tools = shared ? draft.revocation.tool_names : draft.impact.tool_names;
  const count = draft.impact.sessions_affected;
  return (
    <div className="topo-review">
      {action.kind === 'disable' && <p>停止路由并排空连接，重启内核后仍保持停用。此操作不会解绑。</p>}
      {action.kind === 'enable' && <p>允许重新接入，不启动进程。只有模块重新注册后才可使用工具。</p>}
      {action.kind === 'disconnect' && <p>仅断开当前连接，模块仍可使用原密钥重新连接。</p>}
      {shared && <p><strong>将解除这把密钥下的全部绑定，关闭关联连接。以后必须重新配对。</strong></p>}
      {action.kind === 'mode' && <p>本次运行将准入调整为「{modes[action.mode]}」。不改变已在途的调用或广播角色。</p>}
      {action.kind === 'raise' && <p>本次运行中，所有实例的 <code>{action.name}</code> 风险下限将上调至「{levels[action.risk]}」。此处不能调低。</p>}
      <p>{shared ? '同一密钥绑定' : group ? '同一模块实例' : '当前实例'} · {bindings.length}</p>
      <ul className="topo-impact-tools">{bindings.map(id => <li key={id}><code>{id}</code></li>)}</ul>
      {!group && (
        <>
          <p>已登记工具 · {tools.length}</p>
          {tools.length > 0 && <ul className="topo-impact-tools">
            {tools.map(tool => <li key={tool}><code>{tool}</code></li>)}
          </ul>}
          <p className="muted">{count === null ? '暂无受影响会话统计。' : '可能影响 ' + count + ' 个会话。'}</p>
        </>
      )}
    </div>
  );
}

export function NodeControls({ node, enabled, onClose, onEnabledChange, onNotice, onRefreshNode }: Props) {
  const [draft, setDraft] = useState<Preview | null>(null);
  const [intent, setIntent] = useState<Intent | null>(null);
  const [message, setMessage] = useState('');
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const toolKey = node.tool_names.join(',');
  useEffect(() => {
    const controller = new AbortController();
    setDraft(null);
    setIntent(null);
    setMessage('');
    void api<unknown>('/admin/api/nodes/' + encodeURIComponent(node.id) + '/governance', {
      signal: controller.signal,
    }).then(result => {
      if (controller.signal.aborted) return;
      if (validPreview(result, node.id)) setDraft(result);
      else setMessage('影响范围不完整，请刷新后再操作。');
    }).catch(error => {
      if (!controller.signal.aborted) setMessage(describeError(error));
    });
    return () => controller.abort();
  }, [node.id, node.state, node.version, enabled, toolKey, reload]);

  async function submit(review: Preview, action: Intent) {
    if (inFlight.current) return;
    const request = controlRequest(review, action);
    if (!request) return;
    inFlight.current = true;
    setBusy(true);
    setIntent(null);
    try {
      const result = await api<unknown>(request.path, request.options);
      if (!validReceipt(result, review, action)) {
        onNotice('error', '未收到完整回执，请刷新核对，不要重复提交。');
        return;
      }
      if (action.kind === 'enable' || action.kind === 'disable') {
        onEnabledChange(review.id, action.kind === 'enable');
      }
      const audit = typeof result.audit_id === 'string' && result.audit_id
        ? ' · 审计 ' + result.audit_id : ' · 未取得审计编号';
      const summary = action.kind === 'enable' ? '已允许接入，等待模块注册'
        : action.kind === 'disconnect' ? '已断开，仍允许重连'
        : action.kind === 'revoke' ? '已吊销配对，原密钥已解绑'
        : '已' + names[action.kind];
      onNotice(result.audit_unavailable ? 'error' : 'ok', summary + audit);
      if (action.kind === 'revoke') onClose();
      else void onRefreshNode(review.id).catch(() => onNotice('error', '操作已完成，节点状态待刷新。'));
    } catch (cause) {
      onNotice('error', describeError(cause) + ' 请核对最新状态后再操作。');
    } finally {
      inFlight.current = false;
      setBusy(false);
      setReload(value => value + 1);
    }
  }

  if (!draft) return (
    <div className="topo-controls" role="status">
      {message || '正在获取影响范围…'}
      {message && <button type="button" className="Button Button-sm" onClick={() => setReload(v => v + 1)}>重新获取</button>}
    </div>
  );
  const mode = draft.concurrency;
  return (
    <div className="topo-controls">
      <div className="topo-panel-actions">
        <button type="button" className="Button Button-sm" disabled={busy}
          onClick={() => setIntent({ kind: draft.enabled ? 'disable' : 'enable' })}>
          {draft.enabled ? '停用' : '启用'}
        </button>
        <button type="button" className="Button Button-sm Button-ghost" disabled={busy || !draft.connected}
          onClick={() => setIntent({ kind: 'disconnect' })}>断开</button>
        <button type="button" className="Button Button-sm Button-danger" disabled={busy}
          onClick={() => setIntent({ kind: 'revoke' })}>吊销配对</button>
      </div>
      {mode.declared && mode.effective && (
        <details>
          <summary>实例准入 · {modes[mode.effective]}</summary>
          <p className="muted">模块声明为{modes[mode.declared]}。只调整新实例的准入，不改变正在执行的任务。</p>
          {mode.options.filter(value => value !== mode.effective).map(value => (
            <button key={value} type="button" className="Button Button-sm" disabled={busy}
              onClick={() => setIntent({ kind: 'mode', mode: value })}>
              {value === mode.declared ? '恢复' : '限制为'}{modes[value]}
            </button>
          ))}
        </details>
      )}
      {draft.risks.length > 0 && (
        <details>
          <summary>工具风险 · {draft.risks.length} 项</summary>
          <p className="muted">对同模块的同名工具生效，本次运行只能上调。</p>
          {draft.risks.map(row => (
            <div key={row.name} className="topo-risk">
              <code>{row.name}</code>
              <span>当前{levels[row.effective]} · 声明{levels[row.declared]}</span>
              <div className="topo-panel-actions">
                {raises(row.effective).map(risk => <button type="button" key={risk}
                  className="Button Button-sm" disabled={busy}
                  aria-label={row.name + ' 上调至' + levels[risk] + '风险'}
                  onClick={() => setIntent({ kind: 'raise', name: row.name, risk })}>上调至{levels[risk]}</button>)}
              </div>
            </div>
          ))}
        </details>
      )}
      {intent && !busy && (
        <ConfirmDialog title={names[intent.kind] + '？'} confirmLabel={names[intent.kind]}
          danger={intent.kind === 'disable' || intent.kind === 'revoke'}
          onCancel={() => setIntent(null)} onConfirm={() => void submit(draft, intent)}>
          <Affected draft={draft} action={intent} />
        </ConfirmDialog>
      )}
    </div>
  );
}
