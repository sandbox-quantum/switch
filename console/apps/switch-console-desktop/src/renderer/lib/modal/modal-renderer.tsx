import { Dialog as DialogPrimitive } from '@base-ui/react/dialog';
import { Dialog, DialogOverlay, DialogPortal } from '@switch-console/chat-ui/primitives/dialog';
import { reaction } from 'mobx';
import { observer } from 'mobx-react-lite';
import { useCallback, useEffect, useRef } from 'react';
import {
  modalRegistry,
  type ModalPosition,
  type ModalRegistryEntry,
  type ModalSize,
} from '@renderer/app/modal-registry';
import { cn } from '@renderer/utils/utils';
import { shouldCloseModalOnDismiss } from './dismissal';
import { modalStore } from './modal-store';

const SIZE_CLASSES: Record<ModalSize, string> = {
  xs: 'sm:max-w-xs',
  sm: 'sm:max-w-sm',
  md: 'sm:max-w-lg',
  lg: 'sm:max-w-2xl',
};

const POSITION_CLASSES: Record<ModalPosition, string> = {
  center: 'top-1/2 -translate-y-1/2',
  top: 'top-[15%] translate-y-0',
};

export const ModalRenderer = observer(function ModalRenderer() {
  const entry = (
    modalStore.activeModalId
      ? modalRegistry[modalStore.activeModalId as keyof typeof modalRegistry]
      : null
  ) as ModalRegistryEntry | null;
  // oxlint-disable-next-line typescript/no-explicit-any
  const Component = entry?.component as React.ComponentType<any> | undefined;

  // Preserve the last rendered content and entry config so the close animation plays with the
  // correct dimensions and full content rather than collapsing while the popup fades out.
  // oxlint-disable-next-line typescript/no-explicit-any
  const lastComponentRef = useRef<React.ComponentType<any> | null>(null);
  const lastArgsRef = useRef<Record<string, unknown> | null>(null);
  const lastEntryRef = useRef<ModalRegistryEntry | null>(null);
  const lastOpenCountRef = useRef(0);

  if (modalStore.isOpen && Component && modalStore.activeModalArgs) {
    lastComponentRef.current = Component;
    lastArgsRef.current = modalStore.activeModalArgs;
    lastEntryRef.current = entry;
    lastOpenCountRef.current = modalStore.openCount;
  }

  const DisplayComponent = lastComponentRef.current;
  const displayArgs = lastArgsRef.current;
  const displayEntry = lastEntryRef.current;
  // The content stays mounted while the popup animates out, so a modal opened
  // straight after another closes would reuse that instance and its state when
  // it is the same component: the second of two queued consent asks opened
  // already "Allowing…" (CHOO-4818). Keying on the open count remounts it.
  const displayKey = lastOpenCountRef.current;

  const handleOpenChange = (
    open: boolean,
    eventDetails: DialogPrimitive.Root.ChangeEventDetails
  ) => {
    if (!open && modalStore.isOpen) {
      const shouldClose = shouldCloseModalOnDismiss({
        reason: eventDetails.reason,
        closeGuardActive: modalStore.closeGuardActive,
        dismissOnOutsideClick: entry?.dismissOnOutsideClick !== false,
      });
      if (shouldClose) modalStore.closeModal();
    }
  };

  const popupRef = useRef<HTMLDivElement>(null);

  // Restore focus to the element captured by modalStore.setModal when the modal closes.
  useEffect(
    () =>
      reaction(
        () => modalStore.isOpen,
        (isOpen) => {
          if (!isOpen && modalStore.previousFocus) {
            const el = modalStore.previousFocus;
            modalStore.previousFocus = null;
            requestAnimationFrame(() => {
              if (el.isConnected) el.focus();
            });
          }
        }
      ),
    []
  );

  const initialFocus = useCallback(() => {
    const target = popupRef.current?.querySelector<HTMLElement>('[data-autofocus]');
    if (!target) return true;
    if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement) {
      requestAnimationFrame(() => target.select());
    }
    return target;
  }, []);

  return (
    <Dialog open={modalStore.isOpen} onOpenChange={handleOpenChange}>
      <DialogPortal>
        <DialogOverlay />
        <DialogPrimitive.Popup
          ref={popupRef}
          finalFocus={false}
          initialFocus={initialFocus}
          data-slot="dialog-content"
          onKeyDownCapture={(e) => {
            if ((e.metaKey || e.ctrlKey || e.altKey) && e.key === 'Enter') {
              e.preventDefault();
            }
          }}
          className={cn(
            // `no-drag`: the popup portals to `document.body`, so a view's
            // `-webkit-app-region: drag` rect stays live underneath it and would
            // otherwise swallow pointer-down. See the DialogOverlay docblock.
            'fixed left-1/2 z-50 flex max-h-[calc(100dvh-2rem)] w-full max-w-[calc(100%-2rem)] -translate-x-1/2 flex-col overflow-hidden rounded-xl bg-background-quaternary text-sm ring-1 ring-foreground/10 duration-100 outline-none [-webkit-app-region:no-drag] data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95 data-closed:animate-out data-closed:fade-out-0 data-closed:zoom-out-95',
            POSITION_CLASSES[displayEntry?.position ?? 'center'],
            SIZE_CLASSES[displayEntry?.size ?? 'md']
          )}
        >
          {DisplayComponent && displayArgs ? (
            <DisplayComponent key={displayKey} {...displayArgs} />
          ) : null}
        </DialogPrimitive.Popup>
      </DialogPortal>
    </Dialog>
  );
});
