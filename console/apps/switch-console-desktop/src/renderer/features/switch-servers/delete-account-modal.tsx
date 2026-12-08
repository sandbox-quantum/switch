import { Button } from '@switch-console/chat-ui/primitives/button';
import {
  DialogContentArea,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@switch-console/chat-ui/primitives/dialog';
import { Input } from '@switch-console/chat-ui/primitives/input';
import { Label } from '@switch-console/chat-ui/primitives/label';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { observer } from 'mobx-react-lite';
import { useEffect, useRef, useState } from 'react';
import { toast } from 'sonner';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import type { BaseModalProps } from '@renderer/lib/modal/modal-provider';
import { appState } from '@renderer/lib/stores/app-state';
import { BUILD_FEATURE_FLAGS } from '@shared/core/feature-flags/feature-flags';
import type { StoppedForDeletedAccount } from '@shared/core/switch-servers/switch-servers';
import { navigateHome } from './home-target';
import { isSwitchCloudServer } from './switch-cloud-store';
import { switchServersStore } from './switch-servers-store';

/** How often a deletion still removing its cloud box is asked again, by
 * itself; when the dialog says it's taking longer than usual; and when it
 * stops asking and offers Try again, the account kept. The dashboard's
 * deletion uses the same three. */
export const WAIT_POLL_MS = 5_000;
export const WAIT_SLOW_MS = 3 * 60_000;
export const WAIT_LIMIT_MS = 10 * 60_000;

/** Where a deletion has got to, short of done (`deleted`). */
type Run = { state: 'idle' } | { state: 'waiting'; slow: boolean } | { state: 'stopped' };

type Args = { serverId: string; serverName: string; email: string; mode: 'delete' | 'reset' };

/**
 * Deleting your account on a server, confirmed by typing its email: an SSO
 * account has no password to ask for. Says what goes and what stays before,
 * and the server's own reason when it refuses. While the server removes the
 * account's cloud box first, it asks again by itself with a spinner, as the
 * dashboard does, and says so plainly rather than as a failure. Once it is
 * gone, a Switch Cloud server is taken out of Console (no account is left to
 * come back to) and the window goes home, which is the first-run pages when
 * nothing else is set up; for another server, "Start over" opens the
 * first-run pages, for whoever wants to come back as someone new.
 * `reset` is the dev-only variant that wipes a test account and everything it
 * owns on a server that allows it, then opens that server's sign-in page in the
 * first-run flow, where a new account starts.
 */
export const DeleteAccountModal = observer(function DeleteAccountModal({
  serverId,
  serverName,
  email,
  mode,
  onClose,
}: Args & BaseModalProps<void>) {
  const reset = mode === 'reset';
  const [typed, setTyped] = useState('');
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // What a reset still waits on (a cloud machine being torn down): not a
  // failure, so said plainly, and asking again carries on.
  const [waiting, setWaiting] = useState<string | null>(null);
  const [deleted, setDeleted] = useState<StoppedForDeletedAccount | null>(null);
  const [run, setRun] = useState<Run>({ state: 'idle' });
  const matches = typed.trim().toLowerCase() === email.toLowerCase();
  const server = switchServersStore.serverById(serverId);
  const cloud = server !== null && isSwitchCloudServer(server);
  // A Switch Cloud account deleted here: the server is taken out of Console
  // once, however the dialog closes.
  const cloudDeleted = useRef(false);
  const left = useRef(false);
  const leave = () => {
    if (left.current) return;
    left.current = true;
    void leaveDeletedCloudServer(serverId);
  };
  // A reset left waiting keeps the server reading as signed out; leaving the
  // dialog gives that up. A request still going holds it until it settles:
  // the account may be half gone, and the store ends the wait itself unless
  // the reset is left waiting.
  const inFlight = useRef(false);
  const closed = useRef(false);
  useEffect(
    () => () => {
      closed.current = true;
      if (!inFlight.current) void switchServersStore.abandonAccountEnding(serverId);
      if (cloudDeleted.current) leave();
    },
    // oxlint-disable-next-line react-hooks/exhaustive-deps -- `leave` reads only refs and `serverId`
    [serverId]
  );

  const confirm = async () => {
    if (!matches || deleting) return;
    setDeleting(true);
    setError(null);
    inFlight.current = true;
    try {
      if (reset) {
        const progress = await switchServersStore.resetTestAccount(serverId, typed.trim());
        if (!progress.finished) {
          setWaiting(
            `${progress.waiting ?? 'The reset is waiting on a cloud machine being removed.'} Ask again in a minute to finish it.`
          );
          return;
        }
        setWaiting(null);
        onboardingStore.forgetServer(serverId);
        startOnboardingOn(serverId);
        onClose();
        toast.success('Test account reset');
        return;
      }
      const confirmed = typed.trim();
      const started = Date.now();
      let removing = false;
      try {
        for (;;) {
          const progress = await switchServersStore.deleteAccount(serverId, confirmed);
          if (progress.finished) {
            // A first run saved for this server has no account left to carry on with.
            onboardingStore.forgetServer(serverId);
            cloudDeleted.current = cloud;
            // Closed while this last ask was out: the cleanup ran before it
            // finished, so the server is taken out here instead.
            if (closed.current && cloud) leave();
            setRun({ state: 'idle' });
            setDeleted(progress.stopped);
            return;
          }
          const waited = Date.now() - started;
          if (waited >= WAIT_LIMIT_MS) {
            setRun({ state: 'stopped' });
            return;
          }
          removing = true;
          setRun({ state: 'waiting', slow: waited >= WAIT_SLOW_MS });
          await new Promise((resolve) => setTimeout(resolve, WAIT_POLL_MS));
          if (closed.current) return;
        }
      } catch (cause) {
        if (removing) {
          // Failed while it waited (lost touch, or refused after all): the
          // account is kept, the server's words are shown, and Try again
          // carries on from where it got to.
          const { headline, detail } = describeFailure(cause, 'Could not reach the server.');
          setError(detail ?? headline);
          setRun({ state: 'stopped' });
          return;
        }
        throw cause;
      }
    } catch (cause) {
      // The server's refusal is already a sentence saying what to do first.
      const { headline, detail } = describeFailure(
        cause,
        reset ? 'Could not reset the test account.' : 'Could not delete your account.'
      );
      setError(detail ?? headline);
    } finally {
      inFlight.current = false;
      if (closed.current) void switchServersStore.abandonAccountEnding(serverId);
      setDeleting(false);
    }
  };

  if (deleted && cloud)
    return (
      <>
        <DialogHeader>
          <DialogTitle>Your account has been deleted</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p className="text-sm text-foreground-muted">
            Your cloud box and its files have been removed, and {email} no longer has an account on{' '}
            {serverName}. Thanks for using Switch. {serverName} is removed from Console when you
            close this. Files your agents kept on this computer stay in their folders.
          </p>
          <StoppedHere stopped={deleted} serverName={serverName} />
        </DialogContentArea>
        <DialogFooter>
          <Button
            onClick={() => {
              onClose();
              leave();
            }}
          >
            Done
          </Button>
        </DialogFooter>
      </>
    );

  if (deleted)
    return (
      <>
        <DialogHeader>
          <DialogTitle>Your account is deleted</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p className="text-sm text-foreground-muted">
            {email} no longer has an account on {serverName}. Signing in again with it creates a new
            one. Files your agents kept on this computer stay in their folders.
          </p>
          <StoppedHere stopped={deleted} serverName={serverName} />
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Close
          </Button>
          {BUILD_FEATURE_FLAGS.onboarding && (
            <Button
              onClick={() => {
                onClose();
                onboardingStore.rehearse();
                appState.navigation.navigate('noServer');
              }}
            >
              Start over
            </Button>
          )}
        </DialogFooter>
      </>
    );

  if (run.state === 'waiting')
    return (
      <>
        <DialogHeader>
          <DialogTitle>Deleting your account…</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <div role="status" className="flex items-start gap-3 py-1">
            <Spinner className="mt-0.5 size-4 shrink-0" />
            <p className="text-sm text-foreground-muted">
              {run.slow
                ? "Still removing your cloud box. This can take a few minutes. Nothing else is deleted until it's gone."
                : 'Removing your cloud box and its files first. This usually takes about a minute. You can keep this window open.'}
            </p>
          </div>
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Close
          </Button>
          <Button variant="destructive" disabled>
            <Spinner className="size-3.5" />
            Deleting…
          </Button>
        </DialogFooter>
      </>
    );

  if (run.state === 'stopped')
    return (
      <>
        <DialogHeader>
          <DialogTitle>We couldn't finish deleting your account</DialogTitle>
        </DialogHeader>
        <DialogContentArea className="pt-0">
          <p role="status" className="text-sm text-foreground-muted">
            Your account hasn't been deleted yet, because your cloud box isn't fully removed. Try
            again to finish. If it keeps happening, contact support.
          </p>
          {error && (
            <p role="alert" className="mt-2 text-sm text-destructive">
              {error}
            </p>
          )}
        </DialogContentArea>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={deleting}>
            Close
          </Button>
          <Button variant="destructive" onClick={() => void confirm()} disabled={deleting}>
            {deleting && <Spinner className="size-3.5" />}
            Try again
          </Button>
        </DialogFooter>
      </>
    );

  return (
    <>
      <DialogHeader>
        <DialogTitle>
          {reset
            ? `Reset the test account on ${serverName}?`
            : `Delete your account on ${serverName}?`}
        </DialogTitle>
      </DialogHeader>
      <DialogContentArea className="gap-4 pt-0">
        <div className="space-y-2 text-sm text-foreground-muted">
          <p>This can't be undone.</p>
          {reset ? (
            <ul className="list-disc space-y-1 pl-5">
              <li>For test accounts only.</li>
              <li>
                Everything this account has on {serverName} is wiped: messaging and Slack installs
                are disconnected, and its agents, machines, rooms, workspace, organization and user
                are deleted.
              </li>
            </ul>
          ) : (
            <ul className="list-disc space-y-1 pl-5">
              <li>
                Your agents, the machines you connected, and your templates, references, documents
                and packages are deleted.
              </li>
              <li>
                Rooms you created stay, for the rest of the workspace. Your private chats are
                archived.
              </li>
              <li>A workspace only you are in is left empty.</li>
            </ul>
          )}
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="delete-account-email">
            Type <span className="font-medium text-foreground">{email}</span> to confirm
          </Label>
          <Input
            id="delete-account-email"
            autoComplete="off"
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') void confirm();
            }}
          />
        </div>
        {waiting && !error && (
          <p role="status" className="text-sm text-foreground-muted">
            {waiting}
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </DialogContentArea>
      <DialogFooter>
        <Button variant="outline" onClick={onClose} disabled={deleting}>
          Cancel
        </Button>
        <Button
          variant="destructive"
          onClick={() => void confirm()}
          disabled={!matches || deleting}
        >
          {deleting && <Spinner className="size-3.5" />}
          {reset ? 'Reset test account' : 'Delete my account'}
        </Button>
      </DialogFooter>
    </>
  );
});

/**
 * What this computer stopped for the deleted account: its agents were deleted
 * on the server, so left running they would only retry with credentials that
 * no longer exist. Nothing here was deleted, which is said too.
 */
function StoppedHere({
  stopped,
  serverName,
}: {
  stopped: StoppedForDeletedAccount;
  serverName: string;
}) {
  if (
    stopped.stopped.length === 0 &&
    stopped.failed.length === 0 &&
    stopped.unconfirmed.length === 0 &&
    !stopped.machine &&
    stopped.machineLeftRunning === null
  )
    return null;
  return (
    <div className="mt-3 space-y-2 text-sm text-foreground-muted">
      {stopped.stopped.length > 0 && (
        <p>
          Stopped on this computer, since {serverName} deleted them with your account:{' '}
          <span className="text-foreground">{stopped.stopped.join(', ')}</span>. They stay in
          Console, with their folders and chats, until you remove them.
        </p>
      )}
      {stopped.machine && <p>This computer no longer runs managed agents for {serverName}.</p>}
      {(stopped.unconfirmed.length > 0 || stopped.machineLeftRunning === 'unconfirmed') && (
        <div role="status" className="text-amber-600 dark:text-amber-500">
          {stopped.unconfirmed.length > 0 && (
            <p>
              Still running, because {serverName} could not be asked whether they were yours:{' '}
              <span className="font-medium">{stopped.unconfirmed.join(', ')}</span>. If they were,
              they no longer work; stop or remove them from their pages.
            </p>
          )}
          {stopped.machineLeftRunning === 'unconfirmed' && (
            <p>
              This computer still runs managed agents for {serverName}, because it could not be
              asked whose device this computer is. If it was yours, it no longer works; turn it off
              in Settings → Devices.
            </p>
          )}
        </div>
      )}
      {stopped.machineLeftRunning === 'another_account' && (
        <p>
          This computer still runs managed agents for {serverName}: another account added it as a
          device.
        </p>
      )}
      {stopped.failed.length > 0 && (
        <div role="alert" className="text-destructive">
          <p>Could not stop these now:</p>
          <ul className="list-disc pl-5">
            {stopped.failed.map((failure) => (
              <li key={failure.name}>
                {failure.name}: {failure.error}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/**
 * Take a Switch Cloud server whose account was just deleted out of Console,
 * then go home: the first-run pages when nothing else is set up here (the
 * shell draws them for an empty install), otherwise the remaining server's
 * Home. A removal that failed leaves the server listed, signed out, with the
 * store's error banner saying so.
 */
async function leaveDeletedCloudServer(serverId: string): Promise<void> {
  try {
    await switchServersStore.removeServerAfterAccountDeleted(serverId);
  } catch {
    // Reading whether Console is empty failed: the server is gone or still
    // listed, and the home view works out which.
  } finally {
    navigateHome();
  }
}

/**
 * Put the window on the first-run sign-in page for a server whose account was
 * just wiped: the server stays added and signed out, so a new account starts there.
 */
function startOnboardingOn(serverId: string): void {
  const server = switchServersStore.serverById(serverId);
  if (server === null) throw new Error('The reset server is no longer in the server list.');
  onboardingStore.connected(server, isSwitchCloudServer(server) ? 'cloud' : 'external', false);
  appState.navigation.navigate('noServer');
}
