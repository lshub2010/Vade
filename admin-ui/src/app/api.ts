/**
 * 管理面 API client。
 *
 * - 只认内存里的 access token（App 内 WebView，`Authorization: Bearer`）。
 * - 浏览器只用 `__Host-ac_admin` cookie（`credentials: same-origin` 自动带）。
 * - 401：清内存 token 并通知 AuthProvider 回登录页；登录接口自身不触发全局跳转。
 * - 不缓存：管理面的状态是实时值，`cache: 'no-store'`。
 */

import { documentMode, unsupportedDocument } from './host.ts';
import { injectedSession } from './nativeBridge.ts';

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

// Initialize once per document, not on every React mount. After a 401 or
// logout the same window must never silently re-import its initial bearer.
let accessToken: string | null = null;
//: Double-submit token from the login/refresh response. Not a bearer secret,
//: but losing it on reload made logout-after-refresh fail silently (review P1).
//: sessionStorage is per-tab and cleared when the tab closes.
const CSRF_STORAGE_KEY = "vade.admin.csrf";
let csrfToken: string | null = (() => {
  if (unsupportedDocument || documentMode !== 'browser') return null;
  try {
    return sessionStorage.getItem(CSRF_STORAGE_KEY);
  } catch {
    return null;
  }
})();
{
  const grant = injectedSession();
  if (grant) {
    accessToken = grant.access_token;
    csrfToken = grant.csrf_token ?? null;
  }
}

const unauthorizedListeners = new Set<() => void>();

export function setAccessToken(token: string | null): void {
  if (token !== null && (unsupportedDocument || documentMode !== undefined)) {
    throw new Error('页面不接受动态注入的设备凭据。');
  }
  accessToken = token;
  if (token === null) setCsrfToken(null);
}

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
  if (unsupportedDocument || documentMode !== 'browser') return;
  try {
    if (token) sessionStorage.setItem(CSRF_STORAGE_KEY, token);
    else sessionStorage.removeItem(CSRF_STORAGE_KEY);
  } catch {
    // Storage disabled: memory only, same as before.
  }
}

export function getCsrfToken(): string | null {
  return csrfToken;
}

export function getAccessToken(): string | null {
  return accessToken;
}

export function onUnauthorized(listener: () => void): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

export function invalidateSession(quiet = false): void {
  setAccessToken(null);
  if (quiet) return;
  for (const listener of unauthorizedListeners) listener();
}

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';
  body?: unknown;
  signal?: AbortSignal;
  /** Strong, quoted per-item validator. Never use a wildcard. */
  ifMatch?: string;
  /** 不附带 Bearer（登录 challenge / login / health / 探测 cookie 会话）。 */
  anonymous?: boolean;
  /** 401 时不触发全局登出（登录页自己处理错误）。 */
  quietAuthFailure?: boolean;
}

function errorCodeFrom(payload: unknown): string | null {
  if (payload && typeof payload === 'object' && 'code' in payload) {
    const code = (payload as { code?: unknown }).code;
    if (typeof code === 'string' && code.length > 0) return code;
  }
  return null;
}

function messageFrom(payload: unknown): string | null {
  if (payload && typeof payload === 'object' && 'message' in payload) {
    const message = (payload as { message?: unknown }).message;
    if (typeof message === 'string' && message.length > 0) return message;
  }
  return null;
}

async function readJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (text.length === 0) return null;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

const browserPosts = new Set([
  '/admin/setup', '/admin/setup/unlock', '/admin/api/login', '/admin/api/login/challenge', '/admin/api/logout',
]);

// This is an extra client-side guard, not an authorization decision. Core
// still validates the real session, origin, CSRF and operation independently.
function checkRequest(path: string, method: string, anonymous: boolean): void {
  const route = path.split('?')[0];
  if (unsupportedDocument || !route.startsWith('/admin/') ||
      /[\\#\s]|%2e|%2f|%5c|\/\.{1,2}(?:\/|$)/i.test(route)) {
    throw new Error('管理请求必须使用同源路径。');
  }
  if (route === '/admin/api/logout-all' || route === '/admin/api/password') {
    throw new ApiError(403, 'READ_ONLY_SESSION', '请在 Vade 原生管理界面确认此操作。');
  }
  if (documentMode === 'browser' && method !== 'GET' && !(method === 'POST' && browserPosts.has(route))) {
    throw new ApiError(403, 'READ_ONLY_SESSION', '浏览器会话只读。');
  }
  if (documentMode !== 'webview') return;
  if (!accessToken) throw new ApiError(401, 'AUTH_FAILED', '请在原生界面重新登录。');
  if (anonymous && route === '/admin/api/health' && method === 'GET') return;
  const permitted =
    (method === 'GET' && path === '/admin/api/local-modules') ||
    (method === 'GET' && path === '/admin/api/invites') ||
    (method === 'GET' && /^\/admin\/api\/(?:health|devices|config|audit|memory|skills|layout|nodes)(?:\/|$)/.test(route)) ||
    (method === 'PUT' && route === '/admin/api/config') ||
    (method === 'PATCH' && /^\/admin\/api\/(?:layout|nodes\/[^/]+)$/.test(route)) ||
    (method === 'POST' && /^\/admin\/api\/(?:logout|invites|layout\/auto|devices\/[^/]+\/revoke|nodes\/[^/]+\/(?:disconnect|revoke)|memory\/[^/]+\/(?:promote|archive|restore))$/.test(route)) ||
    (method === 'DELETE' && /^\/admin\/api\/invites\/[^/]+$/.test(route));
  if (anonymous || !permitted) {
    throw new Error('请在原生界面完成身份验证或审批。');
  }
}

export async function api<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET';
  checkRequest(path, method, options.anonymous === true);
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (options.body !== undefined) headers['Content-Type'] = 'application/json';
  if (options.ifMatch !== undefined) {
    const config = method === 'PUT' && /^"[!#-~]{1,256}"$/.test(options.ifMatch);
    const node = /^"node-v1-[0-9a-f]{32}"$/.test(options.ifMatch) && (
      (method === 'PATCH' && /^\/admin\/api\/nodes\/[a-z0-9_.-]+%23[a-z0-9-]+$/.test(path)) ||
      (method === 'POST' && /^\/admin\/api\/nodes\/[a-z0-9_.-]+%23[a-z0-9-]+\/(disconnect|revoke)$/.test(path))
    );
    if (!config && !node) throw new Error('更新条件无效，请刷新后核对。');
    headers['If-Match'] = options.ifMatch;
  }
  if (!options.anonymous && accessToken) headers.Authorization = `Bearer ${accessToken}`;
  if (!options.anonymous && csrfToken && method !== 'GET') headers['X-CSRF-Token'] = csrfToken;

  const sessionCsrf = csrfToken;
  const response = await fetch(path, {
    method,
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    mode: 'same-origin',
    credentials: documentMode === 'webview' || accessToken ? 'omit' : 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    signal: options.signal,
  });

  const payload = await readJson(response);

  if (response.status === 401) {
    // An old startup probe may finish after a fresh browser login.
    if (sessionCsrf === csrfToken && !options.signal?.aborted) {
      invalidateSession(options.quietAuthFailure && documentMode !== 'webview');
    }
    throw new ApiError(401, errorCodeFrom(payload) ?? 'AUTH_FAILED', 'AUTH_FAILED');
  }

  if (!response.ok) {
    const code = errorCodeFrom(payload) ?? `HTTP_${response.status}`;
    const message = messageFrom(payload) ?? `请求失败（HTTP ${response.status}）`;
    throw new ApiError(response.status, code, message);
  }

  if (path === '/admin/api/local-modules' && response.status !== 200) {
    throw new ApiError(response.status, 'PROTOCOL_MISMATCH', '本机模块清单响应不完整。');
  }
  return payload as T;
}

/** A second tab may have no CSRF value or one from a previous login.
 * Never clear the local session on a rejected or unconfirmed logout. */
export async function logoutSession(): Promise<void> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 12_000);
  const options = { signal: controller.signal, quietAuthFailure: true };
  try {
    if (documentMode === 'browser') {
      const current = await api<{ csrf_token: string }>('/admin/api/session/csrf', options);
      if (typeof current?.csrf_token !== 'string' || !/^[A-Za-z0-9_-]{1,256}$/.test(current.csrf_token)) {
        throw new Error('无法核对浏览器会话');
      }
      setCsrfToken(current.csrf_token);
    }
    const result = await api<{ ok: boolean }>('/admin/api/logout', { ...options, method: 'POST' });
    if (result?.ok !== true) throw new Error('退出回执不完整');
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 401)) throw error;
  } finally {
    clearTimeout(timeout);
  }
  setAccessToken(null);
}

/** 把异常翻译成给人看的一句话；登录页自己覆盖 `AUTH_FAILED` 的文案。 */
export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401) return '密码或设备不正确';
    if (error.status === 403 && error.code === 'READ_ONLY_SESSION') {
      return '当前为只读模式，无法修改配置';
    }
    if (error.status === 429) return '尝试次数过多，请稍后再试';
    if (error.status === 404) return '目标不存在，可能已被移除';
    if (error.status >= 500) return 'core 返回了服务端错误，请稍后再试';
    return error.message;
  }
  if (error instanceof DOMException && error.name === 'AbortError') return '';
  if (error instanceof TypeError) return '无法连接 core，请检查网络与证书';
  if (error instanceof Error) return error.message;
  return '未知错误';
}
