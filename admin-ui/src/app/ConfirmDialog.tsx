import { useEffect, useLayoutEffect, useRef } from 'react';
import type { ReactElement, ReactNode } from 'react';

export interface ConfirmDialogProps {
  title: string;
  children: ReactNode;
  confirmLabel: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

/** 破坏性操作的确认框：正文必须写清影响面，不写「确定吗」。 */
export function ConfirmDialog({
  title,
  children,
  confirmLabel,
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps): ReactElement {
  const dialogRef = useRef<HTMLDivElement>(null);
  const confirmRef = useRef<HTMLButtonElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);

  useLayoutEffect(() => {
    const opener = document.activeElement;
    (danger ? cancelRef : confirmRef).current?.focus();
    return () => {
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, [danger]);

  useLayoutEffect(() => {
    // 两个操作都禁用时，避免焦点随按钮失效而回到背景页面。
    if (busy) dialogRef.current?.focus();
  }, [busy]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') onCancel();
      const dialog = dialogRef.current;
      if (!dialog || event.key !== 'Tab' || event.defaultPrevented ||
          event.altKey || event.ctrlKey || event.metaKey) return;

      // 只在边界接管 Tab，正文中的可操作元素仍按浏览器原有顺序遍历。
      const stops = Array.from(dialog.querySelectorAll<HTMLElement>('*')).filter(
        (el) => el.tabIndex >= 0 && !el.matches(':disabled') && !el.closest('[inert]') &&
          el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible',
      );
      const first = stops[0] ?? dialog;
      const last = stops.at(-1) ?? dialog;
      const active = document.activeElement;
      if (!stops.some((el) => el === active) || active === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [onCancel]);

  return (
    <div
      className="modal-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onCancel();
      }}
    >
      <div ref={dialogRef} tabIndex={-1} className="modal" role="dialog" aria-modal="true" aria-labelledby="confirm-title">
        <h2 id="confirm-title" className="modal-title">
          {title}
        </h2>
        <div className="modal-body">{children}</div>
        <div className="modal-actions">
          <button ref={cancelRef} type="button" className="Button Button-ghost" onClick={onCancel} disabled={busy}>
            取消
          </button>
          <button
            ref={confirmRef}
            type="button"
            className={danger ? 'Button Button-danger' : 'Button Button-primary'}
            onClick={onConfirm}
            disabled={busy}
          >
            {busy ? '执行中…' : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
