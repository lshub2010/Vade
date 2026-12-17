import type { MemoryItem, MemoryStatus } from './types';

export const VERSION_PAGE = 6;
const LIMIT = 100; // Memory returns at most 50 links in each direction.
const isId = (value: unknown): value is string =>
  typeof value === 'string' && /^[0-9A-HJKMNP-TV-Z]{26}$/.test(value);

export interface VersionRow {
  id: string;
  direct: boolean;
  status?: MemoryStatus;
  createdAt?: number;
}

/** Both ancestors and successors occur in chain. Only supersedes states direction.
 * Keep references opaque, request a body only after the operator opens a row.
 */
export function memoryVersions(item: MemoryItem): VersionRow[] {
  const direct = new Set<string>();
  if (Array.isArray(item.supersedes)) {
    for (const id of item.supersedes.slice(0, LIMIT)) {
      if (isId(id) && id !== item.id) direct.add(id);
    }
  }
  const versions = new Map<string, VersionRow>();
  for (const id of direct) versions.set(id, { id, direct: true });
  if (Array.isArray(item.chain)) {
    for (const link of item.chain.slice(0, LIMIT)) {
      if (!link || !isId(link.id) || link.id === item.id) continue;
      const row = versions.get(link.id);
      if (row?.status || (!row && versions.size >= LIMIT)) continue;
      const { status, created_at } = link;
      if (!['staging', 'active', 'archived', 'superseded'].includes(status)) continue;
      const date = Number.isFinite(created_at) && created_at > 0 && created_at <= 8.64e12
        ? created_at : undefined;
      versions.set(link.id, { id: link.id, direct: direct.has(link.id), status, createdAt: date });
    }
  }
  return [...versions.values()];
}
