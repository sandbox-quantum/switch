import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { type ReactNode, useState } from 'react';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { useCloseGuard } from '@renderer/lib/modal/use-close-guard';
import { ConfirmButton } from '@renderer/lib/ui/confirm-button';

export type ConfirmActionDialogArgs = {
  title: string;
  description: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  variant?: 'destructive' | 'default';
  /**
   * The work confirming starts. The dialog stays open, and can't be closed,
   * until it settles, with `pendingLabel` on the confirm button. It closes
   * either way, so `run` reports its own failure where the person will see it.
   */
  run?: () => Promise<void>;
  pendingLabel?: string;
};

type Props = BaseModalProps<void> & ConfirmActionDialogArgs;

export function ConfirmActionDialog({
  title,
  description,
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  variant = 'destructive',
  run,
  pendingLabel,
  onSuccess,
  onClose,
}: Props) {
  const [running, setRunning] = useState(false);
  useCloseGuard(running);
  const confirm = () => {
    if (!run) {
      onSuccess();
      return;
    }
    setRunning(true);
    void run()
      .catch(() => undefined)
      .then(() => onSuccess());
  };
  return (
    <>
      <DialogHeader showCloseButton={false}>
        <DialogTitle>{title}</DialogTitle>
      </DialogHeader>
      <DialogContentArea className="pt-0">
        {typeof description === 'string' ? <p>{description}</p> : description}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose} disabled={running}>
          {cancelLabel}
        </Button>
        <ConfirmButton variant={variant} onClick={confirm} disabled={running}>
          {running ? (pendingLabel ?? confirmLabel) : confirmLabel}
        </ConfirmButton>
      </DialogFooter>
    </>
  );
}
