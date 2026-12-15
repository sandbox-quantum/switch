import { Check, Circle, CircleAlert, CircleCheck, LoaderCircle } from 'lucide-react';
import { type ReactNode, useEffect, useState } from 'react';
import {
  type CloudUpdateOutcome,
  type CloudUpdateRequest,
  type CloudVersion,
  DONE_SHOWN_MS,
  REFUSAL_TEXT,
  releaseName,
  UNREACHABLE_TEXT,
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

/**
 * A Switch Cloud device's version and updating it now, from the version the
 * machines list gives its machine. `start` asks the server; `onChanged` reads
 * the list again once it has answered.
 */
export function CloudUpdateSection({
  version,
  sleeping,
  layout,
  start,
  onChanged,
}: {
  version: CloudVersion;
  sleeping: boolean;
  layout: CloudUpdateLayout;
  start: (request: CloudUpdateRequest) => Promise<CloudUpdateOutcome>;
  onChanged: () => void;
}) {
  // The version the server answered with, until the list is read again.
  const [answered, setAnswered] = useState<CloudVersion | null>(null);
  useEffect(() => setAnswered(null), [version]);
  const shownVersion = answered ?? version;
  const update = shownVersion.update;

  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  // Set when Switch chose to wait for an agent that began replying after the person chose "now".
  const [downgraded, setDowngraded] = useState(false);
  useEffect(() => {
    if (update?.state !== 'waiting') setDowngraded(false);
  }, [update?.state]);

  // "Updated" shows for a while after an update finishes, then the usual view.
  const doneKey = update?.state === 'done' ? update.started_at : null;
  const [doneOver, setDoneOver] = useState<string | null>(null);
  useEffect(() => {
    if (doneKey === null) return;
    const timer = setTimeout(() => setDoneOver(doneKey), DONE_SHOWN_MS);
    return () => clearTimeout(timer);
  }, [doneKey]);

  const send = async (request: CloudUpdateRequest) => {
    setPending(true);
    setProblem(null);
    try {
      const outcome = await start(request);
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
  const current = releaseName(shownVersion.current);
  const target = shownVersion.target ?? 'a new version';
  const versionLine = (offered: boolean) => (
    <p className="text-[13px] text-foreground">
      Version {current}
      {offered && ` · ${target} is available`}
    </p>
  );
  const updateButton = (label: string) => (
    <Button size="sm" disabled={pending} onClick={() => setConfirming(true)}>
      {label}
    </Button>
  );

  let body: ReactNode;
  let actions: ReactNode = null;
  switch (view.kind) {
    case 'current':
      body = (
        <p className="text-[13px] text-foreground">
          Version {current} <span className="text-[var(--fg-dim)]">· Up to date</span>
        </p>
      );
      break;
    case 'available':
      body = view.canUpdate ? (
        <>
          {versionLine(true)}
          <Dim>It updates on its own within 2 days.</Dim>
        </>
      ) : (
        versionLine(false)
      );
      if (view.canUpdate) actions = updateButton('Update');
      break;
    case 'asleep':
      body = view.canUpdate ? (
        <>
          {versionLine(true)}
          <Dim>Asleep. Update it now and it wakes on {target} next time.</Dim>
        </>
      ) : (
        versionLine(false)
      );
      if (view.canUpdate) actions = updateButton('Update');
      break;
    case 'asleep-queued':
      body = (
        <>
          {versionLine(true)}
          <p role="status" className="flex items-center gap-2 text-[13px] text-foreground">
            <Check aria-hidden className="size-4 text-foreground-success" />
            Ready: it wakes on {target} next time.
          </p>
        </>
      );
      break;
    case 'waiting':
      body = (
        <>
          {versionLine(true)}
          <p role="status" className="flex items-center gap-2 text-[13px] text-foreground">
            <LoaderCircle aria-hidden className="size-4 animate-spin text-[var(--fg-dim)]" />
            {downgraded
              ? "An agent started replying, so it will update when it's done."
              : 'Waiting for agents to finish…'}
          </p>
        </>
      );
      actions = (
        <TextButton disabled={pending} onClick={() => void send({ mode: 'now', seen_busy: true })}>
          Update now instead
        </TextButton>
      );
      break;
    case 'still-busy':
      body = (
        <>
          {versionLine(true)}
          <p role="status" className="text-[13px] font-medium text-foreground-warning">
            Agents are still busy
          </p>
          <Dim>Update now to stop their replies, or keep waiting for them to finish.</Dim>
        </>
      );
      actions = (
        <>
          <Button
            size="sm"
            variant="outline"
            disabled={pending}
            onClick={() => void send({ mode: 'when_idle', seen_busy: true, keep_waiting: true })}
          >
            Keep waiting
          </Button>
          <Button
            size="sm"
            variant="destructive"
            disabled={pending}
            onClick={() => void send({ mode: 'now', seen_busy: true })}
          >
            Update now
          </Button>
        </>
      );
      break;
    case 'steps':
      body = (
        <div role="status" className="space-y-1.5">
          <p className="text-[13px] font-medium text-foreground">
            Updating to {target}…
            <span className="font-normal text-[var(--fg-dim)]"> · About a minute</span>
          </p>
          <ol className="space-y-1 text-[13px]">
            <Step state="done">Waiting for agents to finish</Step>
            <Step state={view.step === 'restarting' ? 'active' : 'done'}>Restarting</Step>
            <Step state={view.step === 'starting' ? 'active' : 'todo'}>Starting on {target}</Step>
          </ol>
        </div>
      );
      break;
    case 'done':
      body = (
        <>
          <div role="status" className="flex items-start gap-2">
            <CircleCheck aria-hidden className="mt-0.5 size-4 shrink-0 text-foreground-success" />
            <div>
              <p className="text-[13px] font-medium text-foreground">Up to date · {current}</p>
              <Dim>Your agents are back.</Dim>
            </div>
          </div>
        </>
      );
      break;
    case 'failed':
      body = (
        <>
          {versionLine(view.canUpdate)}
          <div role="alert" className="flex items-start gap-2">
            <CircleAlert aria-hidden className="mt-0.5 size-4 shrink-0 text-foreground-error" />
            <div>
              <p className="text-[13px] text-foreground-error">The update didn't finish.</p>
              <Dim>Your cloud device is back on {current} and your agents are running.</Dim>
            </div>
          </div>
        </>
      );
      if (view.canUpdate)
        actions = (
          <Button
            size="sm"
            variant="outline"
            disabled={pending}
            onClick={() => setConfirming(true)}
          >
            Try again
          </Button>
        );
      break;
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
      <div className="min-w-0 flex-1 space-y-1">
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
        busyAgents={shownVersion.busy_agents}
        sleeping={sleeping}
        target={target}
        pending={pending}
        send={(request) => void send(request)}
      />
    </div>
  );
}

function Dim({ children }: { children: ReactNode }) {
  return <p className="text-[12px] text-[var(--fg-dim)]">{children}</p>;
}

/** A button that reads as a link, for the lesser choice beside a line of status. */
function TextButton({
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
      className="cursor-pointer text-[13px] text-foreground underline underline-offset-2 hover:text-foreground-muted disabled:cursor-default disabled:opacity-50"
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
        state === 'active' && 'font-medium text-foreground',
        state === 'done' && 'text-foreground-muted',
        state === 'todo' && 'text-[var(--fg-dim)]'
      )}
    >
      {state === 'done' ? (
        <Check aria-label="Done" className="size-4 text-foreground-success" />
      ) : state === 'active' ? (
        <LoaderCircle aria-label="In progress" className="size-4 animate-spin" />
      ) : (
        <Circle aria-label="Not started" className="size-3.5" />
      )}
      {children}
    </li>
  );
}

/**
 * Asking before an update. With agents mid-reply the person chooses between
 * waiting for them and stopping them; with none, there is one way to go.
 */
function ConfirmUpdate({
  open,
  onOpenChange,
  busyAgents,
  sleeping,
  target,
  pending,
  send,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  busyAgents: number;
  sleeping: boolean;
  target: string;
  pending: boolean;
  send: (request: CloudUpdateRequest) => void;
}) {
  const busy = busyAgents > 0 && !sleeping;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Update your cloud device?</DialogTitle>
        </DialogHeader>
        <DialogContentArea>
          {busy ? (
            <>
              <DialogDescription>
                {busyAgents === 1 ? '1 agent is' : `${busyAgents} agents are`} working right now.
                Your cloud device can update to {target} once{' '}
                {busyAgents === 1 ? 'it finishes' : 'they finish'}.
              </DialogDescription>
              <p className="rounded-md bg-background-warning px-3 py-2 text-[13px] text-foreground-warning">
                Update now stops replies that are running. Your cloud device restarts in about a
                minute, and the chat notes any reply that was stopped.
              </p>
            </>
          ) : sleeping ? (
            <DialogDescription>
              Your cloud device is asleep. It wakes on {target} next time.
            </DialogDescription>
          ) : (
            <DialogDescription>
              Your cloud device restarts on {target}. This takes about a minute. Messages sent
              meanwhile wait and are answered once it's back.
            </DialogDescription>
          )}
        </DialogContentArea>
        <DialogFooter>
          <DialogClose render={<Button variant="outline" size="sm" />}>Cancel</DialogClose>
          {busy ? (
            <>
              <Button
                size="sm"
                variant="destructive"
                disabled={pending}
                onClick={() => send({ mode: 'now', seen_busy: true })}
              >
                Update now
              </Button>
              <Button
                size="sm"
                disabled={pending}
                onClick={() => send({ mode: 'when_idle', seen_busy: true })}
              >
                Update when agents finish
              </Button>
            </>
          ) : (
            <Button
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
