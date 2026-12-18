import { CircleAlert } from 'lucide-react';
import { type ReactNode, useState } from 'react';
import { type ModelProvider, modelProviderLabel } from '../model/model-key-login';
import { Button } from '../primitives/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';
import { Spinner } from '../primitives/spinner';

/**
 * Asks before a provider's login is taken off a machine: its agents there stop
 * until the provider is given a login again, or move to a box model login that
 * fits it, and a key still works at the provider until it is revoked there.
 * The login is removed only once confirmed; a failure keeps the dialog open,
 * saying so.
 */
export function RemoveProviderLoginDialog({
  open,
  title,
  description,
  remove,
  onClose,
}: {
  open: boolean;
  title: string;
  description: ReactNode;
  /** Takes the login off the machine. */
  remove: () => Promise<void>;
  onClose: () => void;
}) {
  const [removing, setRemoving] = useState(false);
  const [failed, setFailed] = useState(false);
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next && !removing) onClose();
      }}
    >
      <DialogContent>
        <DialogHeader showCloseButton={!removing}>
          <DialogTitle>{title}</DialogTitle>
        </DialogHeader>
        <div className="space-y-2 px-6 pb-6">
          <DialogDescription>{description}</DialogDescription>
          <div aria-live="polite">
            {failed && (
              <p className="flex items-start gap-1.5 text-xs text-destructive">
                <CircleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden />
                <span>We couldn’t remove the login just now. Try again in a moment.</span>
              </p>
            )}
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" disabled={removing} onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="destructive"
            disabled={removing}
            onClick={() => {
              setRemoving(true);
              setFailed(false);
              remove().then(
                () => {
                  setRemoving(false);
                  onClose();
                },
                () => {
                  setRemoving(false);
                  setFailed(true);
                }
              );
            }}
          >
            {removing && <Spinner className="size-3.5" />}
            Remove login
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/**
 * What removing `providerName`'s login from `machineName` does, for the dialog
 * above: its agents switch to the box model login that takes over
 * (`takeover`, `boxLoginTakeover`), or stop where none does.
 */
export function removeLoginDescription(
  providerName: string,
  machineName: string,
  takeover: ModelProvider | null = null
): string {
  const effect = takeover
    ? `${providerName} agents on ${machineName} switch to the box’s ${modelProviderLabel(takeover)} login. `
    : `${providerName} agents on ${machineName} stop working until you give it a login again. `;
  return (
    effect +
    `This doesn’t delete an API key or sign you out at the provider; revoke it there if it may have leaked.`
  );
}

/**
 * What Remove does when Switch gave `providerName` a login beside a sign-in
 * `machineName` keeps for it and uses (Antigravity's Google sign-in on Switch
 * Cloud): it takes back only the login Switch gave, which nothing is using.
 */
export function removeGivenLoginDescription(providerName: string, machineName: string): string {
  return (
    `This takes back the login Switch gave ${providerName}, which it isn’t using. ` +
    `${providerName} keeps its own sign-in on ${machineName}, so its agents keep working; Remove again to sign that out.`
  );
}

/** Why a sign-in made on the machine itself can't be removed through Switch, and how to sign out of it. */
export function localSignInDetail(machineName: string): string {
  return `Signed in on ${machineName} itself, so Switch can’t remove it. Sign out with the provider’s own CLI there.`;
}
