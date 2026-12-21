/**
 * Linking a phone as a device of an account on a messaging app (Signal), as
 * Console and the dashboard show it: where the link runs, how it is going,
 * and a workspace's own daemon. The wire shapes are in
 * `client/device-links-wire`.
 */

/** An account on a linkable platform: its phone number where it has one, and its stable id. */
export type LinkedAccount = { number: string | null; aci: string };

/** A workspace's own daemon, to link a phone against instead of the server's. */
export type OwnDaemon = { daemonUrl: string; daemonSecret: string | null };

/**
 * Where a link runs: the server's own app; a workspace's own daemon, as
 * entered; or the daemon an own connection already uses, to link its account
 * again. The connection is named by id alone: the server reads the daemon's
 * address and secret from it, so they never leave the server.
 */
export type DeviceLinkTarget =
  | { kind: 'official' }
  | { kind: 'own-daemon'; daemon: OwnDaemon }
  | { kind: 'own-connection'; bridgeId: string };

export type DeviceLinkStatus = 'waiting_for_scan' | 'linked' | 'failed' | 'expired' | 'cancelled';

/**
 * A link just started: the code to scan, and how many seconds it had left
 * when the server answered, by the server's own clock. A countdown runs from
 * when the answer arrived, so it never depends on this machine's clock.
 */
export type DeviceLinkStarted = { id: string; qrSvg: string; secondsLeft: number };

/** Starting a link, or the server's reason it would not start one. */
export type DeviceLinkStart =
  | { kind: 'started'; link: DeviceLinkStarted }
  /** Another link is under way, for this workspace or on the daemon. */
  | { kind: 'busy'; message: string; retryAfterSeconds: number | null }
  /** Too many links this hour. */
  | { kind: 'rate-limited'; message: string; retryAfterSeconds: number | null }
  /** The daemon refused or could not be reached. */
  | { kind: 'refused'; message: string };

/**
 * Where a link has got to. Once linked, a link against the server's own app
 * names its new connection and, until the phone confirms it, the code the
 * phone sends; one against the workspace's own daemon names the account; one
 * linking an own connection again names it once it has restarted.
 */
export type DeviceLink = {
  id: string;
  status: DeviceLinkStatus;
  expiresAt: string;
  error: string | null;
  account: LinkedAccount | null;
  bridgeId: string | null;
  confirmation: { code: string; confirmed: boolean } | null;
};

/** A workspace's own signal-cli daemon answered: its version and the accounts it holds. */
export type SignalDaemonChecked = { version: string; accounts: LinkedAccount[] };
