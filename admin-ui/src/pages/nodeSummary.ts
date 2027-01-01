import type { NodeView } from '../app/types';

export const groups = {
  all: '全部节点', online: '在线', attention: '需关注', pending: '待接入',
  disabled: '已停用', revoked: '已吊销',
} as const;
export type Group = keyof typeof groups;
export const groupKeys = Object.keys(groups) as Group[];

export function summarizeNodes(nodes: NodeView[], disabled: ReadonlySet<string>) {
  const buckets: Record<Group, NodeView[]> = {
    all: nodes, online: [], attention: [], pending: [], disabled: [], revoked: [],
  };
  let tools = 0;
  for (const node of nodes) {
    if (node.revoked) buckets.revoked.push(node);
    else if (disabled.has(node.id)) buckets.disabled.push(node);
    else if (node.state === 'pending') buckets.pending.push(node);
    else if (node.state === 'online') {
      buckets.online.push(node);
      if (Number.isSafeInteger(node.tool_count) && node.tool_count > 0) tools += node.tool_count;
    } else buckets.attention.push(node);
  }
  return { buckets, tools };
}

// The download is deliberately independent of labels, addresses, logs and
// configuration. Never spread a wire object into an operator's report.
export function nodeReport(snapshot: ReturnType<typeof summarizeNodes>, timestamp: number) {
  return JSON.stringify({
    captured_at: new Date(timestamp).toISOString(),
    counts: Object.fromEntries(groupKeys.map(key => [key, snapshot.buckets[key].length])),
    online_tool_registrations: snapshot.tools,
  }, null, 2);
}
