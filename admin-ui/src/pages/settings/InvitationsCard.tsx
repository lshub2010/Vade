import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError } from '../../app/api';
import { ConfirmDialog } from '../../app/ConfirmDialog';
import { Link } from '../../app/Shell';
import { browserInvitation, inviteRows } from '../../canvas/invite';
import type { InviteRow } from '../../canvas/invite';

const PATH = '/admin/api/invites';
type Display = ReturnType<typeof browserInvitation>;
const label = (row: InviteRow) => row.node_id ?? '浏览器聊天';

export function InvitationsCard() {
  const [rows, setRows] = useState<InviteRow[] | null>(null);
  const [display, setDisplay] = useState<Display | null>(null);
  const [pending, setPending] = useState<InviteRow | null>(null);
  const [now, setNow] = useState(Date.now);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const mounted = useRef(false);
  const writing = useRef(false);
  const read = useRef<AbortController | null>(null);
  const visibility = useRef(0);

  const refresh = useCallback(async () => {
    if (!mounted.current || document.hidden || writing.current || read.current) return;
    const controller = new AbortController();
    read.current = controller;
    try {
      const result = inviteRows(await api(PATH, { signal: controller.signal }));
      if (controller.signal.aborted) return;
      setRows(result);
      setError('');
      setDisplay(old => old && result.some(row => row.invite_id === old.row.invite_id) ? old : null);
    } catch {
      if (!controller.signal.aborted) {
        setError('无法核对邀请清单。请检查连接及 Core 版本，刷新后再操作。');
        setDisplay(null);
      }
    } finally {
      if (read.current === controller) read.current = null;
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    const hide = () => {
      visibility.current++;
      read.current?.abort();
      read.current = null;
      setDisplay(null);
      setPending(null);
    };
    const resume = () => {
      if (document.hidden) return hide();
      setNow(Date.now());
      void refresh();
    };
    resume();
    document.addEventListener('visibilitychange', resume);
    window.addEventListener('pagehide', hide);
    window.addEventListener('pageshow', resume);
    const timer = window.setInterval(refresh, 15_000);
    return () => {
      mounted.current = false;
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', resume);
      window.removeEventListener('pagehide', hide);
      window.removeEventListener('pageshow', resume);
      visibility.current++;
      read.current?.abort();
    };
  }, [refresh]);

  useEffect(() => {
    if (!rows?.length && !display) return;
    const timer = window.setInterval(() => {
      const time = Date.now();
      setNow(time);
      if (display && (time >= display.row.expires_at * 1000 || performance.now() >= display.deadline)) {
        setDisplay(null);
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [rows, display]);

  const change = async (target: InviteRow | null) => {
    if (!rows || error || writing.current || document.hidden) return;
    writing.current = true;
    read.current?.abort();
    read.current = null;
    setBusy(true);
    setDisplay(null);
    setMessage('');
    const generation = visibility.current;
    const began = performance.now();
    try {
      if (target) {
        const result = await api<{ ok: boolean }>(PATH + '/' + target.invite_id, { method: 'DELETE' });
        if (result.ok !== true) throw new Error();
        setRows(rows.filter(row => row.invite_id !== target.invite_id));
        setMessage('已撤销邀请。已登录的会话不受影响。');
      } else {
        const reply = await api(PATH, { method: 'POST', body: { purpose: 'browser', ttl: 180 } });
        const next = browserInvitation(reply, began, Date.now(), performance.now());
        if (generation === visibility.current && !document.hidden) {
          setNow(Date.now());
          setDisplay(next);
        } else {
          setMessage('浏览器码已签发，离开页面后不会再次显示。可在清单中撤销。');
        }
      }
    } catch (cause) {
      // Never reflect a server body or retry a potentially successful issuance.
      setMessage(target && cause instanceof ApiError && cause.status === 404
        ? '该邀请已失效，请核对清单。' : '未能确认操作结果，请先核对清单，避免重复签发。');
    } finally {
      writing.current = false;
      setBusy(false);
      setPending(null);
      void refresh();
    }
  };

  const active = rows?.filter(row => row.expires_at * 1000 > now);
  return <section className="card" aria-labelledby="invites-title">
    <header className="card-head">
      <div>
        <h2 id="invites-title">配对邀请</h2>
        <p className="card-sub">仅列出管理页签发的有效邀请。浏览器码用于聊天，不能登录管理页。</p>
      </div>
      <div className="card-head-actions">
        <button type="button" className="Button Button-sm" disabled={busy} onClick={() => void refresh()}>刷新清单</button>
        <button type="button" id="issue-browser" className="Button Button-sm Button-primary"
          disabled={busy || !!error || !rows || !!display} onClick={() => void change(null)}>签发浏览器码</button>
      </div>
    </header>
    {error && <p role="alert" className="alert">{error}</p>}
    {message && <p role="status" className="notice">{message}</p>}
    {display && <div className="invite-reveal">
      <p>在受信任的聊天页输入此码，3 分钟内仅可使用一次。隐藏后无法找回。</p>
      <code className="invite-code">{display.code}</code>
      <button type="button" className="Button Button-sm" onClick={() => setDisplay(null)}>隐藏配对码</button>
    </div>}
    {!error && !active && <p className="muted">正在核对邀请…</p>}
    {active?.length === 0 && !error && <p className="muted">暂无有效邀请</p>}
    <ul className="invitation-list">
      {active?.map(row => <li key={row.invite_id}>
        <div>
          <strong>{label(row)}</strong>
          <p className="card-sub">编号 {row.invite_id} · 剩余 {Math.ceil(row.expires_at - now / 1000)} 秒</p>
        </div>
        <button type="button" className="Button Button-sm Button-danger-ghost" disabled={busy || !!error}
          onClick={() => setPending(row)}>撤销</button>
      </li>)}
    </ul>
    <p className="card-sub">模块邀请请前往<Link to="/topology">拓扑页</Link>签发。撤销邀请不会断开已接入的设备。</p>
    {pending && <ConfirmDialog title="撤销配对邀请？" confirmLabel="撤销邀请" danger busy={busy}
      onConfirm={() => void change(pending)} onCancel={() => { if (!busy) setPending(null); }}>
      <p>{label(pending)} · 编号 <code>{pending.invite_id}</code></p>
      <p>撤销后此码无法再用于配对。已建立的连接和会话仍会保留。</p>
    </ConfirmDialog>}
  </section>;
}
