import { useEffect, useState } from 'react';
import type { ReactElement } from 'react';
import { api, ApiError } from '../app/api';
import { documentMode } from '../app/host';
import { readLocalModules } from '../app/localModules';
import type { LocalModule } from '../app/localModules';

export function LocalModulesPanel(): ReactElement {
  const [rows, setRows] = useState<LocalModule[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [revision, refresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number | undefined;
    let budget = 48;
    const load = async (): Promise<void> => {
      window.clearTimeout(timer);
      setLoading(true);
      setError('');
      try {
        const data = await api<unknown>('/admin/api/local-modules', { signal });
        if (signal.aborted) return;
        const catalog = readLocalModules(data, documentMode === 'webview');
        if (catalog === null) throw new Error();
        setRows(catalog);
        if (catalog.some(row => row.installing) && budget-- > 0) {
          timer = window.setTimeout(() => void load(), 2500);
        }
      } catch (cause) {
        if (signal.aborted) return;
        setRows([]);
        setError(cause instanceof ApiError && [404, 501].includes(cause.status)
          ? '此 Core 不支持本机模块清单。' : '无法核对本机模块，请检查管理登录与连接。');
      } finally {
        if (!signal.aborted) setLoading(false);
      }
    };
    void load();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [revision]);

  return (
    <section className="local-modules" aria-label="Core 本机模块">
      <h2>本机模块</h2>
      <p className="muted">此处仅显示安装与连接状态。安装模块请在已绑定的手机或桌面客户端中打开「安装模块与查看状态」。</p>
      <div className="node-actions">
        <button className="Button Button-ghost" type="button" disabled={loading}
          onClick={() => refresh(previous => previous + 1)}>{loading ? '核对中…' : '刷新模块状态'}</button>
      </div>
      {error ? <p role="alert">{error}</p> : null}
      {!error && !loading && !rows.length ? <p>这台 Core 尚未配置可信的本机模块包。</p> : null}
      <div className="node-list" aria-live="polite">
        {rows.map(row => (
          <article className="node-card" key={row.id}>
            <header className="page-head">
              <span className="node-module">{row.id}</span>
              <span className={`badge badge-${row.tone}`}>{row.label}</span>
            </header>
            <dl className="node-meta">
              <div><dt>版本</dt><dd>{row.version}</dd></div>
              <div><dt>来源</dt><dd>{row.source}</dd></div>
              <div className="node-meta-wide"><dt>清单 SHA-256</dt><dd>{row.digest}</dd></div>
            </dl>
          </article>
        ))}
      </div>
    </section>
  );
}
