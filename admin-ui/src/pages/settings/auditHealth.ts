const labels = {
  total_failures: '写入失败', dead_letters: '待恢复记录', overflow_dropped: '溢出丢失',
  write_retries: '重试成功', overflow_written: '溢出补写', rejected_suppressed: '拒绝日志限流',
};

export function auditHealth(raw: unknown) {
  const data = raw as Record<string, unknown>;
  if (!data || typeof data.installed !== 'boolean') return null;
  if (!data.installed) return { status: '未启用', warn: true, counters: [] };
  const counters = Object.entries(labels).flatMap(([key, label]) => {
    const value = data[key];
    return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
      ? [{ key, label, value }] : [];
  });
  const loss = counters.some(c => ['total_failures', 'dead_letters', 'overflow_dropped'].includes(c.key) && c.value > 0);
  const incomplete = typeof data.degraded !== 'boolean' || counters.length < Object.keys(labels).length;
  const status = data.degraded === true ? '写入降级' : loss ? '有异常记录' : incomplete ? '指标不完整' : '写入正常';
  return { status, warn: status !== '写入正常', counters };
}
