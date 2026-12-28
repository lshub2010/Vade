const labels = {
  available: '可安装',
  installing: '安装或接入中',
  ready: '已认证连接',
  offline: '已安装，离线',
  failed: '安装或接入失败',
  blocked: '已阻止',
} as const;

export interface LocalModule {
  id: string;
  version: string;
  source: string;
  digest: string;
  label: string;
  installing: boolean;
  tone: 'ok' | 'info' | 'muted' | 'danger' | 'warn';
}

function object(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/** Read-only projection. Never retain a conditional write tag, raw error or extra field. */
export function readLocalModules(data: unknown, device: boolean): LocalModule[] | null {
  if (!object(data) || Object.keys(data).length !== 1 || !Array.isArray(data.items) || data.items.length > 16) {
    return null;
  }
  const result: LocalModule[] = [];
  const seen = new Set<string>();
  for (const row of data.items) {
    if (!object(row)) return null;
    const { module_id: module, instance_id: instance, version, source, sha256, state } = row;
    const tagged = Object.hasOwn(row, 'etag');
    if (Object.keys(row).length !== (tagged ? 7 : 6)
      || typeof module !== 'string' || module.length < 3 || module.length > 128 || seen.has(module)
      || !/^[a-z][a-z0-9]*(?:\.[a-z][a-z0-9_-]*)+$/.test(module)
      || typeof instance !== 'string' || !/^[a-z0-9][a-z0-9-]{0,31}$/.test(instance)
      || typeof version !== 'string' || !/^[0-9][A-Za-z0-9.+_-]{0,63}$/.test(version)
      || typeof source !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(source)
      || typeof sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(sha256)
      || typeof state !== 'string' || !Object.hasOwn(labels, state)
      || (tagged && (!device || !['available', 'failed', 'offline'].includes(state)
        || typeof row.etag !== 'string' || !/^"local-v1-[a-f0-9]{32}"$/.test(row.etag)))) return null;
    seen.add(module);
    result.push({
      id: `${module}#${instance}`, version, source, digest: sha256,
      label: labels[state as keyof typeof labels],
      installing: state === 'installing',
      tone: state === 'ready' ? 'ok' : state === 'installing' ? 'info' : state === 'failed' ? 'danger'
        : state === 'blocked' ? 'warn' : 'muted',
    });
  }
  return result;
}
