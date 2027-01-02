import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, api } from '../app/api';
import { absoluteTime, relativeTime, shortId } from '../app/format';
import {
  canArchive,
  canPromote,
  canRestore,
  describeMemoryError,
  layerLabel,
  memoryPath,
  memoryStatusMeta,
} from '../app/memory';
import type { MemoryAction } from '../app/memory';
import type { MemoryItem } from '../app/types';
import { memoryVersions, VERSION_PAGE } from '../app/memoryVersions';

export interface MemoryDrawerProps {
  id: string;
  /** 列表刷新后递增，让抽屉重新读一次详情（状态可能刚变）。 */
  refreshKey: number;
  readOnly: boolean;
  /** 页面上的确认框打开时，Esc 交给确认框处理。 */
  dialogOpen: boolean;
  onClose: () => void;
  /** 打开链上的另一条（换抽屉内容，不新开一层）。 */
  onSelect: (id: string) => void;
  onAction: (item: MemoryItem, action: MemoryAction) => void;
}

export function MemoryDrawer({
  id,
  refreshKey,
  readOnly,
  dialogOpen,
  onClose,
  onSelect,
  onAction,
}: MemoryDrawerProps): ReactElement {
  const [loaded, setDetail] = useState<MemoryItem | null>(null);
  const detail = loaded?.id === id ? loaded : null;
  const [visible, setVisible] = useState(VERSION_PAGE);
  const [history, setHistory] = useState<string[]>([]);
  const [retry, setRetry] = useState(0);
  const bodyRef = useRef<HTMLDivElement>(null);
  const versions = detail ? memoryVersions(detail) : [];
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [missing, setMissing] = useState(false);
  const panelRef = useRef<HTMLElement>(null);

  const loadDetail = useCallback(
    async (signal?: AbortSignal): Promise<void> => {
      setLoading(true);
      setLoadError('');
      try {
        const item = await api<MemoryItem>(memoryPath(id), { signal });
        if (signal?.aborted) return;
        if (item.id !== id) throw new Error('记忆详情与请求不符');
        setDetail(item);
        setMissing(false);
      } catch (cause) {
        if (signal?.aborted) return;
        setDetail(null);
        setMissing(cause instanceof ApiError && cause.status === 404);
        setLoadError(describeMemoryError(cause));
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [id],
  );

  useEffect(() => {
    const controller = new AbortController();
    setDetail(null);
    setVisible(VERSION_PAGE);
    if (bodyRef.current) bodyRef.current.scrollTop = 0;
    void loadDetail(controller.signal);
    return () => controller.abort();
  }, [loadDetail, refreshKey, retry]);

  // 抽屉是模态的：锁住背后的滚动，打开时把焦点移进来。
  useEffect(() => {
    panelRef.current?.focus();
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = previous;
    };
  }, []);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape' && !dialogOpen) onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [dialogOpen, onClose]);

  const status = detail ? memoryStatusMeta(detail.status) : null;

  return (
    <div
      className="drawer-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <aside
        className="drawer"
        role="dialog"
        aria-modal="true"
        aria-labelledby="memory-drawer-title"
        tabIndex={-1}
        ref={panelRef}
      >
        <header className="drawer-head">
          <div className="drawer-title">
            <h2 id="memory-drawer-title">记忆详情</h2>
            <div className="drawer-badges">
              <code className="memory-id">{shortId(id)}</code>
              {detail ? (
                <>
                  <span className={status?.className ?? 'badge badge-muted'} title={status?.hint}>
                    {status?.label ?? detail.status}
                  </span>
                  <span className="badge badge-muted">{layerLabel(detail.layer)}层</span>
                  <span className="badge badge-info">{detail.namespace}</span>
                </>
              ) : null}
            </div>
          </div>
          <button type="button" className="Button Button-ghost Button-sm" onClick={onClose}>
            关闭
          </button>
        </header>

        <div className="drawer-body" ref={bodyRef}>
          {history.length > 0 ? (
            <button type="button" className="link-button" onClick={() => {
              onSelect(history[history.length - 1]!);
              setHistory((current) => current.slice(0, -1));
            }}>
              ← 返回上一条记忆
            </button>
          ) : null}
          {loading && !detail ? <p className="muted">正在读取条目…</p> : null}

          {loadError ? (
            <div className="alert" role="alert">
              <span>
                {missing ? '条目已不存在：' : '读取记忆详情失败：'}
                {loadError}
              </span>
              <button type="button" className="Button Button-sm" onClick={() => setRetry((value) => value + 1)}>
                重试
              </button>
            </div>
          ) : null}

          {detail ? (
            <>
              <section className="skill-section" aria-labelledby="memory-text-title">
                <div className="skill-section-head">
                  <h3 id="memory-text-title">正文</h3>
                  <span className="muted">
                    {detail.text && detail.text.length > 0 ? `${detail.text.length} 字符` : '无正文'}
                  </span>
                </div>
                <p className="memory-full-text">
                  {detail.text && detail.text.length > 0 ? detail.text : '（这条记忆没有正文）'}
                </p>
                <p className="hint">
                  记忆正文由模型从对话中抽取，按纯文本显示；管理面不提供编辑，也不回传原始对话。
                </p>
              </section>

              <section className="skill-section" aria-labelledby="memory-meta-title">
                <h3 id="memory-meta-title">元信息</h3>
                <dl className="meta-grid">
                  <div>
                    <dt>层</dt>
                    <dd>{layerLabel(detail.layer)}</dd>
                  </div>
                  <div>
                    <dt>命名空间</dt>
                    <dd>
                      <code>{detail.namespace}</code>
                    </dd>
                  </div>
                  <div>
                    <dt>状态</dt>
                    <dd>{status?.label ?? detail.status}</dd>
                  </div>
                  <div>
                    <dt>创建时间</dt>
                    <dd title={absoluteTime(detail.created_at)}>
                      {relativeTime(detail.created_at)} · {absoluteTime(detail.created_at)}
                    </dd>
                  </div>
                  <div>
                    <dt>过期时间</dt>
                    <dd>
                      {typeof detail.expires_at === 'number'
                        ? `${absoluteTime(detail.expires_at)}（${relativeTime(detail.expires_at)}）`
                        : '不过期'}
                    </dd>
                  </div>
                  <div>
                    <dt>命中次数</dt>
                    <dd>{typeof detail.hit_count === 'number' ? detail.hit_count : '—'}</dd>
                  </div>
                  <div>
                    <dt>会话</dt>
                    <dd>{detail.session_id ? <code>{shortId(detail.session_id)}</code> : '—'}</dd>
                  </div>
                  <div>
                    <dt>轮次</dt>
                    <dd>{detail.turn_id ? <code>{shortId(detail.turn_id)}</code> : '—'}</dd>
                  </div>
                </dl>
              </section>

              <section className="skill-section" aria-labelledby="memory-chain-title">
                <div className="skill-section-head">
                  <h3 id="memory-chain-title">相关版本</h3>
                  <span className="muted">{versions.length} 条</span>
                </div>
                {versions.length === 0 ? (
                  <p className="muted">没有可显示的关联版本。</p>
                ) : (
                  <ol className="memory-chain">
                    {versions.slice(0, visible).map((entry) => (
                      <li key={entry.id} className="memory-chain-item">
                        <button
                          type="button"
                          className="link-button"
                          title={entry.id}
                          onClick={() => {
                            setHistory((items) => [...items.slice(-19), id]);
                            onSelect(entry.id);
                          }}
                        >
                          {entry.direct ? '直接前任' : '关联条目'} · <code>{entry.id.slice(0, 6)}…{entry.id.slice(-6)}</code>
                        </button>
                        <span className="muted">
                          {entry.status ? memoryStatusMeta(entry.status).label : '仅有条目编号'}
                          {entry.createdAt ? ' · ' + absoluteTime(entry.createdAt) : ''}
                        </span>
                      </li>
                    ))}
                  </ol>
                )}
                {visible < versions.length ? (
                  <button type="button" className="Button Button-ghost Button-sm"
                    onClick={() => setVisible((count) => count + VERSION_PAGE)}>
                    显示更多版本（还有 {versions.length - visible} 条）
                  </button>
                ) : null}
              </section>

              <section className="skill-section" aria-labelledby="memory-actions-title">
                <h3 id="memory-actions-title">操作</h3>
                {readOnly ? (
                  <div className="notice notice-readonly" role="status">
                    浏览器会话只能查看：晋升 / 归档 / 恢复按钮不渲染。要治理记忆请用 Vade App 打开管理面。
                  </div>
                ) : (
                  <div className="skill-actions">
                    {canPromote(detail.status) ? (
                      <button
                        type="button"
                        className="Button Button-primary Button-sm"
                        onClick={() => onAction(detail, 'promote')}
                      >
                        晋升
                      </button>
                    ) : null}
                    {canArchive(detail.status) ? (
                      <button
                        type="button"
                        className="Button Button-danger-ghost Button-sm"
                        onClick={() => onAction(detail, 'archive')}
                      >
                        归档
                      </button>
                    ) : null}
                    {canRestore(detail.status) ? (
                      <button
                        type="button"
                        className="Button Button-sm"
                        onClick={() => onAction(detail, 'restore')}
                      >
                        恢复
                      </button>
                    ) : null}
                    {!canPromote(detail.status) &&
                    !canArchive(detail.status) &&
                    !canRestore(detail.status) ? (
                      <p className="muted">当前状态没有可用的治理操作。</p>
                    ) : null}
                    <p className="hint">所有治理动作都会写审计；归档理由必填。</p>
                  </div>
                )}
              </section>
            </>
          ) : null}
        </div>
      </aside>
    </div>
  );
}
