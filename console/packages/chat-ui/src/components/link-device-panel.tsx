import { useQuery } from '@tanstack/react-query';
import { CircleCheck, Loader2, TriangleAlert } from 'lucide-react';
import { type ReactNode, useEffect, useRef, useState } from 'react';
import type {
  DeviceLink,
  DeviceLinkStart,
  DeviceLinkStarted,
  DeviceLinkTarget,
} from '../contracts/switch-servers';
import {
  countdown,
  deviceLinkCopy,
  linkedAccountName,
  secondsUntil,
  svgImageSource,
} from '../model/device-link';
import { Button } from '../primitives/button';

/** How often to ask whether the phone has scanned the code, or sent its confirmation. */
export const LINK_POLL_INTERVAL_MS = 3000;

/**
 * How long a linked phone may wait for its connection to start before the
 * panel says that is taking too long. Starting one takes seconds.
 */
export const LINK_SETUP_STALL_MS = 60_000;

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
  | { kind: 'showing'; started: DeviceLinkStarted };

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

/** Cancel a code nobody is left to scan, the panel having gone. */
function cancelLeftBehind(host: DeviceLinkHost, platform: string, id: string): void {
  void host.cancelLink(platform, id).catch((cause: unknown) => {
    // Nothing is on screen to say it on; the code stops working at its expiry regardless.
    console.warn('Could not cancel a device link left on screen', cause);
  });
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
 * closing the dialog never leaves one usable, even one still being made. A
 * new code is offered only once the last one stopped working: making one
 * would cancel a code the phone may be about to scan, and the daemon keeps
 * waiting on that one for a while regardless.
 */
export function LinkDevicePanel({
  host,
  platform,
  target,
  renderStart,
  onShown,
  onBridge,
  onLinked,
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
  /** Ends the flow once it is done, from a Done button; null to draw none. */
  onDone: ((link: DeviceLink) => void) | null;
  /** Cancels back to the start, from a Cancel button; null to draw none. */
  onCancel: (() => void) | null;
}) {
  const label = host.platformLabel(platform);
  const copy = deviceLinkCopy(platform, label);
  const [phase, setPhase] = useState<LinkPhase>({ kind: 'idle', error: null });
  const started = phase.kind === 'showing' ? phase.started : null;
  const linkId = started?.id ?? null;

  const query = useQuery({
    queryKey: ['device-link', host.scope, platform, linkId],
    queryFn: () =>
      linkId === null
        ? Promise.reject(new Error('No link is under way.'))
        : host.readLink(platform, linkId),
    enabled: linkId !== null,
    refetchInterval: (q) =>
      linkId !== null && !settled(q.state.data, target) ? LINK_POLL_INTERVAL_MS : false,
    retry: false,
    gcTime: 0,
  });
  const link = query.data !== undefined && query.data.id === linkId ? query.data : undefined;
  const status = link?.status ?? 'waiting_for_scan';
  const waiting = linkId !== null && status === 'waiting_for_scan';
  const now = useNow(waiting || phase.kind === 'refused');
  const secondsLeft =
    started === null ? 0 : secondsUntil(link?.expiresAt ?? started.expiresAt, now);
  const lapsed = waiting && secondsLeft === 0;
  const stalled = useStalled(settingUp(link, target), LINK_SETUP_STALL_MS);

  // The link still waiting for its scan, which leaving cancels. The host and
  // platform are read at unmount, so a re-render never counts as leaving.
  const pending = useRef<string | null>(null);
  const latest = useRef({ host, platform });
  useEffect(() => {
    latest.current = { host, platform };
  });
  useEffect(() => {
    pending.current = waiting && !lapsed ? linkId : null;
  }, [waiting, lapsed, linkId]);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      const id = pending.current;
      if (id === null) return;
      pending.current = null;
      const { host: leftHost, platform: leftPlatform } = latest.current;
      cancelLeftBehind(leftHost, leftPlatform, id);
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

  const begin = async () => {
    setPhase({ kind: 'starting' });
    try {
      const result = await host.beginLink(platform, target);
      if (!mounted.current) {
        // Closed while the code was being made: nobody is left to scan it.
        if (result.kind === 'started') cancelLeftBehind(host, platform, result.link.id);
        return;
      }
      if (result.kind === 'started') {
        pending.current = result.link.id;
        setPhase({ kind: 'showing', started: result.link });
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

  const cancel = async () => {
    const id = pending.current;
    pending.current = null;
    setPhase({ kind: 'idle', error: null });
    onCancel?.();
    if (id === null) return;
    try {
      await host.cancelLink(platform, id);
    } catch (cause) {
      setPhase({
        kind: 'idle',
        error: host.describeError(
          cause,
          'Could not cancel the code; it stops working at its expiry regardless.'
        ),
      });
    }
  };

  if (phase.kind !== 'showing' || started === null) {
    const secondsToWait =
      phase.kind === 'refused' && phase.retryAt !== null
        ? Math.max(0, Math.ceil((phase.retryAt - now) / 1000))
        : 0;
    const problem =
      phase.kind === 'idle' && phase.error !== null ? (
        <p className="text-xs text-destructive">{phase.error}</p>
      ) : phase.kind === 'refused' ? (
        <RefusalNote refusal={phase.refusal} secondsToWait={secondsToWait} />
      ) : null;
    return renderStart({
      begin: secondsToWait > 0 ? null : () => void begin(),
      starting: phase.kind === 'starting',
      problem,
    });
  }

  const readFailed = query.isError && (
    <p className="text-xs text-destructive">
      {host.describeError(query.error, `Could not check on the link to ${label}; still trying`)}
    </p>
  );
  const stallNote = stalled && (
    <p className="text-xs text-foreground-muted" role="status">
      This is taking longer than it should. If nothing changes in a few minutes, close this and try
      again.
    </p>
  );
  const cancelButton = onCancel !== null && (
    <Button variant="ghost" size="sm" onClick={() => void cancel()}>
      Cancel
    </Button>
  );

  if (status === 'waiting_for_scan' && !lapsed) {
    return (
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
        <p className="text-xs text-foreground-muted" aria-live="polite">
          This code works once and expires in {countdown(secondsLeft)}.
        </p>
        <p className="flex items-center gap-2 text-xs text-foreground-muted">
          <Loader2 className="size-3.5 animate-spin" />
          Waiting for the phone to scan the code…
        </p>
        {readFailed}
        {cancelButton && <div className="flex gap-2">{cancelButton}</div>}
      </div>
    );
  }

  if (status === 'waiting_for_scan' || status === 'expired') {
    return (
      <div className="flex flex-col gap-3">
        <p className="text-sm">
          The code expired before the phone linked. Each code works once, for a short time.
        </p>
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
    return (
      <div className="flex flex-col gap-3">
        <p className="text-sm text-destructive">
          {status === 'cancelled'
            ? 'This link was cancelled, so the code no longer works.'
            : (link?.error ?? `Linking ${label} did not finish.`)}
        </p>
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
      return (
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
    return (
      <div className="flex flex-col gap-3">
        <p className="flex items-center gap-1.5 text-sm font-medium">
          <CircleCheck className="size-4 shrink-0 text-foreground-success" />
          {link.account === null
            ? 'Linked again.'
            : `Linked ${linkedAccountName(link.account, label)} again.`}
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
    return (
      <p className="flex items-center gap-1.5 text-sm">
        <CircleCheck className="size-4 shrink-0 text-foreground-success" />
        {account === null
          ? `Linked. Reading the account…`
          : `Linked ${linkedAccountName(account, label)}.`}
      </p>
    );
  }

  if (link.bridgeId === null || link.confirmation === null) {
    return (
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
    return (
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

  return (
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
  return (
    <div className="flex flex-col gap-1 text-xs text-destructive" role="alert">
      <p>{refusal.message}</p>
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
