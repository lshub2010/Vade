import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { ReactElement, ReactNode } from 'react';
import { api, getAccessToken, onUnauthorized, setAccessToken, setCsrfToken } from './api';
import { hostMode, readHost } from './host';
import type { HostMode } from './host';
import type {
  HealthResponse,
  LoginChallenge,
  LoginResponse,
  NodeListResponse,
  OkResponse,
} from './types';

export type AuthPhase = 'checking' | 'anon' | 'authed';

export interface AuthApi {
  phase: AuthPhase;
  mode: HostMode;
  /** core 身份指纹；拿不到就是 null，页面如实显示「未提供」，不编一个。 */
  fp8: string | null;
  deviceLabel: string | null;
  /** 浏览器 = 只读。写控件一律不渲染。 */
  readOnly: boolean;
  loginWithPassword: (password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthApi | null>(null);

export function AuthProvider({ children }: { children: ReactNode }): ReactElement {
  const [phase, setPhase] = useState<AuthPhase>('checking');
  const [fp8, setFp8] = useState<string | null>(null);
  const [mode] = useState<HostMode>(() => hostMode());
  const [deviceLabel] = useState<string | null>(() => readHost().deviceLabel ?? null);

  // 身份指纹：宿主注入优先；否则问 /admin/api/health（契约目前不含 fp8，没有就显示「未提供」）。
  useEffect(() => {
    const injected = readHost().fp8;
    if (hostMode() === 'webview' && !injected) return;
    if (injected) {
      setFp8(injected);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const health = await api<HealthResponse>('/admin/api/health', {
          anonymous: true,
          quietAuthFailure: true,
        });
        if (!cancelled && typeof health.fp8 === 'string' && health.fp8.length > 0) {
          setFp8(health.fp8);
        }
      } catch {
        // 拿不到指纹不是致命错误：页面会显示「未提供」，并保留核对提示。
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // 冷启动：webview 用原生注入的会话；browser 用 cookie 探测（只发一个 GET）。
  useEffect(() => {
    const host = hostMode();
    if (host === 'webview') {
      setPhase(getAccessToken() ? 'authed' : 'anon');
      return;
    }

    let cancelled = false;
    void (async () => {
      try {
        await api<NodeListResponse>('/admin/api/nodes', {
          anonymous: true,
          quietAuthFailure: true,
        });
        if (!cancelled) setPhase(current => current === 'checking' ? 'authed' : current);
      } catch {
        if (!cancelled) setPhase(current => current === 'checking' ? 'anon' : current);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // 任意业务请求 401 → 清 token 回登录页（登录页自己的 401 已 quiet）。
  useEffect(
    () =>
      onUnauthorized(() => setPhase('anon')),
    [],
  );

  const loginWithPassword = useCallback(async (password: string): Promise<void> => {
    if (hostMode() !== 'browser') throw new Error('请在原生界面登录。');
    const challenge = await api<LoginChallenge>('/admin/api/login/challenge', {
      method: 'POST',
      body: {},
      anonymous: true,
      quietAuthFailure: true,
    });
    const result = await api<LoginResponse>('/admin/api/login', {
      method: 'POST',
      body: { challenge_id: challenge.challenge_id, password },
      anonymous: true,
      quietAuthFailure: true,
    });
    if (result?.mode !== 'browser' || 'access_token' in result || 'refresh_token' in result ||
        typeof result.csrf_token !== 'string' || !result.csrf_token) {
      throw new Error('浏览器登录响应不符合只读会话契约。');
    }
    setCsrfToken(result.csrf_token);
    setPhase('authed');
  }, []);

  const logout = useCallback(async (): Promise<void> => {
    try {
      await api<OkResponse>('/admin/api/logout', { method: 'POST', quietAuthFailure: true });
    } catch {
      // 登出失败也要清本地状态：token 只在内存里，清掉就是登出。
    }
    setAccessToken(null);
    setPhase('anon');
  }, []);

  const value = useMemo<AuthApi>(
    () => ({
      phase,
      mode,
      fp8,
      deviceLabel,
      readOnly: mode === 'browser',
      loginWithPassword,
      logout,
    }),
    [phase, mode, fp8, deviceLabel, loginWithPassword, logout],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthApi {
  const value = useContext(AuthContext);
  if (!value) throw new Error('useAuth must be used inside <AuthProvider>');
  return value;
}
