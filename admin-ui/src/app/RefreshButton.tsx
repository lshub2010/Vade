import type { ReactElement } from 'react';
import { Icon } from './Icon';

export function RefreshButton({ loading, onClick }: { loading: boolean; onClick(): void }): ReactElement {
  return (
    <button type="button" className="Button Button-sm refresh-button" onClick={onClick}
      disabled={loading} aria-label={loading ? '刷新中' : '刷新'} title="刷新">
      <Icon name="refresh" /><span>刷新</span>
    </button>
  );
}
