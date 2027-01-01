/**
 * 运行形态由宿主注入，不由页面猜、也不读 URL 参数（URL 可被社工发送）。
 *
 * - App 内 WebView：宿主注入 `window.__AC_HOST__ = {mode:'webview', fp8, deviceLabel}`
 *   （只加载 App 内置资源，见 design.md §7.11 第 1 条）。
 * - 系统浏览器：core 托管 `/admin` 时注入 `{mode:'browser', fp8}`。
 * - 都没有时按 `browser` 处理 —— 只读是安全侧默认，即使判断错了也只会少显示按钮；
 *   服务端仍会对写请求返回 `403 READ_ONLY_SESSION`。
 *
 * `fp8` 是 core **身份指纹**（SHA-256(core_identity_pub)[:16]），与 TLS 证书 SPKI 指纹不是一回事。
 */

export type HostMode = 'webview' | 'browser';

export interface HostSession {
  /** 只存内存；refresh_token 永远不进页面。 */
  access_token: string;
  expires_in?: number;
  /** 设备 Bearer 不依赖 Cookie；可选 CSRF 与 access 一样只放内存。
   * 浏览器的 cookie 会话则必须在非 GET 请求中回传 CSRF。 */
  csrf_token?: string;
}

export interface HostInjection {
  mode?: HostMode;
  /** core 身份指纹，16 位小写 hex。 */
  fp8?: string;
  deviceLabel?: string;
  /** core 的 admin_host（`host:port`）；只有宿主知道时才有，页面拿不到就不编一个。 */
  adminHost?: string;
  /** 冷启动时原生已经完成登录的情况下可直接注入；页面仍然只放内存。 */
  session?: HostSession;
}

declare global {
  interface Window {
    __AC_HOST__?: HostInjection;
  }
}

// Capture the document class once, before opening storage or a network channel.
// A legacy bridge is only a signal to withhold browser credentials, never a login API.
function snapshotHost(): Omit<HostInjection, 'session'> | null {
  if (typeof window === 'undefined') return null;
  const injected = window.__AC_HOST__;
  const device = injected?.mode === 'webview' || metaContent('vade-mode') === 'webview'
    || '__AC_BRIDGE__' in window || injected?.session !== undefined;
  return Object.freeze({
    mode: device ? 'webview' : 'browser',
    fp8: injected?.fp8 ?? metaContent('vade-fp8'),
    deviceLabel: injected?.deviceLabel,
    adminHost: injected?.adminHost,
  });
}

const host = snapshotHost();
export const documentMode = host?.mode;
export const unsupportedDocument = typeof window !== 'undefined' &&
  window.location.protocol !== 'https:' && !(
    documentMode === 'browser' && window.location.protocol === 'http:' &&
    ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname)
  );

export function readHost(): Omit<HostInjection, 'session'> {
  return host ?? { mode: 'browser' };
}

function metaContent(name: string): string | undefined {
  if (typeof document === 'undefined') return undefined;
  const content = document.querySelector(`meta[name="${name}"]`)?.getAttribute('content')?.trim();
  return content && content.length > 0 ? content : undefined;
}

export function hostMode(): HostMode {
  return documentMode ?? 'browser';
}
