import type { ReactElement } from 'react';

/** Monochrome Vade mark shared with the client (vade-mark.svg). */
export function Mark(): ReactElement {
  return (
    <svg className="brand-mark" viewBox="0 0 756 760" aria-hidden="true" fill="currentColor">
      <path fillRule="evenodd" d="M0,52 H136 L249,257 L375,68 C405,23 446,0 496,0 C545,0 582,24 607,70 L739,313 C750,333 756,354 756,376 C756,446 704,504 638,504 H476 C455,504 445,512 437,528 L424,553 H680 C700,553 707,563 697,579 L677,610 C669,623 660,628 644,628 H433 C412,628 401,636 393,652 L382,673 H694 C716,673 722,684 711,701 L689,736 C680,751 667,760 646,760 H176 C94.262,760 28,693.738 28,612 V468 C28,423 62,386 108,386 C166,386 177,424 258,424 H576 V459 L666,385 L576,311 V346 H387 L450,249 H566 L495,119 L353,338 C328,376 291,390 250,390 C206,390 174,368 153,329 Z M116,490 H204 C261,490 307,530 307,586 C307,642 261,682 204,682 H180 C144.654,682 116,653.346 116,618 Z" />
    </svg>
  );
}

export function Brand(): ReactElement {
  return (
    <div className="brand">
      <Mark />
      <span>Vade<span className="sr-only"> 管理面</span></span>
    </div>
  );
}
