import { useEffect, useState } from 'react';
import type { ReactElement } from 'react';
import { auditHealth } from './auditHealth';
import { api } from '../../app/api';
import { useAuth } from '../../app/auth';
import { formatConfigValue, isRestartRow, metaOf, sourceLabel } from '../../app/configMeta';
import { formatFingerprint } from '../../app/format';
import { readHost } from '../../app/host';
import type { ConfigItem, HealthResponse } from '../../app/types';

/** 只读镜像里单列显示（顺序即 design §7.9 列的顺序）。 */
const MIRROR_KEYS = ['policy.approval_timeout_s', 'audit.retention_days', 'e2e.enabled'];

/**
 * 其余生效配置：只显示 `value + source`，**不给编辑框**（design §7.9）。
 *
 * 这一块回答的是「我改了 core.toml 怎么没生效」——所以来源比数值更重要。
 */
export function ReadOnlyCard({ items }: { items: ConfigItem[] }): ReactElement {
  const { fp8, mode } = useAuth();
  const [version, setVersion] = useState<string | null>(null);
  const [audit, setAudit] = useState<ReturnType<typeof auditHealth>>(null);
  const [revision, setRevision] = useState(0);
  const [query, setQuery] = useState('');
  const [source, setSource] = useState('');
  const injectedHost = readHost().adminHost ?? null;
  const pageHost = typeof window === 'undefined' ? '—' : window.location.host;

  useEffect(() => {
    let cancelled = false;
    setAudit(null);
    setVersion(null);
    void (async () => {
      try {
        const health = await api<HealthResponse>('/admin/api/health', {
          anonymous: true,
          quietAuthFailure: true,
        });
        if (!cancelled) setAudit(auditHealth(health.audit));
        if (!cancelled && typeof health.version === 'string' && health.version.length > 0) {
          setVersion(health.version);
        }
      } catch {
        // 远端只回 {ok:true}，版本本来就可能拿不到；不显示这一行即可。
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [revision]);

  const byKey = new Map(items.map((item) => [item.key, item]));
  const mirrors = MIRROR_KEYS.map((key) => byKey.get(key)).filter(
    (item): item is ConfigItem => item !== undefined,
  );
  const restarts = items.filter(
    (item) => isRestartRow(item) && !MIRROR_KEYS.includes(item.key),
  );

  const needle = query.trim().toLowerCase();
  const sources = [...new Set([...mirrors, ...restarts].map(item => item.source))];
  const match = (item: ConfigItem) => (!source || source === item.source) &&
    [item.key, metaOf(item.key).label, sourceLabel(item.source)].some(text => text.toLowerCase().includes(needle));
  const mirror = mirrors.filter(match);
  const restartGroup = restarts.filter(match);

  return (
    <section className="card" aria-labelledby="settings-readonly">
      <header className="card-head">
        <div>
          <h2 id="settings-readonly">其他配置（只读）</h2>
          <p className="card-sub">
            这里显示 Core 读取的配置和来源，不修改 <code>core.toml</code>。
            变更重启项后需重启相关服务，模块实际使用的值可能不同。
          </p>
        </div>
      </header>

      <div className="config-group">
        <h3 className="config-group-title">运行身份</h3>
        <div className="readonly-rows">
          <ReadOnlyRow
            label="监听地址（管理面）"
            value={injectedHost ?? pageHost}
            source={injectedHost ? '宿主注入' : '本页地址'}
            hint="core 没有通过 API 下发监听地址；这里显示本页实际连接的地址。Host 校验用的是 core 的 admin_host 白名单，本页能打开就说明当前地址在名单内。"
          />
          <ReadOnlyRow
            label="管理面 host"
            value={pageHost}
            source="本页地址"
            hint="浏览器把 Host 头带到这里；写操作要被接受，Host 必须命中白名单。"
          />
          <ReadOnlyRow
            label="管理面身份指纹（Admin fp8）"
            value={fp8 ? formatFingerprint(fp8) : '未提供'}
            source={fp8 ? (readHost().fp8 ? '宿主提供' : '/admin/api/health') : '未提供'}
            mono
            hint={mode !== 'browser'
              ? '这里只显示身份信息。指纹核对必须在原生界面完成。'
              : fp8
                ? '请对照可信启动终端的 Admin fp8，或指定该实例的已有数据目录运行 python -m vade admin print-fingerprint --data-dir …。这不是 TLS 指纹。'
                : '指纹缺失，请勿输入密码。请在 Core 所在机器用受信任的 HTTPS 回环地址直接打开管理页。'}
          />
          <ReadOnlyRow label="会话形态" value={mode === 'webview' ? 'App 内 WebView' : '系统浏览器（只读）'} source="宿主注入" />
          {version ? <ReadOnlyRow label="core 版本" value={version} source="/admin/api/health" /> : null}
        </div>
      </div>

      <div className="config-group">
        <div className="node-sync">
          <h3 className="config-group-title" id="audit-health">审计写入 · {audit?.status ?? '未提供指标'}</h3>
          <button type="button" className="Button Button-sm" onClick={() => setRevision(value => value + 1)}>重新检查</button>
        </div>
        {audit ? <>
          <p className={audit.warn ? 'notice' : 'card-sub'}>{audit.warn
            ? '请核对审计存储、磁盘空间和服务日志。计数包含本次启动以来的历史事件。'
            : '以下为本次启动以来的累计数。'}</p>
          <dl className="audit-counters">
            {audit.counters.map(c => <div key={c.key}><dt>{c.label}</dt><dd>{c.value}</dd></div>)}
          </dl>
        </> : <p className="card-sub">仅本机管理连接可读取详细指标。远程连接无法据此判断写入状态。</p>}
      </div>

      <div className="registry-toolbar">
        <input type="search" className="input" aria-label="筛选只读配置" value={query} maxLength={128}
          placeholder="配置键、名称或来源" onChange={e => setQuery(e.currentTarget.value)} />
        <select className="input" aria-label="配置来源" value={source} onChange={e => setSource(e.currentTarget.value)}>
          <option value="">全部来源</option>
          {sources.map(value => <option key={value} value={value}>{sourceLabel(value)}</option>)}
        </select>
        <span role="status">匹配 {mirror.length + restartGroup.length} 项</span>
        {(query || source) && <button type="button" className="Button Button-sm"
          onClick={() => { setQuery(''); setSource(''); }}>重置</button>}
      </div>

      {mirror.length > 0 ? (
        <div className="config-group">
          <h3 className="config-group-title">生效值（只读镜像）</h3>
          <div className="readonly-rows">
            {mirror.map((item) => (
              <ReadOnlyRow
                key={item.key}
                label={metaOf(item.key).label}
                value={formatConfigValue(item)}
                source={sourceLabel(item.source)}
                tag={item.mode === 'restart' ? '需重启' : '热生效'}
                hint={metaOf(item.key).hint}
                code={item.key}
              />
            ))}
          </div>
        </div>
      ) : null}

      <div className="config-group">
        <h3 className="config-group-title">需重启组</h3>
        {restartGroup.length === 0 ? (
          <p className="hint">没有匹配的重启项。</p>
        ) : (
          <div className="readonly-rows">
            {restartGroup.map((item) => (
              <ReadOnlyRow
                key={item.key}
                label={metaOf(item.key).label}
                value={formatConfigValue(item)}
                source={sourceLabel(item.source)}
                tag="需重启"
                hint={metaOf(item.key).hint}
                code={item.key}
              />
            ))}
          </div>
        )}
      </div>

      <p className="hint">
        密钥类（PSK、私钥、TLS 材料）一律不在管理面返回；这里看不到它们不是缺陷。
      </p>
    </section>
  );
}

function ReadOnlyRow({
  label,
  value,
  source,
  tag,
  hint,
  code,
  mono = false,
}: {
  label: string;
  value: string;
  source: string;
  tag?: string;
  hint?: string;
  code?: string;
  mono?: boolean;
}): ReactElement {
  return (
    <div className="readonly-row">
      <div className="readonly-main">
        <div className="config-label">
          <span className="config-name">{label}</span>
          {code ? <code className="config-key">{code}</code> : null}
          {tag ? <span className={tag === '需重启' ? 'badge badge-warn' : 'badge badge-muted'}>{tag}</span> : null}
        </div>
        {hint ? <p className="hint">{hint}</p> : null}
      </div>
      <dl className="triple">
        <div>
          <dt>值</dt>
          <dd className={mono ? 'mono' : undefined}>{value}</dd>
        </div>
        <div>
          <dt>来源</dt>
          <dd>{source}</dd>
        </div>
      </dl>
    </div>
  );
}
