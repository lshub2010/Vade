import { Icon } from './Icon';
import { Brand } from './Brand';
import type { ReactElement, ReactNode } from 'react';
import { useAuth } from './auth';
import { formatFingerprint } from './format';
import { navigate } from './router';

const NAV = [
  { path: '/nodes', label: '节点' },
  { path: '/topology', label: '拓扑' },
  { path: '/skills', label: '技能' },
  { path: '/memory', label: '记忆' },
  { path: '/audit', label: '审计' },
  { path: '/settings', label: '设置' },
] as const;

export function Link({
  to,
  children,
  className,
  current,
}: {
  to: string;
  children: ReactNode;
  className?: string;
  current?: boolean;
}): ReactElement {
  return (
    <a
      href={`#${to}`}
      className={className}
      aria-current={current ? 'page' : undefined}
      onClick={(event) => {
        // 让 hashchange 统一驱动路由；阻止默认跳转避免把当前滚动位置丢掉两次。
        event.preventDefault();
        navigate(to);
      }}
    >
      {children}
    </a>
  );
}

export function Shell({ path, children }: { path: string; children: ReactNode }): ReactElement {
  const { mode, fp8, readOnly, logout } = useAuth();

  return (
    <div className="shell">
      <header className="shell-header">
        <Brand />

        <nav className="shell-nav" aria-label="主导航">
          {NAV.map((item) => (
            <Link
              key={item.path}
              to={item.path}
              className="nav-link"
              current={path === item.path}
            >
              {item.label}
            </Link>
          ))}
        </nav>

        <div className="shell-meta">
          <span className={readOnly ? 'pill pill-readonly' : 'pill pill-full'}>
            <Icon name="shield" />
            {readOnly ? '浏览器 · 只读' : 'App · 可写'}
          </span>
          <span className="fp8-inline" title="core 身份指纹（SHA-256(core_identity_pub)[:16]）">
            fp8 <code>{formatFingerprint(fp8)}</code>
          </span>
          <button type="button" className="Button Button-ghost Button-sm" onClick={() => void logout()}>
            <Icon name="signOut" />退出
          </button>
        </div>
      </header>

      {readOnly ? (
        <div className="readonly-banner" role="status">
          浏览器仅供查看。管理节点或修改配置，请在 Vade App 中打开管理面。
        </div>
      ) : null}

      <main className="shell-main" id="main">
        {children}
      </main>

      <footer className="shell-footer">
        <span>
          Vade 管理面 · <code>{mode}</code>
        </span>
        <span>凭据仅通过 TLS 保护，管理面不提供端到端加密。</span>
      </footer>
    </div>
  );
}
