import { useQuery, useQueryClient } from '@tanstack/react-query';
import { CircleCheck, Loader2, TriangleAlert } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import type {
  DeviceLink,
  DeviceLinkStart,
  DeviceLinkStarted,
  DeviceLinkTarget,
} from '../contracts/switch-servers';
import { countdown, deviceLinkCopy, linkedAccountName, svgImageSource } from '../model/device-link';
import { Button } from '../primitives/button';

/** How often to ask whether the phone has scanned the code, or sent its confirmation. */
export const LINK_POLL_INTERVAL_MS = 3000;

/**
 * How long a linked phone may wait for its connection to start before the
 * panel says that is taking too long. Starting one takes seconds.
 */
export const LINK_SETUP_STALL_MS = 60_000;

/**
 * How long after its code stops working a link that ended (expired, or
 * cancelled elsewhere) is still read: the daemon waits on a phone that scanned
 * the code for longer than the code lasts, and if the phone finishes, Switch
 * removes what it linked and says on the link to remove it from the phone.
 */
export const LINK_LATE_FINISH_MS = 45_000;

/** What linking a device needs from the app showing it: how it reaches the server and reads failures. */
export type DeviceLinkHost = {
  /** Keeps one workspace's lookups apart from another's. */
  scope: string;
  platformLabel: (platform: string) => string;
  describeError: (error: unknown, fallback: string) => string;
  /** `POST …/{platform}/links`, on the daemon `target` names. */
  beginLink: (platform: string, target: DeviceLinkTarget) => Promise<DeviceLinkStart>;
  /** `GET …/{platform}/links/{id}`. */
  readLink: (platform: string, id: string) => Promise<DeviceLink>;
  /** `DELETE …/{platform}/links/{id}`. */
  cancelLink: (platform: string, id: string) => Promise<void>;
};

type Refusal = Exclude<DeviceLinkStart, { kind: 'started' }>;

type LinkPhase =
  | { kind: 'idle'; error: string | null }
  | { kind: 'starting' }
  | { kind: 'refused'; refusal: Refusal; retryAt: number | null }
  /** `deadline` is when the code stops working, on this machine's clock. */
  | { kind: 'showing'; started: DeviceLinkStarted; deadline: number };

/** What the panel draws before a code is on screen, to start one. */
export type LinkStartProps = {
  /** Null while the server has said to wait before trying again. */
  begin: (() => void) | null;
  starting: boolean;
  /** Why the last start did not give a code, in plain words; null when nothing went wrong. */
  problem: ReactNode;
};

/**
 * Whether there is nothing more to wait for: the link ended, or it reached
 * what the caller needs (the account for a workspace's own daemon; the
 * connection restarted on it, for one linked again; the phone's confirmation
 * for the server's own app).
 */
function settled(link: DeviceLink | undefined, target: DeviceLinkTarget): boolean {
  if (link === undefined) return false;
  if (link.status === 'waiting_for_scan') return false;
  if (link.status !== 'linked') return true;
  switch (target.kind) {
    case 'own-daemon':
      return link.account !== null;
    case 'own-connection':
      return link.bridgeId !== null;
    case 'official':
      return link.bridgeId !== null && link.confirmation?.confirmed === true;
  }
}

/** Whether a link that ended may yet say the phone finished linking as it ended (`LINK_LATE_FINISH_MS`). */
function mayEndLate(link: DeviceLink | undefined, deadline: number): boolean {
  return (
    (link?.status === 'expired' || link?.status === 'cancelled') &&
    link.error === null &&
    Date.now() < deadline + LINK_LATE_FINISH_MS
  );
}

/** Whether `link` is what `onLinked` is called for. */
function finished(link: DeviceLink | undefined, target: DeviceLinkTarget): link is DeviceLink {
  return link?.status === 'linked' && settled(link, target);
}

/**
 * Whether the phone linked and the connection it is for is still being
 * started (made, or restarted on the account) rather than waiting on a person.
 */
function settingUp(link: DeviceLink | undefined, target: DeviceLinkTarget): boolean {
  if (link?.status !== 'linked') return false;
  switch (target.kind) {
    case 'own-daemon':
      return false;
    case 'own-connection':
      return link.bridgeId === null;
    case 'official':
      return link.bridgeId === null || link.confirmation === null;
  }
}

/** Whether `active` has held for `afterMs`. */
function useStalled(active: boolean, afterMs: number): boolean {
  const [stalled, setStalled] = useState(false);
  useEffect(() => {
    if (!active) return;
    const timer = setTimeout(() => setStalled(true), afterMs);
    return () => {
      clearTimeout(timer);
      setStalled(false);
    };
  }, [active, afterMs]);
  return active && stalled;
}

function linkQueryKey(scope: string, platform: string, id: string | null) {
  return ['device-link', scope, platform, id] as const;
}

/** Cancel a code nobody is left to scan, the panel having gone. */
function cancelLeftBehind(host: DeviceLinkHost, platform: string, id: string): void {
  void host.cancelLink(platform, id).catch((cause: unknown) => {
    // Nothing is on screen to say it on; the code stops working at its expiry regardless.
    console.warn('Could not cancel a device link left on screen', cause);
  });
}

/** What a person is told once the phone has linked and the connection is slow to start. */
function stallText(target: DeviceLinkTarget): string {
  // A new code from the same phone is refused once it has linked: the daemon
  // already holds the account.
  return target.kind === 'official'
    ? 'This is taking longer than it should. The phone is already linked, so don’t scan a new code. You can close this: once the connection starts, it shows under Messaging apps with its code. If it isn’t there a minute after you close this, reload the page; if it shows but doesn’t start, restart it from there.'
    : 'This is taking longer than it should. The phone is already linked, so don’t scan a new code. If nothing changes in a few minutes, close this and restart the connection under Messaging apps.';
}

/** What a person is told about a link that was cancelled: a phone mid-scan can still finish it. */
export function cancelledText(target: DeviceLinkTarget): string {
  switch (target.kind) {
    case 'official':
      return 'This link was cancelled. If the phone scanned the code anyway, remove Switch from its linked devices.';
    case 'own-daemon':
      return 'This link was cancelled. If the phone scanned the code anyway, your daemon may still have added the account: check the daemon again to see it, and remove it there if you don’t want it.';
    case 'own-connection':
      return 'This link was cancelled. If the phone scanned the code anyway, your daemon may still have added the account.';
  }
}

/**
 * One view of the panel, with a short summary a screen reader announces. The
 * status line stays in place from view to view, so each change is announced;
 * nothing that ticks goes in it. The view itself says the rest.
 */
function withStatus(said: string, view: ReactNode): ReactNode {
  return (
    <>
      <p role="status" className="sr-only">
        {said}
      </p>
      {view}
    </>
  );
}

/** Re-renders every second while `active`, for a countdown. */
function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [active]);
  return now;
}

/**
 * Connecting a platform with no bot API by linking Switch as a device of the
 * phone that holds the account: a code to scan there, a countdown to its
 * expiry, and a watch for the scan. Against the server's own app the phone
 * then confirms the account is the team's by sending a code to itself, and
 * the connection stays paused until it does. Against a workspace's own daemon
 * the account is handed back for the connect form; linking an own connection
 * again ends once the connection is back on its account.
 *
 * A code still waiting for its scan is cancelled when the panel goes away, so
 * closing the dialog leaves none waiting on the server, even one still being
 * made. Going away while a linked phone's connection is still starting is
 * reported instead, so the app can watch for the connection itself. A new
 * code is offered only once the last one stopped working: making one would
 * cancel a code the phone may be about to scan, and the daemon keeps
 * waiting on that one for a while regardless, so a phone mid-scan can still
 * finish linking a code that was cancelled.
 */
export function LinkDevicePanel({
  host,
  platform,
  target,
  renderStart,
  onShown,
  onBridge,
  onLinked,
  onLeftStarting,
  onDone,
  onCancel,
}: {
  host: DeviceLinkHost;
  platform: string;
  target: DeviceLinkTarget;
  renderStart: (props: LinkStartProps) => ReactNode;
  /** Called once a code is on screen. */
  onShown: () => void;
  /**
   * Called once, when the server's own app first reports the connection the
   * link made: it exists, and counts as installed, from the scan, though it
   * stays paused until the phone confirms it. Null where nothing listens.
   */
  onBridge: ((bridgeId: string) => void) | null;
  /**
   * Called once: with the account for an own daemon, once an own connection
   * linked again has restarted, or once the phone has confirmed.
   */
  onLinked: (link: DeviceLink) => void;
  /**
   * Called when the panel goes away while the phone has linked and its
   * connection is still starting, so it shows up only later, with nothing
   * here left to wait for it. Null where that cannot happen.
   */
  onLeftStarting: (() => void) | null;
  /** Ends the flow once it is done, from a Done button; null to draw none. */
  onDone: ((link: DeviceLink) => void) | null;
  /**
   * Cancels back to the start, from a Cancel button; null to draw none. Given
   * what the link ended as once the server cancelled its code, or null where
   * no code was left to cancel.
   */
  onCancel: ((ended: DeviceLink | null) => void) | null;
}) {
  const label = host.platformLabel(platform);
  const copy = deviceLinkCopy(platform, label);
  const [phase, setPhase] = useState<LinkPhase>({ kind: 'idle', error: null });
  const [cancelling, setCancelling] = useState(false);
  const [cancelProblem, setCancelProblem] = useState<string | null>(null);
  // A code the server cancelled that has not yet been read back, so whether
  // the phone linked it first is not known: Cancel, or the next poll, reads
  // it again. The ref is what settles it, so it settles once.
  const [checking, setChecking] = useState<string | null>(null);
  const unsettled = useRef<string | null>(null);
  const started = phase.kind === 'showing' ? phase.started : null;
  const deadline = phase.kind === 'showing' ? phase.deadline : 0;
  const linkId = started?.id ?? null;
  const queryClient = useQueryClient();

  const query = useQuery({
    queryKey: linkQueryKey(host.scope, platform, linkId),
    queryFn: () =>
      linkId === null
        ? Promise.reject(new Error('No link is under way.'))
        : host.readLink(platform, linkId),
    enabled: linkId !== null,
    refetchInterval: (q) =>
      linkId !== null && (!settled(q.state.data, target) || mayEndLate(q.state.data, deadline))
        ? LINK_POLL_INTERVAL_MS
        : false,
    retry: false,
    gcTime: 0,
  });
  const link = query.data !== undefined && query.data.id === linkId ? query.data : undefined;
  const status = link?.status ?? 'waiting_for_scan';
  const waiting = linkId !== null && status === 'waiting_for_scan';
  const now = useNow(waiting || phase.kind === 'refused');
  const secondsLeft =
    phase.kind === 'showing' ? Math.max(0, Math.ceil((phase.deadline - now) / 1000)) : 0;
  const lapsed = waiting && secondsLeft === 0;
  const starting = settingUp(link, target);
  const stalled = useStalled(starting, LINK_SETUP_STALL_MS);

  // The link still waiting for its scan, which leaving cancels, and whether
  // its connection is still starting, which leaving reports. What they need
  // is read at unmount, so a re-render never counts as leaving.
  const pending = useRef<string | null>(null);
  const latest = useRef({ host, platform, onLeftStarting, starting });
  useEffect(() => {
    latest.current = { host, platform, onLeftStarting, starting };
  });
  useEffect(() => {
    pending.current = waiting && !lapsed && checking !== linkId ? linkId : null;
  }, [waiting, lapsed, linkId, checking]);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      const left = latest.current;
      if (left.starting) left.onLeftStarting?.();
      const id = pending.current;
      if (id === null) return;
      pending.current = null;
      cancelLeftBehind(left.host, left.platform, id);
    };
  }, []);

  // Only the server's own app makes a connection; one linked again already was one.
  const bridged = useRef<string | null>(null);
  const reportsBridge = target.kind === 'official';
  useEffect(() => {
    const bridgeId = link?.bridgeId ?? null;
    if (onBridge === null || !reportsBridge) return;
    if (bridgeId === null || bridged.current === bridgeId) return;
    bridged.current = bridgeId;
    onBridge(bridgeId);
  }, [link, onBridge, reportsBridge]);

  const reported = useRef<string | null>(null);
  useEffect(() => {
    if (!finished(link, target) || reported.current === link.id) return;
    reported.current = link.id;
    onLinked(link);
  }, [link, target, onLinked]);

  // A poll that lands while a cancelled code is unsettled is its read-back.
  useEffect(() => {
    if (checking === null || link === undefined || link.id !== checking) return;
    if (link.status === 'waiting_for_scan' || unsettled.current !== checking) return;
    unsettled.current = null;
    setChecking(null);
    setCancelling(false);
    if (link.status === 'linked') return;
    setPhase({ kind: 'idle', error: null });
    onCancel?.(link);
  }, [checking, link, onCancel]);

  const begin = async () => {
    setPhase({ kind: 'starting' });
    setCancelProblem(null);
    try {
      const result = await host.beginLink(platform, target);
      if (!mounted.current) {
        // Closed while the code was being made: nobody is left to scan it.
        if (result.kind === 'started') cancelLeftBehind(host, platform, result.link.id);
        return;
      }
      if (result.kind === 'started') {
        pending.current = result.link.id;
        setPhase({
          kind: 'showing',
          started: result.link,
          deadline: Date.now() + result.link.secondsLeft * 1000,
        });
        onShown();
        return;
      }
      const retryAfter = result.kind === 'refused' ? null : result.retryAfterSeconds;
      setPhase({
        kind: 'refused',
        refusal: result,
        retryAt: retryAfter === null ? null : Date.now() + retryAfter * 1000,
      });
    } catch (cause) {
      if (!mounted.current) return;
      setPhase({
        kind: 'idle',
        error: host.describeError(cause, `Could not start linking ${label}.`),
      });
    }
  };

  const readBack = async (id: string) => {
    let after: DeviceLink;
    try {
      after = await host.readLink(platform, id);
    } catch (cause) {
      if (!mounted.current || unsettled.current !== id) return;
      setCancelling(false);
      setCancelProblem(
        host.describeError(
          cause,
          'Cancelled the code, but could not check whether the phone had already linked it; still checking.'
        )
      );
      return;
    }
    if (!mounted.current || unsettled.current !== id) return;
    unsettled.current = null;
    setChecking(null);
    setCancelling(false);
    if (after.status === 'linked') {
      queryClient.setQueryData(linkQueryKey(host.scope, platform, id), after);
      return;
    }
    setPhase({ kind: 'idle', error: null });
    onCancel?.(after);
  };

  // Back to the start only once the server has stopped the code: the code
  // stays on screen, with why, where it could not be. The server answers the
  // same for a link that had already ended, so the link is read back, and one
  // the phone finished first stays on screen as linked.
  const cancel = async () => {
    const id = pending.current;
    if (id !== null) {
      // Taken now, so leaving while this is under way does not cancel it twice.
      pending.current = null;
      setCancelling(true);
      setCancelProblem(null);
      try {
        await host.cancelLink(platform, id);
      } catch (cause) {
        if (!mounted.current) {
          console.warn('Could not cancel a device link', cause);
          return;
        }
        pending.current = id;
        setCancelling(false);
        setCancelProblem(
          host.describeError(
            cause,
            'Could not cancel the code; it stops working at its expiry regardless.'
          )
        );
        return;
      }
      if (!mounted.current) return;
      unsettled.current = id;
      setChecking(id);
      await readBack(id);
      return;
    }
    const cancelled = unsettled.current;
    if (cancelled !== null) {
      setCancelling(true);
      setCancelProblem(null);
      await readBack(cancelled);
      return;
    }
    setPhase({ kind: 'idle', error: null });
    onCancel?.(null);
  };

  if (phase.kind !== 'showing' || started === null) {
    const secondsToWait =
      phase.kind === 'refused' && phase.retryAt !== null
        ? Math.max(0, Math.ceil((phase.retryAt - now) / 1000))
        : 0;
    const problem =
      phase.kind === 'idle' && phase.error !== null ? (
        <p className="text-xs text-destructive" role="alert">
          {phase.error}
        </p>
      ) : phase.kind === 'refused' ? (
        <RefusalNote refusal={phase.refusal} secondsToWait={secondsToWait} />
      ) : null;
    return withStatus(
      '',
      renderStart({
        begin: secondsToWait > 0 ? null : () => void begin(),
        starting: phase.kind === 'starting',
        problem,
      })
    );
  }

  const readFailed = query.isError && (
    <p className="text-xs text-destructive">
      {host.describeError(query.error, `Could not check on the link to ${label}; still trying`)}
    </p>
  );
  const stallNote = stalled && <p className="text-xs text-foreground-muted">{stallText(target)}</p>;
  const cancelButton = onCancel !== null && (
    <Button variant="ghost" size="sm" disabled={cancelling} onClick={() => void cancel()}>
      {cancelling && <Loader2 className="size-3.5 animate-spin" />}
      Cancel
    </Button>
  );
  const cancelFailed = cancelProblem !== null && (
    <p className="text-xs text-destructive" role="alert">
      {cancelProblem}
    </p>
  );

  if (cancelling) {
    return withStatus(
      'Cancelling the code.',
      <p className="flex items-center gap-2 text-sm">
        <Loader2 className="size-4 animate-spin" />
        Cancelling the code…
      </p>
    );
  }

  // The server stopped the code, so it is not offered for a scan any more.
  if (checking === linkId && status !== 'linked') {
    return withStatus(
      'Code cancelled. Checking whether the phone linked it first.',
      <div className="flex flex-col gap-3">
        <p className="flex items-center gap-2 text-sm">
          <Loader2 className="size-4 animate-spin" />
          Code cancelled. Checking whether the phone linked it first…
        </p>
        {cancelFailed}
        {cancelButton && <div className="flex gap-2">{cancelButton}</div>}
      </div>
    );
  }

  if (status === 'waiting_for_scan' && !lapsed) {
    return withStatus(
      'A code to scan is on screen.',
      <div className="flex flex-col gap-3">
        <p
          role="note"
          className="flex items-start gap-2 rounded-md border border-border bg-background-1 px-3 py-2 text-xs text-foreground"
        >
          <TriangleAlert className="mt-px size-3.5 shrink-0 text-amber-500" />
          <span>{copy.dedicatedAccount}</span>
        </p>
        <p className="text-sm">{copy.scanSteps}</p>
        <img
          src={svgImageSource(started.qrSvg)}
          alt={`QR code that links ${label}`}
          className="size-56 self-center rounded-lg bg-white p-3"
        />
        <p className="text-xs text-foreground-muted">
          This code works once and expires in {countdown(secondsLeft)}.
        </p>
        <p className="flex items-center gap-2 text-xs text-foreground-muted">
          <Loader2 className="size-3.5 animate-spin" />
          Waiting for the phone to scan the code…
        </p>
        {readFailed}
        {cancelFailed}
        {cancelButton && <div className="flex gap-2">{cancelButton}</div>}
      </div>
    );
  }

  // Set on a link that ended as the phone finished, once Switch removed what
  // the phone linked: what the phone still shows has to be removed there.
  const endedError = status === 'expired' || status === 'cancelled' ? (link?.error ?? null) : null;

  if (status === 'waiting_for_scan' || status === 'expired') {
    return withStatus(
      endedError === null ? 'Code expired.' : `Code expired: ${endedError}`,
      <div className="flex flex-col gap-3">
        {endedError === null ? (
          <p className="text-sm">
            The code expired before the phone linked. Each code works once, for a short time.
          </p>
        ) : (
          <p className="text-sm text-destructive">{endedError}</p>
        )}
        <p className="text-xs text-foreground-muted">
          {label} keeps listening for an expired code for a little while, so a new one can take a
          moment.
        </p>
        <div className="flex gap-2">
          <Button size="sm" onClick={() => void begin()}>
            Get a new code
          </Button>
          {cancelButton}
        </div>
      </div>
    );
  }

  if (status === 'failed' || status === 'cancelled' || link === undefined) {
    const ended =
      status === 'cancelled'
        ? (endedError ?? cancelledText(target))
        : (link?.error ?? `Linking ${label} did not finish.`);
    return withStatus(
      status === 'cancelled' ? 'Link cancelled.' : `Linking failed: ${ended}`,
      <div className="flex flex-col gap-3">
        <p className="text-sm text-destructive">{ended}</p>
        <div className="flex gap-2">
          <Button size="sm" onClick={() => void begin()}>
            Try again
          </Button>
          {cancelButton}
        </div>
      </div>
    );
  }

  if (target.kind === 'own-connection') {
    if (link.bridgeId === null) {
      return withStatus(
        stalled
          ? `Still restarting the connection. ${stallText(target)}`
          : 'Phone linked. Restarting the connection.',
        <div className="flex flex-col gap-2">
          <p className="flex items-center gap-2 text-sm">
            <Loader2 className="size-4 animate-spin" />
            Linked. Restarting the connection…
          </p>
          {stallNote}
          {readFailed}
        </div>
      );
    }
    const linkedAgain =
      link.account === null
        ? 'Linked again.'
        : `Linked ${linkedAccountName(link.account, label)} again.`;
    return withStatus(
      'Phone linked again. The connection has restarted.',
      <div className="flex flex-col gap-3">
        <p className="flex items-center gap-1.5 text-sm font-medium">
          <CircleCheck className="size-4 shrink-0 text-foreground-success" />
          {linkedAgain}
        </p>
        <p className="text-sm">
          The connection has restarted on it. Messages sent to the account while it was unlinked
          don’t reach Switch.
        </p>
        {onDone !== null && (
          <Button className="w-fit" size="sm" onClick={() => onDone(link)}>
            Done
          </Button>
        )}
      </div>
    );
  }

  if (target.kind === 'own-daemon') {
    const account = link.account;
    const linkedText =
      account === null
        ? `Linked. Reading the account…`
        : `Linked ${linkedAccountName(account, label)}.`;
    return withStatus(
      account === null ? 'Phone linked.' : `Phone linked: ${linkedAccountName(account, label)}.`,
      <p className="flex items-center gap-1.5 text-sm">
        <CircleCheck className="size-4 shrink-0 text-foreground-success" />
        {linkedText}
      </p>
    );
  }

  if (link.bridgeId === null || link.confirmation === null) {
    return withStatus(
      stalled
        ? `Still starting the connection. ${stallText(target)}`
        : 'Phone linked. Starting the connection.',
      <div className="flex flex-col gap-2">
        <p className="flex items-center gap-2 text-sm">
          <Loader2 className="size-4 animate-spin" />
          Linked. Starting the connection…
        </p>
        {stallNote}
        {readFailed}
      </div>
    );
  }

  if (!link.confirmation.confirmed) {
    return withStatus(
      `Phone linked. Confirm it from the phone with the code ${link.confirmation.code}.`,
      <div className="flex flex-col gap-3">
        <p className="text-sm font-medium">Linked. One more step: confirm it from the phone.</p>
        <p className="text-sm">{copy.confirmSteps}</p>
        <p className="self-start rounded-md bg-background-2 px-3 py-1.5 font-mono text-2xl tracking-widest">
          {link.confirmation.code}
        </p>
        <p
          role="note"
          className="rounded-md border border-border bg-background-1 px-3 py-2 text-xs text-foreground"
        >
          Until the code arrives, Switch drops every message sent to this account. Messages sent
          before you confirm are not delivered later.
        </p>
        <p className="flex items-center gap-2 text-xs text-foreground-muted">
          <Loader2 className="size-3.5 animate-spin" />
          Waiting for the code to arrive…
        </p>
        <p className="text-xs text-foreground-muted">
          You can close this: the code also shows on the connection until it is confirmed.
        </p>
        {readFailed}
      </div>
    );
  }

  return withStatus(
    `Confirmed. ${label} is connected.`,
    <div className="flex flex-col gap-3">
      <p className="flex items-center gap-1.5 text-sm font-medium">
        <CircleCheck className="size-4 shrink-0 text-foreground-success" />
        {label} is connected and confirmed.
      </p>
      <p className="text-sm">{copy.linkYourAccount}</p>
      {onDone !== null && (
        <Button className="w-fit" size="sm" onClick={() => onDone(link)}>
          Done
        </Button>
      )}
    </div>
  );
}

/** Why no code was made, and when trying again can work. */
function RefusalNote({
  refusal,
  secondsToWait,
}: {
  refusal: Refusal;
  /** Seconds until the server said to try again; zero where it did not say, or the wait is over. */
  secondsToWait: number;
}) {
  // Only the reason is an alert: the countdown beside it ticks every second.
  return (
    <div className="flex flex-col gap-1 text-xs text-destructive">
      <p role="alert">{refusal.message}</p>
      {secondsToWait > 0 && (
        <p className="text-foreground-muted">
          {refusal.kind === 'busy'
            ? `You can get a new code in ${countdown(secondsToWait)}.`
            : `You can try again in ${countdown(secondsToWait)}.`}
        </p>
      )}
    </div>
  );
}
