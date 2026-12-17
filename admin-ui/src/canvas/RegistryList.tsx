import { useMemo, useState } from 'react';
import type { ReactElement } from 'react';
import type { NodeView } from '../app/types';
import { nodeTitle, stateLabel, stateTone } from './format';
import { RegistryToolbar } from './RegistryToolbar';
import { registryPage } from './state/topologyLimit';

interface Props {
  items: NodeView[];
  selectedId: string | null;
  enabledById: ReadonlyMap<string, boolean>;
  onOpenNode(id: string): void;
}

/** Render a bounded slice of the same live snapshot, not a second API session. */
export function RegistryList({ items, selectedId, enabledById, onOpenNode }: Props): ReactElement {
  const [filter, setFilter] = useState('');
  const [index, setIndex] = useState(0);
  const result = useMemo(() => registryPage(items, filter, index), [items, filter, index]);
  return (
    <section className="topo-registry" aria-label="拓扑列表">
      <RegistryToolbar result={result} filter={filter} onFilter={value => { setFilter(value); setIndex(0); }}
        onPage={setIndex} />
      {result.total === 0 ? <p>没有匹配的节点。</p> : (
        <ul className="topo-registry-rows">
          {result.items.map(node => (
            <li key={node.id}>
              <button type="button" aria-expanded={node.id === selectedId} onClick={() => onOpenNode(node.id)}>
                <span><b>{nodeTitle(node.label, node.module_id)}</b><code>{node.id}</code></span>
                <span className={'badge badge-' + stateTone(node.state)}>
                  {node.revoked ? '已吊销' : stateLabel(node.state)}
                </span>
                <span>{enabledById.get(node.id) === false ? '已停用' : node.tool_count + ' 工具'}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
