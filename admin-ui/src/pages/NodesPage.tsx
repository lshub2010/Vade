import { RefreshButton } from '../app/RefreshButton';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { api, describeError } from '../app/api';
import { groupKeys, groups, nodeReport, summarizeNodes } from './nodeSummary';
import type { Group } from './nodeSummary';
import { useNodeUpdates } from './useNodeUpdates';
import { Icon } from '../app/Icon';
import { ModuleGlyph } from './ModuleGlyph';
import { LocalModulesPanel } from './LocalModulesPanel';
import { useAuth } from '../app/auth';
import { RegistryToolbar } from '../canvas/RegistryToolbar';
import { registryPage } from '../canvas/state/topologyLimit';
import { NodeControls } from '../canvas/panel/NodeControls';
import { ConfirmDialog } from '../app/ConfirmDialog';
import { absoluteTime, formatRtt, relativeTime } from '../app/format';
import type {
  NodeListResponse,
  NodePatchResponse,
  NodeView,
} from '../app/types';

type ActionKind = 'disable' | 'enable';

interface PendingAction {
  node: NodeView;
  kind: ActionKind;
}

const STATE_LABELS: Record<string, string> = {
  online: '在线',
  degraded: '降级',
  offline: '离线',
  pending: '待接入',
  rejected: '已拒绝',
  unknown: '未知',
};

function stateClass(state: string): string {
  switch (state) {
    case 'online':
      return 'badge badge-ok';
    case 'degraded':
      return 'badge badge-warn';
    case 'offline':
      return 'badge badge-muted';
    case 'pending':
      return 'badge badge-info';
    case 'rejected':
      return 'badge badge-danger';
    default:
      return 'badge badge-muted';
  }
}

function nodeName(node: NodeView): string {
  return node.label && node.label.length > 0 ? node.label : node.module_id;
}

function toolList(node: NodeView): ReactNode {
  if (node.tool_names.length === 0) return <span className="muted">当前无工具</span>;
  return node.tool_names.map((name, index) => (
    <span key={name}>
      <code>{name}</code>
      {index < node.tool_names.length - 1 ? ' / ' : ''}
    </span>
  ));
}

function confirmTitle(kind: ActionKind, node: NodeView): string {
  const name = nodeName(node);
  switch (kind) {
    case 'disable':
      return `停用 ${name}？`;
    case 'enable':
      return `启用 ${name}？`;
  }
}

function ConfirmBody({ kind, node }: { kind: ActionKind; node: NodeView }): ReactElement {
  if (kind === 'disable') {
    return (
      <p>
        停用 <code>{node.id}</code> 将停止路由至此实例；当前登记 {node.tool_count} 个工具（{toolList(node)}）；
        同一模块的其他在线实例仍可能提供这些工具。
      </p>
    );
  }
  return <p>允许 <code>{node.id}</code> 重新接入。此操作不会启动进程，模块重新注册后工具才会恢复。</p>;
}

export function NodesPage(): ReactElement {
  const { readOnly } = useAuth();
  const [nodes, setNodes] = useState<NodeView[]>([]);
  const [filter, setFilter] = useState('');
  const [listView, setListView] = useState(false);
  const [showLocal, setShowLocal] = useState(false);
  const [index, setIndex] = useState(0);
  const [group, setGroup] = useState<Group>('all');
  const [updated, setUpdated] = useState<number | null>(null);
  const [paused, setPaused] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [actionError, setActionError] = useState('');
  const [flash, setFlash] = useState('');
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const [disabled, setDisabled] = useState<ReadonlySet<string>>(new Set());
  const [controlId, setControlId] = useState<string | null>(null);
  const [version, setVersion] = useState<0 | 1 | 2>(0);
  const issued = useRef(0);
  const [pending, setPending] = useState<PendingAction | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [now, setNow] = useState<number>(() => Date.now());

  const snapshot = useMemo(() => summarizeNodes(nodes, disabled), [nodes, disabled]);
  const visible = useMemo(() => registryPage(snapshot.buckets[group], filter, index),
    [snapshot, group, filter, index]);

  const download = () => {
    if (!updated || !readOnly) return;
    const url = URL.createObjectURL(new Blob([nodeReport(snapshot, updated)], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = 'vade-nodes-' + updated + '.json';
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const load = useCallback(async (signal?: AbortSignal): Promise<void> => {
    const generation = ++issued.current;
    if (!signal) setLoading(true);
    try {
      const data = await api<NodeListResponse>('/admin/api/nodes?governance_v1=1&governance_v2=1', { signal });
      if (signal?.aborted || generation !== issued.current) return;
      if (!Array.isArray(data.items)) throw new Error('节点响应不完整，请重新核对。');
      setUpdated(Date.now());
      setNodes(data.items);
      const known = Array.isArray(data.disabled_ids) && data.disabled_ids.every(id => typeof id === 'string');
      setDisabled(new Set(known ? data.disabled_ids : []));
      // Never downgrade a preview-aware peer to unconditional mutations on an
      // incomplete response. A failed preview always stays a failed preview.
      setVersion(previous => previous === 2 || data.governance_v2 === true ? 2 : known ? 1 : 0);
      setLoadError('');
    } catch (cause) {
      if (signal?.aborted || generation !== issued.current) return;
      setLoadError(describeError(cause));
    } finally {
      if (generation === issued.current) setLoading(false);
    }
  }, []);

  const updates = useNodeUpdates(load, paused || !!controlId || !!pending || !!busyId);

  // 最后心跳是相对时间；页面停留时也要继续走，不然「12 秒前」会停住。
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 15_000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    if (!flash) return;
    const timer = window.setTimeout(() => setFlash(''), 8_000);
    return () => window.clearTimeout(timer);
  }, [flash]);

  const runAction = useCallback(
    async (node: NodeView, kind: ActionKind): Promise<void> => {
      const base = `/admin/api/nodes/${encodeURIComponent(node.id)}`;
      setBusyId(node.id);
      setActionError('');
      try {
        const enabled = kind === 'enable';
        const result = await api<NodePatchResponse>(base, { method: 'PATCH', body: { enabled } });
        if (result.ok !== true || result.id !== node.id) throw new Error('回执不完整，请刷新核对。');
        setFlash(`已${enabled ? '允许重新接入' : '停用'} ${node.id}` +
          (result.audit_id ? `；审计 ${result.audit_id}` : ''));
        await load();
      } catch (cause) {
        setActionError(`${node.module_id}：${describeError(cause)}`);
      } finally {
        setBusyId(null);
      }
    },
    [load],
  );

  const toggleTools = (id: string): void => {
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  return (
    <section className="page nodes-page" aria-labelledby="nodes-title">
      <header className={readOnly ? 'page-summary summary-export' : 'page-summary'}>
        <h1 id="nodes-title">节点管理</h1>
        <div className="nodes-actions">
          {readOnly && (
            <button type="button" className="Button Button-sm Button-ghost" disabled={!updated || !!loadError}
              onClick={download}>导出匿名统计</button>
          )}
          <button type="button" className="Button Button-sm Button-ghost" aria-expanded={showLocal}
            onClick={() => setShowLocal(value => !value)}>
            <Icon name="box" />本机模块
          </button>
          <button type="button" className="Button Button-sm Button-ghost" aria-pressed={paused}
            aria-label="暂停自动更新" title={paused ? '恢复自动更新' : '暂停自动更新'}
            onClick={() => setPaused(value => !value)}>
            <Icon name={paused ? 'play' : 'pause'} />
          </button>
          <RefreshButton loading={loading} onClick={() => void load()} />
        </div>
        <p className="node-sync">
          {updated && <span>在线工具 {snapshot.tools} 项</span>}
          <span>{updates}</span>
          <span>{updated ? new Date(updated).toLocaleTimeString() + ' 更新' : '等待首次同步'}</span>
        </p>
      </header>

      {showLocal && <LocalModulesPanel />}

      <section aria-label="节点概览" className="node-overview">
        <div className="node-metrics" role="group" aria-label="按状态筛选">
          {groupKeys.map(key => (
            <button key={key} type="button" aria-pressed={group === key} data-group={key}
              onClick={() => { setGroup(key); setIndex(0); setControlId(null); }}>
              {groups[key]}
              <strong>{updated ? snapshot.buckets[key].length : '—'}</strong>
            </button>
          ))}
        </div>
        {nodes.length > 0 || filter.length > 0 ? (
          <RegistryToolbar result={visible} filter={filter}
            onFilter={value => { setFilter(value); setIndex(0); setControlId(null); }}
            onPage={next => { setIndex(next); setControlId(null); }}>
            <div className="view-switch" role="group" aria-label="节点布局">
              <button type="button" aria-label="卡片视图" title="卡片视图" aria-pressed={!listView}
                onClick={() => setListView(false)}><Icon name="grid" /></button>
              <button type="button" aria-label="列表视图" title="列表视图" aria-pressed={listView}
                onClick={() => setListView(true)}><Icon name="list" /></button>
            </div>
          </RegistryToolbar>
        ) : null}
      </section>
      {group === 'attention' && <p className="card-sub">包括降级、离线、被拒绝和未知状态，停用或吊销的节点单独统计。</p>}

      {loadError ? (
        <div className="alert" role="alert">
          <span>读取节点失败：{loadError}</span>
          <button type="button" className="Button Button-sm" onClick={() => void load()}>
            重试
          </button>
        </div>
      ) : null}

      {actionError ? (
        <div className="alert" role="alert">
          <span>操作失败：{actionError}</span>
          <button type="button" className="Button Button-sm Button-ghost" onClick={() => setActionError('')}>
            知道了
          </button>
        </div>
      ) : null}

      {loading && nodes.length === 0 ? <p className="muted">正在读取节点…</p> : null}

      {!loading && nodes.length === 0 && !loadError ? (
        <div className="empty">
          <h2>还没有模块接上来</h2>
          <p className="muted">在模块侧用配对码接入后，这里会出现它的状态、地址、版本与工具数。</p>
        </div>
      ) : null}

      {nodes.length > 0 && visible.total === 0 ? <p className="muted">没有匹配的节点。</p> : null}
      <ul className={listView ? 'node-list node-rows' : 'node-list'}>
        {visible.items.map((node) => {
          const isExpanded = expanded.has(node.id);
          const isDisabled = disabled.has(node.id);
          const busy = busyId === node.id;
          const canManage = !readOnly && !node.revoked && node.kind === 'module'
            && node.auth_mode === 'module_key' && node.state !== 'pending' && node.state !== 'rejected';
          const managing = canManage && version === 2 && controlId === node.id;
          return (
            <li key={node.id} className="node-card registry-node">
              <div className="node-head">
                <ModuleGlyph id={node.module_id} />
                <div className="node-title">
                  <h2>{nodeName(node)}</h2>
                  <code className="node-module">
                    {node.module_id} <span aria-hidden="true">/</span> <span className="sr-only">实例</span>{node.instance_id}
                  </code>
                </div>
                <div className="node-badges">
                  {node.revoked ? (
                    <span className="badge badge-danger">已吊销</span>
                  ) : (
                    <span className={stateClass(node.state)}>
                      {STATE_LABELS[node.state] ?? node.state}
                    </span>
                  )}
                  {isDisabled ? <span className="badge badge-muted">已停用</span> : null}
                </div>
              </div>

              <div className="node-endpoint" title="地址">
                <span className="sr-only">地址</span>
                <Icon name="link" /><code>{node.endpoint ?? '—'}</code>
              </div>
              <dl className="node-meta">
                <div>
                  <dt>版本</dt>
                  <dd>{node.version ?? '—'}</dd>
                </div>
                <div>
                  <dt>RTT</dt>
                  <dd>{formatRtt(node.rtt_ms)}</dd>
                </div>
                <div>
                  <dt>最后心跳</dt>
                  <dd title={absoluteTime(node.last_seen)}>{relativeTime(node.last_seen, now)}</dd>
                </div>
              </dl>

              <div className="node-foot">
                {node.tool_names.length > 0 ? (
                  <button type="button" aria-expanded={isExpanded} onClick={() => toggleTools(node.id)}>
                    {node.tool_count} 个工具 <Icon name="down" />
                  </button>
                ) : <span>{node.tool_count} 个工具</span>}
                {canManage && (version === 2 ? (
                  <button className="manage-instance" type="button" aria-expanded={managing}
                    onClick={() => setControlId(value => value === node.id ? null : node.id)}>
                    {managing ? '收起管理' : '管理实例'} <Icon name={managing ? 'down' : 'arrow'} />
                  </button>
                ) : version === 1 ? (
                  <button type="button" disabled={busy}
                    onClick={() => setPending({ node, kind: isDisabled ? 'enable' : 'disable' })}>
                    {isDisabled ? '启用' : '停用'}
                  </button>
                ) : <span>未提供管理状态，请使用兼容版本核对。</span>)}
              </div>

              {isExpanded && node.tool_names.length > 0 ? (
                <ul className="tool-chips" aria-label="工具列表">
                  {node.tool_names.map((name) => (
                    <li key={name}><code>{name}</code></li>
                  ))}
                </ul>
              ) : null}

              {managing && (
                <div className="node-control-slot">
                  <NodeControls node={node} enabled={!isDisabled} onRefreshNode={() => load()}
                    onClose={() => { setControlId(null); void load(); }}
                    onEnabledChange={(id, enabled) => setDisabled(previous => {
                      const next = new Set(previous);
                      if (enabled) next.delete(id); else next.add(id);
                      return next;
                    })}
                    onNotice={(tone, message) => {
                      setFlash(tone === 'ok' ? message : '');
                      setActionError(tone === 'error' ? message : '');
                    }} />
                </div>
              )}
            </li>
          );
        })}
      </ul>

      {pending && version === 1 && !readOnly ? (
        <ConfirmDialog
          title={confirmTitle(pending.kind, pending.node)}
          confirmLabel={pending.kind === 'disable' ? '停用' : '启用'}
          danger={pending.kind === 'disable'}
          onCancel={() => setPending(null)}
          onConfirm={() => {
            const action = pending;
            setPending(null);
            void runAction(action.node, action.kind);
          }}
        >
          <ConfirmBody kind={pending.kind} node={pending.node} />
        </ConfirmDialog>
      ) : null}

      {flash ? (
        <div className="toast" role="status">
          {flash}
        </div>
      ) : null}
    </section>
  );
}
