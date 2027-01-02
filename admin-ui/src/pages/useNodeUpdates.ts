import { useEffect, useState } from 'react';
import { getAccessToken } from '../app/api';
import { readAdminEvents } from '../canvas/state/readAdminEvents';

// Use notifications as invalidations, not as node records. Registry events
// can contain only a patch; the authenticated snapshot also owns disabled_ids.
export function useNodeUpdates(load: (signal: AbortSignal) => Promise<void>, paused: boolean) {
  const [connected, setConnected] = useState(false);
  useEffect(() => {
    if (paused) return;
    let stop: (() => void) | undefined;
    const start = () => {
      stop?.();
      setConnected(false);
      if (document.hidden) return;
      const controller = new AbortController();
      const { signal } = controller;
      let timer = 0, retry = 0;
      let active = false, dirty = false, urgent = false;
      const schedule = (delay = 800) => {
        if (signal.aborted) return;
        dirty = true;
        // A gap can expedite a queued debounce. Never postpone a pending
        // immediate read or start a second request while one is in flight.
        if (timer && (delay > 0 || urgent)) return;
        if (delay === 0) urgent = true;
        if (active) return;
        if (timer) window.clearTimeout(timer);
        timer = window.setTimeout(async () => {
          timer = 0;
          dirty = false;
          urgent = false;
          active = true;
          try { await load(signal); }
          finally {
            active = false;
            if (dirty) schedule(urgent ? 0 : 800);
          }
        }, urgent ? 0 : delay);
      };
      const listen = async () => {
        try {
          await readAdminEvents(getAccessToken(), signal, {
            open() {
              if (!signal.aborted) {
                setConnected(true);
                schedule(); // Cover the window between snapshot and stream.
              }
            },
            activity() {},
            event(raw) {
              try {
                const type = JSON.parse(raw)?.type;
                if (type === 'resync') schedule(0);
                else if (typeof type !== 'string' || type.startsWith('node.') || type.includes('reset')) schedule();
              } catch { schedule(); }
            },
          });
        } catch { /* Periodic snapshots continue when a proxy blocks streaming. */ }
        if (signal.aborted) return;
        setConnected(false);
        retry = window.setTimeout(listen, 15_000);
      };
      schedule(0);
      void listen();
      const reconcile = window.setInterval(() => schedule(0), 30_000);
      stop = () => {
        controller.abort();
        window.clearTimeout(timer);
        window.clearTimeout(retry);
        window.clearInterval(reconcile);
      };
    };
    start();
    document.addEventListener('visibilitychange', start);
    return () => {
      document.removeEventListener('visibilitychange', start);
      stop?.();
    };
  }, [load, paused]);
  return paused ? '自动更新已暂停' : connected ? '实时更新' : '每 30 秒核对';
}
