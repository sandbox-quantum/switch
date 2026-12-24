import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { KeyRound, LogOut, RefreshCw } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import type { ProviderAccess } from '../model/cloud-machine-state';
import { cn } from '../model/cn';
import type { ModelProvider } from '../model/model-key-login';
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
import { type Tone, TonePill } from '../primitives/tone-pill';
import type { OperationOutcome } from './give-machine-login';
import {
  RemoveProviderLoginDialog,
  removeGivenLoginDescription,
  removeLoginDescription,
} from './remove-provider-login';

/** How long a removed login's row says "Checking…" at most, waiting for the machine's next check. */
const REMOVE_RECHECK_WAIT_MS = 2 * 60_000;

/** How often a recheck is asked about while the machine works on it. */
const RECHECK_POLL_MS = 1_500;

/** One provider a machine reported, worded by the app. */
export type MachineProviderRow = {
  provider: string;
  name: string;
  icon: ReactNode;
  installed: boolean;
  version: string | null;
  /** Its sign-in, as a pill, with what the machine said more about it for its hover title. */
  signIn: { tone: Tone; label: string; detail: string | null };
  /** Where its sign-in comes from, in a few words; null when it has none. */
  source: string | null;
  /** More about where the sign-in comes from, for the source's hover title. */
  sourceDetail?: string;
  /** When the machine last checked it: in a few words, in full for its hover title, and as an ISO time (`at`). */
  checked: { label: string; title: string; at?: string } | null;
  canGive: boolean;
  /** It runs on a box model login, so signing it in gives it a login of its own, used in that one's place. */
  givesOwnLogin: boolean;
  canRecheck: boolean;
  /** Switch holds a login for it on this machine, which can be taken back from here. */
  canRemove: boolean;
  /**
   * The box model login it moves to once that login is removed
   * (`boxLoginTakeover`); absent or null where none fits, so its agents stop.
   */
  takeover?: ModelProvider | null;
  /**
   * Remove takes back only the login Switch gave it, leaving a sign-in the
   * machine keeps for it and uses (Antigravity's Google sign-in on Switch Cloud).
   */
  removesGivenOnly: boolean;
};

/**
 * What Sign in and Recheck take as the machine stands (`providerAccess`),
 * with how to start Switch Cloud when its owner stopped it.
 */
export type MachineProvidersAccess =
  | Exclude<ProviderAccess, { kind: 'start' }>
  | { kind: 'start'; start: () => Promise<unknown> };

/**
 * What the table asks of the app: to recheck a provider and say how that went,
 * the Sign in form for a provider, and how to word a failure. The app keeps
 * its machines under `queryKey`, read again when a recheck finishes.
 */
export type MachineProvidersHost = {
  queryKey: readonly unknown[];
  /** Asks the machine to check the provider again; answers the operation. */
  recheck: (provider: string) => Promise<string>;
  recheckOutcome: (operationId: string) => Promise<OperationOutcome>;
  /**
   * The Sign in form for a provider. `ready` is awaited before the form sends
   * anything to the machine: it asks to start Switch Cloud its owner stopped,
   * and fails, saying so, when they decline.
   */
  giveLogin: (provider: string, onClose: () => void, ready: () => Promise<void>) => ReactNode;
  /**
   * Takes back the login Switch gave the machine for the provider; the machine
   * then checks the provider again. Absent where logins can't be removed.
   */
  removeLogin?: (provider: string) => Promise<void>;
  failureText: (error: unknown, fallback: string) => string;
};

/**
 * The providers a machine reported, installed ones first, each with what can
 * be done about it from here: give the machine a login, have it check the
 * provider again, and take back a login Switch gave it.
 */
export function MachineProvidersTable({
  machineName,
  rows,
  host,
  access,
  compact = false,
}: {
  machineName: string;
  rows: MachineProviderRow[];
  host: MachineProvidersHost;
  access: MachineProvidersAccess;
  /**
   * For a narrow pane listing several machines: no column for where the
   * sign-in comes from or when it was checked; both show on hovering the
   * sign-in instead, so the actions stay in view.
   */
  compact?: boolean;
}) {
  if (rows.length === 0)
    return <p className="text-[13px] text-[var(--fg-dim)]">Not reported yet.</p>;
  return (
    <table className="w-full table-fixed text-[13px]">
      <thead>
        <tr className="text-left text-[12px] whitespace-nowrap text-[var(--fg-dim)]">
          <th className={cn('truncate pb-2 font-normal', compact ? 'w-[28%]' : 'w-[18%]')}>
            Provider
          </th>
          <th className={cn('truncate pb-2 font-normal', compact ? 'w-[26%]' : 'w-[17%]')}>
            Installed
          </th>
          <th className={cn('truncate pb-2 font-normal', compact ? '' : 'w-[15%]')}>Sign-in</th>
          {!compact && (
            <>
              <th className="truncate pb-2 font-normal" title="Where the sign-in comes from">
                Where the sign-in comes from
              </th>
              <th className="w-[13%] truncate pb-2 font-normal">Last checked</th>
            </>
          )}
          <th className="w-[230px] pb-2" />
        </tr>
      </thead>
      <tbody>
        {[...rows.filter((row) => row.installed), ...rows.filter((row) => !row.installed)].map(
          (row) => (
            <ProviderRow
              key={row.provider}
              machineName={machineName}
              row={row}
              host={host}
              access={access}
              compact={compact}
            />
          )
        )}
      </tbody>
    </table>
  );
}

/** What a start goes on with: a login the form is about to send, a recheck, or nothing (a request already sent). */
type ProviderAction = 'give' | 'recheck' | 'resume';

function ProviderRow({
  machineName,
  row,
  host,
  access,
  compact,
}: {
  machineName: string;
  row: MachineProviderRow;
  host: MachineProvidersHost;
  access: MachineProvidersAccess;
  compact: boolean;
}) {
  const queryClient = useQueryClient();
  const [operationId, setOperationId] = useState<string | null>(null);
  const [giving, setGiving] = useState(false);
  const [removing, setRemoving] = useState(false);
  // An action held back: Switch Cloud must be started first, or can't be.
  const [held, setHeld] = useState<ProviderAction | null>(null);
  // The form's send, waiting on the person to start Switch Cloud.
  const waitingLogin = useRef<{ resolve: () => void; reject: (error: Error) => void } | null>(null);
  const accessNow = useRef(access);
  accessNow.current = access;
  const announced = useRef<string | null>(null);
  const { name, installed } = row;

  const recheck = useMutation({
    mutationFn: () => host.recheck(row.provider),
    onSuccess: (id) => setOperationId(id),
    // Refused because the machine stopped meanwhile: read how it stands now.
    onError: () => void queryClient.invalidateQueries({ queryKey: host.queryKey }),
  });
  const outcome = useQuery({
    queryKey: [...host.queryKey, 'machine-recheck', operationId],
    queryFn: () => host.recheckOutcome(operationId!),
    enabled: operationId !== null,
    retry: false,
    // A read that failed ends the wait: its error is shown, and Recheck asks again.
    refetchInterval: (query) =>
      query.state.status !== 'error' &&
      (query.state.data?.state === 'pending' || query.state.data === undefined)
        ? RECHECK_POLL_MS
        : false,
  });
  const result = outcome.data;
  const done = outcome.isError || (result !== undefined && result.state !== 'pending');
  // What the machine found arrives with its report: read it now rather than at the next poll.
  useEffect(() => {
    if (!done || announced.current === operationId) return;
    announced.current = operationId;
    void queryClient.invalidateQueries({ queryKey: host.queryKey });
  }, [done, operationId, queryClient, host.queryKey]);
  // Removed: the machine checks the provider again, which can take a minute.
  // Until a report checked after the removal arrives, the row says so rather
  // than showing the sign-in it last reported.
  const [removedAt, setRemovedAt] = useState<number | null>(null);
  const checkedAt = row.checked?.at ? Date.parse(row.checked.at) : NaN;
  const awaitingRecheck =
    removedAt !== null &&
    !(checkedAt >= removedAt) &&
    Date.now() - removedAt < REMOVE_RECHECK_WAIT_MS;
  useEffect(() => {
    if (!awaitingRecheck || removedAt === null) return;
    const timer = setTimeout(
      () => setRemovedAt(null),
      REMOVE_RECHECK_WAIT_MS - (Date.now() - removedAt)
    );
    return () => clearTimeout(timer);
  }, [awaitingRecheck, removedAt]);
  const checking = recheck.isPending || (operationId !== null && !done) || awaitingRecheck;

  const go = (action: ProviderAction) => {
    if (action === 'give') {
      waitingLogin.current?.resolve();
      waitingLogin.current = null;
    } else if (action === 'recheck') recheck.mutate();
  };
  const ready = (): Promise<void> => {
    if (accessNow.current.kind !== 'start') return Promise.resolve();
    return new Promise((resolve, reject) => {
      waitingLogin.current = { resolve, reject };
      setHeld('give');
    });
  };
  const start = useMutation({
    mutationFn: async (action: ProviderAction) => {
      if (access.kind !== 'start') return action;
      await access.start();
      return action;
    },
    onSuccess: (action) => {
      setHeld(null);
      go(action);
    },
  });
  const decline = () => {
    waitingLogin.current?.reject(new Error(`${machineName} was not started, so nothing was sent.`));
    waitingLogin.current = null;
    setHeld(null);
    start.reset();
  };
  const ask = (action: ProviderAction) => {
    if (access.kind === 'start' || access.kind === 'blocked') setHeld(action);
    else go(action);
  };
  const actionable = access.kind !== 'offline';
  const waking = access.kind === 'waking' && (giving || checking);
  // A recheck sent just before the machine stopped waits for it to run again.
  const stranded = access.kind === 'start' && checking && held === null;
  const verb = held === 'give' ? `sign in ${name}` : held === 'resume' ? 'finish' : `check ${name}`;

  const failure = recheck.error
    ? host.failureText(recheck.error, `Could not ask ${machineName} to check ${name}.`)
    : outcome.error
      ? host.failureText(outcome.error, `Could not find out how ${machineName} checked ${name}.`)
      : result?.state === 'failed'
        ? result.message
        : null;

  return (
    <>
      <tr className="border-t-[0.5px] border-[var(--hair-soft)]">
        <td className="py-1.5" title={name}>
          <span className="flex min-w-0 items-center gap-2 text-foreground">
            {row.icon}
            <span className="truncate">{name}</span>
          </span>
        </td>
        <td
          className={cn('truncate py-1.5', installed ? 'text-foreground' : 'text-[var(--fg-dim)]')}
        >
          {installed ? `Installed${row.version ? ` · v${row.version}` : ''}` : 'Not installed'}
        </td>
        <td
          className="py-1.5"
          title={
            [
              row.signIn.detail,
              ...(compact
                ? [
                    row.source ? `Sign-in: ${row.source}.` : null,
                    row.checked ? `Last checked ${row.checked.label}.` : null,
                  ]
                : []),
            ]
              .filter(Boolean)
              .join('\n') || undefined
          }
        >
          {checking ? (
            <span className="text-[var(--fg-dim)]">Checking…</span>
          ) : !installed ? (
            <span className="text-[var(--fg-dim)]">—</span>
          ) : (
            <TonePill tone={row.signIn.tone} dot={false} label={row.signIn.label} />
          )}
        </td>
        {!compact && (
          <>
            <td className="truncate py-1.5 text-foreground" title={row.sourceDetail}>
              {row.source ?? '—'}
            </td>
            <td className="truncate py-1.5 text-[var(--fg-dim)]" title={row.checked?.title}>
              {row.checked?.label ?? '—'}
            </td>
          </>
        )}
        <td className="py-1.5">
          <div className="flex items-center justify-end gap-1">
            {actionable && row.canGive && (
              <Button
                size="sm"
                variant="ghost"
                aria-pressed={giving}
                onClick={() => {
                  if (giving) setGiving(false);
                  else if (access.kind === 'blocked') setHeld('give');
                  else setGiving(true);
                }}
              >
                <KeyRound className="size-3.5" />
                {row.givesOwnLogin ? 'Use its own login' : 'Sign in'}
              </Button>
            )}
            {actionable && row.canRecheck && (
              <Button
                size="sm"
                variant="ghost"
                disabled={checking || start.isPending}
                onClick={() => ask('recheck')}
                aria-label={`Recheck ${name} on ${machineName}`}
              >
                <RefreshCw className={checking ? 'size-3.5 animate-spin' : 'size-3.5'} />
                Recheck
              </Button>
            )}
            {row.canRemove && host.removeLogin && (
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setRemoving(true)}
                aria-label={`Remove ${name}'s login from ${machineName}`}
              >
                <LogOut className="size-3.5" />
                Remove
              </Button>
            )}
          </div>
          {host.removeLogin && (
            <RemoveProviderLoginDialog
              open={removing}
              title={`Remove ${name}'s login from ${machineName}?`}
              description={
                row.removesGivenOnly
                  ? removeGivenLoginDescription(name, machineName)
                  : removeLoginDescription(name, machineName, row.takeover ?? null)
              }
              remove={async () => {
                const asked = Date.now();
                await host.removeLogin!(row.provider);
                setRemovedAt(asked);
                // The machine checks the provider again: read its report afresh.
                await queryClient.invalidateQueries({ queryKey: host.queryKey });
              }}
              onClose={() => setRemoving(false)}
            />
          )}
        </td>
      </tr>
      {(failure || giving || waking || stranded) && (
        <tr>
          <td colSpan={compact ? 4 : 6} className="pb-3">
            {stranded && (
              <p role="status" className="mb-2 text-xs text-foreground">
                {machineName} stopped before it checked {name}.{' '}
                <button
                  type="button"
                  className="cursor-pointer underline underline-offset-2"
                  onClick={() => setHeld('resume')}
                >
                  Start {machineName}
                </button>{' '}
                to finish.
              </p>
            )}
            {waking && (
              <p role="status" className="mb-2 text-xs text-[var(--fg-dim)]">
                {machineName} is waking up. It picks this up as soon as it is back, usually in about
                half a minute.
              </p>
            )}
            {failure && (
              <p role="alert" className="text-xs text-foreground-error">
                {failure}
              </p>
            )}
            {giving &&
              host.giveLogin(
                row.provider,
                () => {
                  decline();
                  setGiving(false);
                },
                ready
              )}
          </td>
        </tr>
      )}
      <Dialog
        open={held !== null && (access.kind === 'start' || access.kind === 'blocked')}
        onOpenChange={(open) => {
          if (!open && !start.isPending) decline();
        }}
      >
        <DialogContent>
          {access.kind === 'blocked' ? (
            <>
              <DialogHeader>
                <DialogTitle>{machineName} can't be reached</DialogTitle>
              </DialogHeader>
              <DialogContentArea>
                <DialogDescription>
                  Switch can't {verb} on {machineName}: {access.reason}
                </DialogDescription>
              </DialogContentArea>
              <DialogFooter>
                <DialogClose render={<Button size="sm" />}>OK</DialogClose>
              </DialogFooter>
            </>
          ) : (
            <>
              <DialogHeader>
                <DialogTitle>Start {machineName}?</DialogTitle>
              </DialogHeader>
              <DialogContentArea>
                <DialogDescription>
                  {machineName} is stopped. Start it to {verb}: it picks this up once it is running,
                  which can take a few minutes.
                </DialogDescription>
                {start.error && (
                  <p role="alert" className="text-sm text-foreground-error">
                    {host.failureText(start.error, `Could not start ${machineName}.`)}
                  </p>
                )}
              </DialogContentArea>
              <DialogFooter>
                <DialogClose
                  render={<Button variant="outline" size="sm" disabled={start.isPending} />}
                >
                  Cancel
                </DialogClose>
                <Button
                  size="sm"
                  disabled={start.isPending || held === null}
                  onClick={() => held !== null && start.mutate(held)}
                >
                  {start.isPending
                    ? 'Starting…'
                    : held === 'give'
                      ? 'Start and sign in'
                      : held === 'resume'
                        ? 'Start'
                        : 'Start and recheck'}
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}
