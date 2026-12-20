import { Check, Circle, CircleAlert, LoaderCircle } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import {
  type CloudUpdateOutcome,
  type CloudUpdateRequest,
  type CloudVersion,
  DONE_SHOWN_MS,
  failedText,
  offersTryAgain,
  REFUSAL_TEXT,
  UNKNOWN_VERSION,
  UNREACHABLE_TEXT,
  updateAvailableText,
  upToDateText,
  updateUnderway,
  updateView,
} from '../model/cloud-update';
import { cn } from '../model/cn';
import { Button } from '../primitives/button';
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogContentArea,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '../primitives/dialog';

/**
 * Where the section sits: `card` stacks everything (a device's card), `panel`
 * puts its buttons at the right (a wide card on a device's page).
 */
export type CloudUpdateLayout = 'card' | 'panel';

/** The warning style: an outline and the warning colour, never colour alone. */
const WARNING_BUTTON =
  'border-foreground-warning bg-background text-foreground-warning hover:bg-background-warning hover:text-foreground-warning';

/** What the done toast says, by the release it now runs where Switch has a name for it. */
export function doneToastText(release: string | null): string {
  return release === null ? 'Your cloud device is updated.' : `Your cloud device is on ${release}.`;
}

/**
 * A Switch Cloud device's version and updating it now, from the version the
 * machines list gives its machine. `start` asks the server; `onChanged` reads
 * the list again once it has answered; `notify` shows a toast.
 */
export function CloudUpdateSection({
  version,
  sleeping,
  layout,
  start,
  onChanged,
  notify,
}: {
  version: CloudVersion;
  sleeping: boolean;
  layout: CloudUpdateLayout;
  start: (request: CloudUpdateRequest) => Promise<CloudUpdateOutcome>;
  onChanged: () => void;
  notify: (text: string) => void;
}) {
  // The version the server answered with, until the list is read again.
  const [answered, setAnswered] = useState<CloudVersion | null>(null);
  useEffect(() => setAnswered(null), [version]);
  const shownVersion = answered ?? version;
  const update = shownVersion.update;

  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  // A refusal said once the update has moved on is stale: it goes with the change.
  const updateStateNow = update?.state ?? null;
  useEffect(() => setProblem(null), [updateStateNow]);
  // Set when Switch chose to wait for an agent that began replying after the person chose "now".
  const [downgraded, setDowngraded] = useState(false);
  useEffect(() => {
    if (update?.state !== 'waiting') setDowngraded(false);
  }, [update?.state]);

  // "Up to date" (or "Latest") with a toast once an update this page followed finishes.
  const doneKey = update?.state === 'done' ? update.started_at : null;
  const [doneOver, setDoneOver] = useState<string | null>(null);
  useEffect(() => {
    if (doneKey === null) return;
    const timer = setTimeout(() => setDoneOver(doneKey), DONE_SHOWN_MS);
    return () => clearTimeout(timer);
  }, [doneKey]);
  const wasUnderway = useRef(updateUnderway(shownVersion));
  useEffect(() => {
    const underway = updateUnderway(shownVersion);
    if (wasUnderway.current && update?.state === 'done' && !update.was_asleep)
      notify(doneToastText(shownVersion.current));
    wasUnderway.current = underway;
  }, [shownVersion, update, notify]);

  const send = async (request: CloudUpdateRequest) => {
    setPending(true);
    setProblem(null);
    try {
      const outcome = await start({ ...request, target: shownVersion.target });
      if (outcome.kind === 'started') {
        setAnswered(outcome.version);
        setDowngraded(outcome.downgraded);
      } else {
        setProblem(REFUSAL_TEXT[outcome.refusal]);
      }
    } catch {
      setProblem(UNREACHABLE_TEXT);
    } finally {
      setPending(false);
      setConfirming(false);
      onChanged();
    }
  };

  const view = updateView(shownVersion, sleeping, doneKey !== null && doneOver !== doneKey);
  const current = shownVersion.current;
  // The update names where it's going even once the device's own target has gone (mid-start).
  // Null where Switch has no name for it: then the words name none.
  const target = update?.target ?? shownVersion.target ?? null;
  // "Version: 0.4.0 · Up to date", or with no name for the release "Version: Latest".
  // Nothing at all with neither: the words around it say how it stands.
  const versionLine = (status: string | null) =>
    current === null ? (
      status !== null && <p className="text-[13px] text-foreground">Version: {status}</p>
    ) : (
      <p className="text-[13px] text-foreground">
        Version: {current}
        {status && <span className="text-[var(--fg-dim)]"> · {status}</span>}
      </p>
    );
  // An update is on offer, or the rollout names one this device is behind.
  const available =
    shownVersion.update_available || shownVersion.target !== null
      ? updateAvailableText(shownVersion.target)
      : null;
  // An asleep device has no choice to make: it's moved without waking.
  const press = () =>
    sleeping ? void send({ mode: 'now', seen_busy: false }) : setConfirming(true);
  const updateButton = (label: string) => (
    <Button size="sm" variant="outline" disabled={pending} onClick={press}>
      {label}
    </Button>
  );
  const busyCount = shownVersion.busy_agents;
  // Only its owner changes an update under way; anyone else sees how it goes.
  const mayAct = shownVersion.can_update;
  const steps = (step: 'waiting' | 'restarting' | 'starting') => (
    <div role="status" aria-live="polite" className="space-y-1.5">
      <p className="text-[13px] font-medium text-foreground">
        {target === null ? 'Updating' : `Updating to ${target}`}
      </p>
      <ol className="space-y-1 text-[13px]">
        <Step state={step === 'waiting' ? 'active' : 'done'}>
          {busyCount > 0
            ? `Waiting for ${busyCount} ${busyCount === 1 ? 'agent' : 'agents'} to finish replying`
            : 'Waiting for agents to finish replying'}
        </Step>
        <Step state={step === 'restarting' ? 'active' : step === 'starting' ? 'done' : 'todo'}>
          Restarting, a few minutes
        </Step>
        <Step state={step === 'starting' ? 'active' : 'todo'}>
          Starting on {target ?? 'the new version'}
        </Step>
      </ol>
    </div>
  );

  let body: ReactNode;
  let actions: ReactNode = null;
  switch (view.kind) {
    case 'current':
      body = versionLine(upToDateText(current));
      break;
    case 'version':
      // Not up to date, nor behind a version on offer: the list doesn't say which.
      body = versionLine(current === null ? UNKNOWN_VERSION : null);
      break;
    case 'held-back':
      body = (
        <>
          {versionLine(null)}
          <p role="status" className="text-[13px] text-foreground">
            This version didn't start on your cloud device, so it's staying on{' '}
            {current ?? 'its current version'}. It will update once a fixed version is out.
          </p>
        </>
      );
      break;
    case 'on-hold':
      body = versionLine('An update is on hold');
      break;
    case 'available':
    case 'asleep':
      body = versionLine(available);
      if (view.canUpdate) actions = updateButton('Update now');
      break;
    case 'asleep-moving':
      body = (
        <>
          {versionLine(null)}
          <p role="status" className="flex items-center gap-2 text-[13px] text-foreground">
            <LoaderCircle
              aria-hidden
              className="size-4 text-[var(--fg-dim)] motion-safe:animate-spin"
            />
            {target === null
              ? 'Updating while it sleeps…'
              : `Updating to ${target} while it sleeps…`}
          </p>
        </>
      );
      break;
    case 'asleep-queued':
      body = (
        <>
          {versionLine(null)}
          <p role="status" className="flex items-center gap-2 text-[13px] text-foreground">
            <Check aria-hidden className="size-4 text-foreground-success" />
            Ready: it wakes on {target ?? 'the new version'} next time.
          </p>
        </>
      );
      break;
    case 'waiting':
      body = (
        <>
          {view.lateReply ? (
            <p role="status" className="text-[13px] text-foreground">
              A reply started after you pressed Update now, so it will update when that reply is
              done. Press Update now instead to stop it too.
            </p>
          ) : (
            (view.downgraded || downgraded) && (
              <p role="status" className="text-[13px] text-foreground">
                An agent started replying, so it will update when it's done.
              </p>
            )
          )}
          {steps('waiting')}
          {mayAct && (
            <p className="text-[12px] text-[var(--fg-dim)]">
              <WarningLink
                disabled={pending}
                onClick={() => void send({ mode: 'now', seen_busy: true })}
              >
                Update now instead
              </WarningLink>{' '}
              · {busyCount === 1 ? 'stops its reply' : 'stops their replies'}
            </p>
          )}
        </>
      );
      break;
    case 'still-busy':
      body = (
        <>
          {steps('waiting')}
          {/* The words on a line of their own; the buttons beside them only where there's room. */}
          <div className="@container rounded-md bg-background-warning px-3 py-2">
            <div className="flex flex-col gap-2 @[26rem]:flex-row @[26rem]:items-center">
              <div role="status" className="min-w-0 flex-1">
                <p className="text-[13px] font-medium text-foreground">Agents are still busy</p>
                <p className="text-[12px] text-[var(--fg-dim)]">
                  After 30 minutes. Nothing has changed yet.
                </p>
              </div>
              {mayAct && (
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={pending}
                    onClick={() =>
                      void send({ mode: 'when_idle', seen_busy: true, keep_waiting: true })
                    }
                  >
                    Keep waiting
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    className={WARNING_BUTTON}
                    disabled={pending}
                    onClick={() => void send({ mode: 'now', seen_busy: true })}
                  >
                    Update now
                  </Button>
                </div>
              )}
            </div>
          </div>
        </>
      );
      break;
    case 'steps':
      body = steps(view.step);
      break;
    case 'done':
      body = <div role="status">{versionLine(upToDateText(current))}</div>;
      break;
    case 'failed': {
      const quiet = view.reason === 'newer_testing';
      body = (
        <>
          {view.reason !== 'rollback_failed' && versionLine(quiet ? null : available)}
          <div role="alert" className="flex items-start gap-2">
            <CircleAlert
              aria-hidden
              className={cn(
                'mt-0.5 size-4 shrink-0',
                quiet ? 'text-[var(--fg-dim)]' : 'text-foreground-error'
              )}
            />
            <p className="text-[13px] text-foreground">{failedText(view.reason, current)}</p>
          </div>
        </>
      );
      if (view.canUpdate && offersTryAgain(view.reason))
        actions = (
          <Button size="sm" variant="outline" disabled={pending} onClick={press}>
            Try again
          </Button>
        );
      break;
    }
  }

  return (
    // A click or key here, its dialog's included, is not one on the card around it.
    <div
      data-testid="cloud-update"
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => e.stopPropagation()}
      className={cn(
        'border-t-[0.5px] border-border pt-3',
        layout === 'panel' ? 'flex items-start gap-3' : 'space-y-2'
      )}
    >
      <div className="min-w-0 flex-1 space-y-1.5">
        {body}
        {problem && (
          <p role="alert" className="text-[12px] text-foreground-error">
            {problem}
          </p>
        )}
      </div>
      {actions && (
        <div
          className={cn(
            'flex flex-wrap items-center gap-2',
            layout === 'panel' && 'shrink-0 justify-end'
          )}
        >
          {actions}
        </div>
      )}
      <ConfirmUpdate
        open={confirming}
        onOpenChange={setConfirming}
        busyAgents={busyCount}
        target={target}
        pending={pending}
        send={(request) => void send(request)}
      />
    </div>
  );
}

/** A button that reads as a link, in the warning colour, for stopping replies. */
function WarningLink({
  children,
  disabled,
  onClick,
}: {
  children: ReactNode;
  disabled: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className="cursor-pointer text-[13px] text-foreground-warning underline underline-offset-2 disabled:cursor-default disabled:opacity-50"
    >
      {children}
    </button>
  );
}

function Step({ state, children }: { state: 'done' | 'active' | 'todo'; children: ReactNode }) {
  return (
    <li
      className={cn(
        'flex items-center gap-2',
        state === 'active' && 'text-foreground',
        state === 'done' && 'text-foreground-muted',
        state === 'todo' && 'text-[var(--fg-dim)]'
      )}
    >
      {state === 'done' ? (
        <Check aria-label="Done" className="size-4 text-foreground-success" />
      ) : state === 'active' ? (
        <>
          <LoaderCircle
            aria-label="In progress"
            className="size-4 motion-safe:animate-spin motion-reduce:hidden"
          />
          <span
            aria-hidden
            className="hidden size-2 rounded-full bg-foreground motion-reduce:inline-block"
          />
        </>
      ) : (
        <Circle aria-label="Not started" className="size-3.5" />
      )}
      {children}
    </li>
  );
}

/**
 * Asking before an update. With agents mid-reply the person chooses between
 * waiting for them (the safe choice, focused) and stopping them; with none,
 * there is one way to go.
 */
function ConfirmUpdate({
  open,
  onOpenChange,
  busyAgents,
  target,
  pending,
  send,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  busyAgents: number;
  target: string | null;
  pending: boolean;
  send: (request: CloudUpdateRequest) => void;
}) {
  const busy = busyAgents > 0;
  const primary = useRef<HTMLButtonElement>(null);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent initialFocus={primary}>
        <DialogHeader>
          <DialogTitle>
            {target === null
              ? 'Update your cloud device?'
              : `Update your cloud device to ${target}?`}
          </DialogTitle>
        </DialogHeader>
        <DialogContentArea>
          {busy ? (
            <div className="space-y-3 text-[13px]">
              <DialogDescription>
                {busyAgents === 1 ? '1 agent is' : `${busyAgents} agents are`} replying right now.
              </DialogDescription>
              <div>
                <p className="font-medium text-foreground">Update when agents finish</p>
                <p className="text-foreground-muted">
                  {busyAgents === 1
                    ? 'We wait for its reply to finish, then restart. It takes a few minutes.'
                    : 'We wait for their replies to finish, then restart. It takes a few minutes.'}
                </p>
              </div>
              <div>
                <p className="font-medium text-foreground-warning">Update now</p>
                <p className="text-foreground-muted">
                  {busyAgents === 1
                    ? 'Its reply stops and your cloud device restarts, which takes a few minutes. A stopped reply is marked as interrupted in chat.'
                    : 'Their replies stop and your cloud device restarts, which takes a few minutes. Stopped replies are marked as interrupted in chat.'}
                </p>
              </div>
              <p className="text-[12px] text-[var(--fg-dim)]">
                Messages sent during the restart are answered once it's back.
              </p>
            </div>
          ) : (
            <DialogDescription>
              It restarts on the new version, which takes a few minutes. Your agents start again by
              themselves, and messages sent meanwhile are answered once it's back.
            </DialogDescription>
          )}
        </DialogContentArea>
        <DialogFooter>
          <DialogClose render={<Button variant="ghost" size="sm" />}>Cancel</DialogClose>
          {busy ? (
            <>
              <Button
                size="sm"
                variant="outline"
                className={WARNING_BUTTON}
                disabled={pending}
                onClick={() => send({ mode: 'now', seen_busy: true })}
              >
                Update now
              </Button>
              <Button
                ref={primary}
                size="sm"
                disabled={pending}
                onClick={() => send({ mode: 'when_idle', seen_busy: true })}
              >
                Update when agents finish
              </Button>
            </>
          ) : (
            <Button
              ref={primary}
              size="sm"
              disabled={pending}
              onClick={() => send({ mode: 'now', seen_busy: false })}
            >
              Update now
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
