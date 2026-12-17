/** The C-08 stream is a same-origin GET only. Device WebViews cannot put
 * credentials in an EventSource URL: keep the bearer in the request header.
 * Nothing from the reader is persisted; each fresh connection resnapshots. */
import { documentMode, unsupportedDocument } from '../../app/host.ts';
import { getAccessToken, getCsrfToken, invalidateSession } from '../../app/api.ts';

const MAX_FRAME = 65_536;

export interface EventSink {
  open(): void;
  event(data: string, id: string): void;
  activity(): void;
}

export async function readAdminEvents(token: string | null, signal: AbortSignal, sink: EventSink): Promise<void> {
  if (unsupportedDocument || (documentMode === 'webview' && (!token || token !== getAccessToken())) ||
      (documentMode === 'browser' && token !== null)) throw new Error('当前会话不能订阅管理事件。');
  const headers = new Headers({ Accept: 'text/event-stream' });
  if (token) headers.set('Authorization', 'Bearer ' + token);
  const sessionCsrf = getCsrfToken();
  const response = await fetch('/admin/api/stream', {
    method: 'GET', headers, credentials: token ? 'omit' : 'same-origin',
    mode: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  });
  if (!signal.aborted && response.status === 401 &&
      token === getAccessToken() && sessionCsrf === getCsrfToken()) invalidateSession();
  if (signal.aborted || response.status !== 200 || response.redirected || !response.body ||
      response.headers.get('content-type')?.split(';')[0]?.trim().toLowerCase() !== 'text/event-stream' ||
      response.headers.get('x-content-type-options')?.toLowerCase() !== 'nosniff') {
    await response.body?.cancel().catch(() => undefined);
    throw new Error('无法建立管理事件流');
  }
  const reader = response.body.getReader();
  const cancel = () => { void reader.cancel().catch(() => undefined); };
  signal.addEventListener('abort', cancel, { once: true });
  const frame = new Uint8Array(MAX_FRAME);
  const utf8 = new TextDecoder('utf-8', { fatal: true });
  let used = 0;
  let lineStart = 0;
  try {
    sink.open();
    while (!signal.aborted) {
      const { done, value } = await reader.read();
      if (done || signal.aborted) break;
      for (const byte of value) {
        if (used >= MAX_FRAME) throw new Error('管理事件过大');
        frame[used++] = byte;
        if (byte !== 10) continue;
        const length = used - lineStart;
        if (length === 1 || (length === 2 && frame[lineStart] === 13)) {
          const decoded = utf8.decode(frame.subarray(0, lineStart));
          const data: string[] = [];
          let id = '';
          for (const line of decoded.split(/\r?\n/)) {
            if (!line || line.startsWith(':')) continue;
            if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
            else if (line.startsWith('id:')) {
              const next = line.slice(3).trim();
              if (id || !/^\d{1,16}$/.test(next) || !Number.isSafeInteger(Number(next))) {
                throw new Error('管理事件序号无效');
              }
              id = next;
            }
          }
          if (signal.aborted) return;
          sink.activity();
          if (data.length) sink.event(data.join('\n'), id);
          if (signal.aborted) return;
          used = 0;
        }
        lineStart = used;
      }
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
