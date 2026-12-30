import type { ReactElement } from 'react';

// Decorative only. Never load images or SVG from the module registry.
export function ModuleGlyph({ id }: { id: string }): ReactElement {
  const family = id.split('.').pop();
  return (
    <svg className="module-glyph" aria-hidden="true" width="48" height="48" viewBox="0 0 48 48"
      fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round">
      {family === 'memory' ? (
        <>
          {[20, 11, 2].map(y => (
            <g key={y} transform={`translate(0 ${y})`}>
              <path fill="var(--facet)" d="M4 11v5l20 10 20-10v-5" />
              <path fill="var(--face)" d="m4 11 20-10 20 10-20 10Z" />
              <path d="M24 21v5m-14-9 4 2" />
            </g>
          ))}
          <path d="M18 13l6-3 6 3-6 3Z" fill="currentColor" />
        </>
      ) : family === 'fs' ? (
        <>
          <path fill="var(--facet)" d="M4 16 21 7l7 4 2 5 10 5v14l-17 9L4 34Z" />
          <path fill="var(--panel)" d="m8 20 15-8 13 7v13l-13 8-15-8Z" />
          <path fill="var(--face)" d="m4 16 8-4 6 3 2 5 9 5-6 19L4 34Z" />
          <path fill="var(--facet)" d="m4 16 7 4 2 5 10 5v14L4 34Z" />
          <path fill="var(--face)" d="M23 44V30l21-11-4 16Z" />
          <path d="m8 30 5 2.5M23 30l-10-5 7-5m-9 0 7-5" />
        </>
      ) : family === 'web' ? (
        <g transform="rotate(28 24 24)">
          <circle cx="24" cy="24" r="20" fill="var(--face)" />
          <ellipse cx="24" cy="24" rx="10" ry="20" />
          <path d="M24 4v40M4 24h40M7 14q17 7 34 0M7 34q17-7 34 0" />
        </g>
      ) : family === 'model' ? (
        <>
          {[4, 24].map(x => (
            <g key={x} transform={`translate(${x} 21)`}>
              <path fill="var(--facet)" d="M0 6v10l10 6 10-6V6" />
              <path fill="var(--face)" d="m0 6 10-6 10 6-10 6Z" />
              <path d="M10 12v10" />
            </g>
          ))}
          <path fill="var(--facet)" d="M14 10v11l10 6 10-6V10" />
          <path fill="var(--face)" d="m14 10 10-6 10 6-10 6Z" />
          <path d="M24 16v11" />
        </>
      ) : (
        <>
          <path fill="var(--facet)" d="M5 14v20l19 10 19-10V14" />
          <path fill="var(--face)" d="M5 14 24 4l19 10-19 10Z" />
          <path d="M24 24v20M15 9l19 10v7l-4 2" />
        </>
      )}
    </svg>
  );
}
