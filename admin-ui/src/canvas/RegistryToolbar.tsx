import type { ReactElement } from 'react';
import type { registryPage } from './state/topologyLimit';

interface Props {
  result: ReturnType<typeof registryPage>;
  filter: string;
  onFilter(value: string): void;
  onPage(page: number): void;
}

/** Page client-side snapshots only; filtering never opens another subscription. */
export function RegistryToolbar({ result, filter, onFilter, onPage }: Props): ReactElement {
  return (
    <div className="registry-toolbar">
      <input className="input" aria-label="筛选节点" type="search" maxLength={160}
        value={filter} placeholder="模块、实例、标签或工具名"
        onChange={e => onFilter(e.currentTarget.value)} />
      <span role="status">{result.total} 个 · {result.page + 1}/{result.pages} 页</span>
      <button type="button" className="Button Button-sm" disabled={result.page === 0}
        onClick={() => onPage(result.page - 1)}>上一页</button>
      <button type="button" className="Button Button-sm" disabled={result.page + 1 === result.pages}
        onClick={() => onPage(result.page + 1)}>下一页</button>
    </div>
  );
}
