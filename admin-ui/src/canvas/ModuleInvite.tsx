import { useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { createPortal } from 'react-dom';
import { ApiError, api, describeError } from '../app/api';
import { QrCode } from '../app/QrCode';
import { useAuth } from '../app/auth';
import type { NodeView } from '../app/types';
import { invalidTarget, launchCommand, localQr, parseInvitation, secondsLeft } from './invite';
import type { Invitation, Target } from './invite';

const EMPTY: Target = { moduleId: '', instanceId: 'main', endpoint: '', entry: '' };

interface Props {
  nodes: Readonly<Record<string, NodeView>>;
  refreshNode(id: string): Promise<void>;
}

/** In-memory control for a single targeted invitation. Keep the opaque revoke
 * handle after closing the dialog, never keep the displayed code or QR. */
export function ModuleInvite({ nodes, refreshNode }: Props): ReactElement {
  const { fp8 } = useAuth();
  const [target, setTarget] = useState(EMPTY);
  const [active, setActive] = useState<Invitation | null>(null);
  const [code, setCode] = useState('');
  const [left, setLeft] = useState(0);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [copied, setCopied] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const pending = useRef(false);
  const generation = useRef(0);
  const mounted = useRef(false);
  const linked = active && nodes[active.nodeId] && nodes[active.nodeId].state !== 'pending';
  const showCode = !!code && open && active && left > 0 && !linked;
  const qr = showCode ? localQr(target, fp8, code) : null;
  const command = showCode ? launchCommand(target) : null;

  function hide() {
    generation.current++;
    setCode('');
    setCopied(false);
    setOpen(false);
  }

  useEffect(() => {
    mounted.current = true;
    const onVisibility = () => { if (document.hidden) hide(); };
    window.addEventListener('pagehide', hide);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      mounted.current = false;
      generation.current++;
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('pagehide', hide);
    };
  }, []);

  useEffect(() => {
    const el = dialog.current;
    if (!open || !el) return;
    el.showModal();
    return () => el.close();
  }, [open]);

  useEffect(() => {
    if (!active) return;
    if (linked) {
      setCode('');
      setActive(null);
      setMessage('已登记 ' + active.nodeId + '。请在拓扑中确认模块是否已上线。');
      return;
    }
    function tick(invite: Invitation) {
      const remaining = secondsLeft(invite, Date.now(), performance.now());
      setLeft(remaining);
      if (!remaining) {
        setCode('');
        setActive(null);
        setMessage('邀请已过期。请核对目标，再生成新码。');
        void refreshNode(invite.nodeId);
      }
    }
    tick(active);
    const timer = window.setInterval(() => tick(active), 250);
    return () => window.clearInterval(timer);
  }, [active, linked, refreshNode]);

  async function change(action: 'issue' | 'revoke' | 'replace') {
    if (pending.current || (action === 'issue') === !!active) return;
    const invalid = invalidTarget(target);
    if (invalid) { setMessage(invalid); return; }
    const nodeId = target.moduleId + '#' + target.instanceId;
    if (action !== 'revoke' && nodes[nodeId] && nodes[nodeId].state !== 'pending') {
      setMessage('该实例已有记录，请先在拓扑核对。');
      return;
    }
    if (!active && nodes[nodeId]?.state === 'pending') {
      setMessage('该实例已在等待配对。请在签发时的页面撤销，或等它过期。');
      return;
    }
    const current = generation.current;
    pending.current = true;
    setBusy(true);
    setMessage('');
    setCode('');
    setCopied(false);
    try {
      if (active) {
        // Never issue a replacement after an ambiguous or failed revoke.
        const reply = await api<{ ok?: boolean }>('/admin/api/invites/' + active.id, { method: 'DELETE' });
        if (reply?.ok !== true) throw new Error('撤销回执不完整');
        if (!mounted.current) return;
        setActive(null);
        if (action === 'revoke' || current !== generation.current) {
          setMessage('邀请已撤销，旧码不能再使用。');
          void refreshNode(active.nodeId);
          return;
        }
      }
      const began = performance.now();
      const result = await api<unknown>('/admin/api/invites', {
        method: 'POST',
        body: { purpose: 'module', module_id: target.moduleId, instance_id: target.instanceId, ttl: 180 },
      });
      if (!mounted.current) return;
      const issued = parseInvitation(result, target, Date.now(), began);
      if (!issued) {
        setMessage('无法核对邀请回执。请先查看拓扑，不要连续发码。');
        void refreshNode(nodeId);
        return;
      }
      const remaining = secondsLeft(issued.invitation, Date.now(), performance.now());
      setActive(issued.invitation);
      setLeft(remaining);
      if (current === generation.current && !document.hidden && remaining > 0) setCode(issued.code);
      void refreshNode(nodeId);
    } catch (error) {
      if (!mounted.current) return;
      if (active && error instanceof ApiError && error.status === 404) {
        setActive(null);
        setMessage('原邀请已失效或被使用，未签发新码。请刷新拓扑核对。');
      } else {
        setMessage(describeError(error) + ' 请核对拓扑，系统不会自动重试。');
      }
      void refreshNode(nodeId);
    } finally {
      pending.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void change('issue');
  }

  const field = (name: keyof Target, label: string, hint: string, limit: number) => (
    <label className="invite-field">
      <span>{label}</span>
      <input className="input input-mono" value={target[name]} maxLength={limit} placeholder={hint}
        spellCheck={false} autoComplete="off" autoCapitalize="none" disabled={busy}
        required={name === 'instanceId' || name === 'moduleId'}
        onChange={e => { setTarget({ ...target, [name]: e.currentTarget.value }); setMessage(''); }} />
    </label>
  );

  return (
    <>
      <button type="button" className="Button Button-primary Button-sm"
        onClick={() => { setMessage(''); setOpen(true); }} disabled={busy}>
        {busy ? '正在处理…' : active ? '管理邀请 · ' + left + ' 秒' : '添加模块'}
      </button>
      {open && createPortal(
        <dialog ref={dialog} className="invite-dialog" aria-labelledby="invite-heading"
          onCancel={e => { e.preventDefault(); hide(); }}>
          <div className="modal">
            <h2 id="invite-heading" className="modal-title">{active ? '模块邀请' : '添加模块'}</h2>
            <p className="muted">这里只登记已接入的模块，不会帮你在远程机器上启动进程。</p>
            {message && <div role="status" className="notice">{message}</div>}
            {!active ? (
              <form className="invite-fields" onSubmit={submit}>
                {field('moduleId', '模块 ID', 'com.example.module', 128)}
                {field('instanceId', '实例 ID', 'main', 32)}
                <details open={!!target.endpoint || !!target.entry}>
                  <summary>二维码与启动命令（可选）</summary>
                  <p>请确认模块连接的数据地址。管理页地址不能替代数据地址。</p>
                  {field('endpoint', '可信数据地址', 'wss://core.example:8443/ws', 280)}
                  {field('entry', '已安装的 Python 包入口', 'example_module', 128)}
                </details>
                <p>邀请限上述模块与实例使用一次，最长有效 180 秒。仅向可信模块操作员提供。</p>
                <div className="modal-actions">
                  <button type="button" className="Button Button-ghost" onClick={hide}>关闭</button>
                  <button type="submit" className="Button Button-primary" disabled={busy}>
                    {busy ? '正在处理…' : '生成配对码'}
                  </button>
                </div>
              </form>
            ) : (
              <>
                <code>{active.nodeId}</code>
                {showCode ? (
                  <>
                    <code className="invite-code">{code}</code>
                    <p>仅本次展示，剩余 {left} 秒。关闭或切至后台后不再显示此码。</p>
                    {qr && <div className="invite-qr">
                      <QrCode value={qr} label="模块一次性配对二维码" />
                      <p>请在原生界面核对数据地址与 Core 身份短指纹。短指纹不能替代证书和身份公钥校验。</p>
                      <code>{target.endpoint} · {fp8}</code>
                    </div>}
                    {target.endpoint && !qr && <p>无法核对核心身份，不生成二维码。请手动输入配对码。</p>}
                    {command && <div className="invite-launch">
                      <p>Bash 命令不含配对码。确认模块和地址后运行，再按提示输入。</p>
                      <code>{command}</code>
                      <button type="button" className="Button Button-sm" onClick={async () => {
                        try { await navigator.clipboard.writeText(command); setCopied(true); }
                        catch { setMessage('无法复制，请手动选择上方命令。'); }
                      }}>{copied ? '已复制命令' : '复制启动命令'}</button>
                    </div>}
                  </>
                ) : <p>配对码已隐藏。邀请仍可用，剩余 {left} 秒。需要新码请选「换一个」。</p>}
                <p className="muted">换码前先撤销旧邀请。离开拓扑页后不再保留撤销入口。</p>
                <div className="modal-actions">
                  <button type="button" className="Button Button-ghost" onClick={hide}>关闭</button>
                  <button type="button" className="Button Button-danger-ghost" disabled={busy}
                    onClick={() => void change('revoke')}>撤销邀请</button>
                  <button type="button" className="Button Button-primary" disabled={busy}
                    onClick={() => void change('replace')}>换一个</button>
                </div>
              </>
            )}
          </div>
        </dialog>, document.body)}
    </>
  );
}
