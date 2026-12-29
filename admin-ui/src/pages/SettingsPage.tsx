import { useCallback, useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { ApiError, api, describeError } from '../app/api';
import { useAuth } from '../app/auth';
import type { ConfigItem, ConfigListResponse, ConfigUsage } from '../app/types';
import { DevicesCard } from './settings/DevicesCard';
import { InvitationsCard } from './settings/InvitationsCard';
import { PolicyCard } from './settings/PolicyCard';
import { ReadOnlyCard } from './settings/ReadOnlyCard';

/**
 * `/settings`：改密码、设备、登出全部、记忆与进化策略、只读生效配置。
 *
 * 浏览器形态不渲染任何写控件（`readOnly` 由宿主注入的 mode 决定）；服务端也会对
 * 写请求回 403 READ_ONLY_SESSION —— 页面少画按钮只是不给人「点了 403」的界面。
 */
export function SettingsPage(): ReactElement {
  const { readOnly, fp8 } = useAuth();
  const [items, setItems] = useState<ConfigItem[] | null>(null);
  const [configError, setConfigError] = useState('');
  const [unsupported, setUnsupported] = useState(false);
  const [usage, setUsage] = useState<ConfigUsage | null>(null);
  const [usageError, setUsageError] = useState('');

  const requestId = useRef(0);
  const loadConfig = useCallback(async (): Promise<ConfigItem[] | null> => {
    const id = ++requestId.current;
    try {
      const result = await api<ConfigListResponse>('/admin/api/config');
      if (id !== requestId.current) return null;
      if (!Array.isArray(result?.items)) throw new Error('内核没有返回有效的配置列表。');
      setItems(result.items);
      setConfigError('');
      setUnsupported(false);
      return result.items;
    } catch (cause) {
      if (id !== requestId.current) return null;
      if (cause instanceof ApiError && cause.status === 501) {
        setUnsupported(true);
        setItems(null);
        return null;
      }
      setConfigError(describeError(cause));
      return null;
    }
  }, []);

  const loadUsage = useCallback(async (): Promise<void> => {
    try {
      const result = await api<ConfigUsage>('/admin/api/config/usage');
      setUsage(result);
      setUsageError('');
    } catch (cause) {
      setUsage(null);
      setUsageError(describeError(cause));
    }
  }, []);

  useEffect(() => {
    void loadConfig();
    void loadUsage();
  }, [loadConfig, loadUsage]);

  const onSaved = useCallback(async (): Promise<void> => {
    // 只重新拉数据，不 reload 页面：其它行未保存的草稿留在各自的 state 里。
    await loadConfig();
    await loadUsage();
  }, [loadConfig, loadUsage]);

  return (
    <section className="page" aria-labelledby="settings-title">
      <header className="page-head">
        <div>
          <h1 id="settings-title">设置</h1>
          <p className="muted">
            登录与设备、默认模型、记忆与进化策略、生效配置
            {readOnly ? ' · 当前会话只读' : ''}
          </p>
        </div>
        <span className={readOnly ? 'pill pill-readonly' : 'pill pill-full'}>
          {readOnly ? '只读' : '可写'}
        </span>
      </header>

      <section className="card" aria-labelledby="settings-native-account">
        <header className="card-head">
          <h2 id="settings-native-account">管理登录</h2>
        </header>
        <p className="notice">
          请在 Vade 原生管理界面更改管理员密码、登出全部设备或添加设备。本页不收集密码，也不执行这些操作。
        </p>
      </section>

      {!readOnly ? <InvitationsCard /> : null}

      <DevicesCard readOnly={readOnly} />

      {configError ? (
        <div className="alert" role="alert">
          <span>读取配置失败：{configError}</span>
          <button type="button" className="Button Button-sm" onClick={() => void loadConfig()}>
            重试
          </button>
        </div>
      ) : null}

      {unsupported ? (
        <div className="empty empty-left">
          <h2>本构建没有配置接口</h2>
          <p>
            core 对 <code>GET /admin/api/config</code> 回了 <code>501 UNSUPPORTED</code>：这个构建没装配
            管理面配置。策略与只读配置两块不渲染，避免画一堆改不动的控件。
          </p>
        </div>
      ) : null}

      {items ? (
        <>
          <PolicyCard
            items={items}
            readOnly={readOnly}
            usage={usage}
            usageError={usageError}
            onSaved={onSaved}
            reloadConfig={loadConfig}
            onUsageRefresh={() => void loadUsage()}
            fp8={readOnly ? fp8 : null}
          />
          <ReadOnlyCard items={items} />
        </>
      ) : null}

      {!items && !configError && !unsupported ? <p className="muted">正在读取配置…</p> : null}
    </section>
  );
}
