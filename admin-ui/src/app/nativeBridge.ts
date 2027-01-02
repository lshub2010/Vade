import { documentMode, unsupportedDocument } from './host.ts';
import type { HostSession } from './host.ts';

let consumed = false;

/** No callable JS login/refresh bridge. The host must authenticate first and
 * project only the fields below, never pass a login response or a refresh key.
 * Rejecting extraneous fields here cannot undo a disclosure by a broken host. */
export function injectedSession(): HostSession | null {
  if (consumed || documentMode !== 'webview') return null;
  consumed = true;
  const host = window.__AC_HOST__;
  if (!host) return null;
  const session = host.session;
  // A frozen projection must be retired by the host; it cannot be erased by JS.
  Reflect.deleteProperty(host, 'session');
  return !unsupportedDocument && host.mode === 'webview' ? parseProjection(session) : null;
}

export function parseProjection(session?: HostSession): HostSession | null {
  if (!session || typeof session !== 'object' ||
      Object.keys(session).some(key => !['access_token', 'csrf_token', 'expires_in'].includes(key))) return null;
  const { access_token, csrf_token, expires_in } = session;
  if (!validToken(access_token) || (csrf_token !== undefined && !validToken(csrf_token)) ||
      (expires_in !== undefined && (!Number.isSafeInteger(expires_in) || expires_in <= 0))) return null;
  return { access_token, csrf_token, expires_in };
}

function validToken(value: unknown): value is string {
  return typeof value === 'string' && /^[!-~]{1,4096}$/.test(value);
}
