import type { ReactElement } from 'react';

const paths = {
  signOut: 'M10 4H4v16h6m5-13 5 5-5 5M8 12h12',
  search: 'M18 10.5A7.5 7.5 0 1 1 3 10.5a7.5 7.5 0 0 1 15 0Zm-2 5.5 5 5',
  refresh: 'M20 4v6h-6M4 20v-6h6M20 10A8.3 8.3 0 0 0 5 7.5M4 14a8.3 8.3 0 0 0 15 2.5',
  pause: 'M8 5v14M16 5v14',
  play: 'M7 4v16l12-8z',
  box: 'M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5',
  down: 'M6 9l6 6 6-6',
  arrow: 'M4 12h16m-6-6 6 6-6 6',
  grid: 'M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z',
  list: 'M4 5h1m4 0h11M4 12h1m4 0h11M4 19h1m4 0h11',
  link: 'M9 15l6-6m-4-2 3-3a4.25 4.25 0 1 1 6 6l-3 3m-4 4-3 3a4.25 4.25 0 1 1-6-6l3-3',
  shield: 'M12 2 4 5v6c0 5 4 9 8 11 4-2 8-6 8-11V5zM8.5 12l2.5 2.5 4.5-5',
};

export function Icon({ name }: { name: keyof typeof paths }): ReactElement {
  return (
    <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
      <path d={paths[name]} />
    </svg>
  );
}
