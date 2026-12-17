import { useState } from 'react';
import type { FormEvent, ReactElement } from 'react';
import { describeError } from '../app/api';
import { useAuth } from '../app/auth';
import { formatFingerprint } from '../app/format';
import { Link } from '../app/Shell';

export function LoginPage(): ReactElement {
  const { mode, fp8, deviceLabel, readOnly, loginWithPassword } = useAuth();
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const submitPassword = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    if (busy || password.length === 0) return;
    setBusy(true);
    setError('');
    try {
      await loginWithPassword(password);
    } catch (cause) {
      // 不区分「密码错 / 设备未登记 / 签名错」；只有网络与限流错误如实另说。
      setError(describeError(cause));
      setPassword('');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="auth-page">
      <section className="auth-card" aria-labelledby="login-title">
        <div className="auth-brand">
          <span className="brand-mark" aria-hidden="true">
            V
          </span>
          <span className="brand-name">Vade 管理面</span>
        </div>

        <h1 id="login-title">登录</h1>
        <p className="auth-lede">
          {readOnly
            ? '这是系统浏览器的只读会话：可以查看节点与审计，不能修改任何配置。'
            : '请回到 App 原生界面验证身份，然后重新打开管理页。'}
        </p>

        {readOnly ? (
          <div className="fingerprint" aria-label="管理面身份指纹（Admin fp8）">
            <div className="fingerprint-label">管理面身份指纹（Admin fp8）</div>
            <div className="fingerprint-value">
              <code>{formatFingerprint(fp8)}</code>
            </div>
            <p className="fingerprint-hint">
              {fp8
                ? '请与可信启动终端的 Admin fp8 逐组核对。一致后再输入密码。'
                : '指纹缺失，请勿输入密码。请在 Core 所在机器用受信任的 HTTPS 回环地址直接打开管理页。'}
              也可在服务端指定该实例的已有数据目录，用
              <code>python -m vade admin print-fingerprint --data-dir …</code> 核对。
              管理面没有端到端加密，密码只靠 TLS 保护。
            </p>
          </div>
        ) : null}

        {readOnly ? (
          <div className="notice notice-readonly" role="status">
            当前为只读模式；要修改配置请用 Vade App 打开。
          </div>
        ) : null}

        {mode === 'browser' ? (
          <form className="auth-form" onSubmit={(event) => void submitPassword(event)} noValidate>
            <label className="field">
              <span className="field-label">密码</span>
              <input
                className="input"
                type="password"
                name="password"
                autoComplete="current-password"
                autoFocus
                required
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                aria-invalid={error.length > 0}
              />
            </label>

            <div className="form-error" role="alert" aria-live="assertive">
              {error}
            </div>

            <button type="submit" className="Button Button-primary Button-block" disabled={busy || password.length === 0}>
              {busy ? '正在登录…' : '登录'}
            </button>
          </form>
        ) : (
          <div className="native-login">
            <p className="native-login-lede">
              密码输入由 App 原生弹窗完成，本页面不渲染密码框，也不接触密码与设备私钥。
            </p>
            {deviceLabel ? (
              <p className="native-device">
                当前设备：<strong>{deviceLabel}</strong>
              </p>
            ) : null}

            <p className="hint">
              本页不能发起登录、确认指纹或续期，也不会改用浏览器登录。
            </p>
          </div>
        )}

        <footer className="auth-footer">
          <span>
            形态 <code>{mode}</code>
          </span>
          {readOnly ? <Link to="/setup">首次配置</Link> : null}
        </footer>
      </section>
    </div>
  );
}
