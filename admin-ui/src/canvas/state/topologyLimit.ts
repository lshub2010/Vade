import type { NodeView } from '../../app/types';

const PAGE_SIZE = 32;

// T7 counts registered entities, not the static Core glyph or label boxes.
// The current graph is a star: exactly one spoke per entity (FR-5.7).
export function preferList(nodes: number, edges: number = nodes): boolean {
  return nodes > 200 || edges > 500;
}

export function registryPage(rows: NodeView[], filter: string, index: number) {
  const needle = filter.trim().toLowerCase();
  const filtered = needle ? rows.filter(row => row.id.toLowerCase().includes(needle) ||
    row.module_id?.toLowerCase().includes(needle) ||
    row.instance_id?.toLowerCase().includes(needle) ||
    row.label?.toLowerCase().includes(needle) ||
    row.tool_names?.some(name => name.toLowerCase().includes(needle))) : rows;
  const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const page = Math.max(0, Math.min(index, pages - 1));
  return { total: filtered.length, pages, page, items: filtered.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE) };
}
