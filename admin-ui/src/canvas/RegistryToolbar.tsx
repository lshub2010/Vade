import type { ReactElement, ReactNode } from 'react';
import { Icon } from '../app/Icon';
import type { registryPage } from './state/topologyLimit';

interface Props {
  result: ReturnType<typeof registryPage>;
  filter: string;
  onFilter(value: string): void;
  onPage(page: number): void;
  children?: ReactNode;
}

/** Page client-side snapshots only; filtering never opens another subscription. */
export function RegistryToolbar({ result, filter, onFilter, onPage, children }: Props): ReactElement {
  return (
    <div className="registry-toolbar">
      <label className="registry-search">
        <Icon name="search" />
        <input className="input" aria-label="筛选节点" type="search" maxLength={160}
          value={filter} placeholder="搜索节点或工具" title="按模块、实例、标签或工具名筛选"
          onChange={e => onFilter(e.currentTarget.value)} />
      </label>
      {children}
      <div className={result.pages === 1 && children ? 'sr-only' : 'registry-pages'}>
        <span role="status">
          {result.total} 个节点{result.pages > 1 && ` · ${result.page + 1}/${result.pages} 页`}
        </span>
        {result.pages > 1 && (
          <>
            <button type="button" className="Button Button-sm" disabled={result.page === 0}
              onClick={() => onPage(result.page - 1)}>上一页</button>
            <button type="button" className="Button Button-sm" disabled={result.page + 1 === result.pages}
              onClick={() => onPage(result.page + 1)}>下一页</button>
          </>
        )}
      </div>
    </div>
  );
}
