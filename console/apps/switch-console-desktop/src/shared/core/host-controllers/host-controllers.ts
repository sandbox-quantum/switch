import type { PlacedManagedAgent } from '@shared/core/embedded-controller/embedded-controller';

/**
 * An SSH host as a machine: the headless agent controller Console installs
 * and runs there, enrolled with one Switch server, so that server's agent
 * management can run agents on the host.
 */

/** How the controller is kept running on the host. */
export type HostSupervision = 'systemd' | 'detached';

/**
 * Why a host runs this Console's own controller rather than the standard,
 * self-updating one: the person chose it (`chosen`, or a development build of
 * Console, where that is the default: `dev_build`); the server names no
 * release; the host can't take the standard install; the standard install was
 * tried and failed; or the host was set up before the standard install existed.
 */
export const HOST_CONTROLLER_REASONS = [
  'chosen',
  'dev_build',
  'no_release',
  'no_systemd',
  'no_npm',
  'not_linux',
  'install_failed',
  'installed_before',
] as const;
export type HostControllerReason = (typeof HOST_CONTROLLER_REASONS)[number];

/** Whether a reason read from Console's records is one this Console knows: a newer one may have written another. */
export function isHostControllerReason(value: string): value is HostControllerReason {
  return (HOST_CONTROLLER_REASONS as readonly string[]).includes(value);
}

/**
 * Which controller runs on the host: the standard one, installed at the
 * release the server named and updating itself from it, or this Console's
 * own, carried and replaced by Console, and why.
 */
export type HostControllerRuns =
  | { kind: 'standard'; installedVersion: string; tookBack?: true }
  /** `unknown`: a reason a newer Console recorded, which this one can't name. */
  | {
      kind: 'console';
      reason: HostControllerReason | 'unknown';
      detail?: string | null;
      /** Console took this controller back at setup, finding it already on the host. */
      tookBack?: true;
    };

/** What the server offers to install on an SSH host, and whether this Console is a development build. */
export type HostControllerSetupOffer = {
  /** The release the server names for the standard install; null when it names none (or the flag is off). */
  release: { version: string } | null;
  devBuild: boolean;
};

export type HostControllerEnrollment = {
  controllerId: string;
  /** The machine name it enrolled under: the host's own host name. */
  name: string;
  workspaceId: string;
  supervision: HostSupervision;
  enrolledAt: string;
  /** Its data directory on the host, as `~/…` or absolute. */
  dataDir: string;
};

export type HostControllerPhase =
  | { kind: 'off' }
  | { kind: 'installing'; step: string }
  | { kind: 'removing' }
  | { kind: 'error'; message: string };

/** The controller process on the host, as the host reports it. */
export type HostControllerProcess =
  | { kind: 'running' }
  /** Not running: `state` is the supervisor's or systemd's word for it, `log` its last lines. */
  | { kind: 'stopped'; state: string; code: number | null; log: string }
  | { kind: 'unknown'; reason: string };

export type HostControllerRemote =
  | {
      kind: 'ok';
      controller: {
        state: 'online' | 'offline' | 'unknown' | 'revoked';
        lastSeenAt: string | null;
      } | null;
      agents: PlacedManagedAgent[];
    }
  | { kind: 'unavailable' }
  | { kind: 'error'; message: string };

export type HostControllerOverview = {
  sshHost: string;
  serverId: string;
  enrollment: HostControllerEnrollment | null;
  /** What Console is doing about it now; `off` when nothing is in flight. */
  phase: HostControllerPhase;
  /** Null when not enrolled. */
  process: HostControllerProcess | null;
  /** The server's side. Null when there was no workspace to ask in. */
  remote: HostControllerRemote | null;
  /** The Console agents moved onto it, by name. */
  movedAgents: string[];
  /** Which controller runs there; null when not enrolled. */
  runs: HostControllerRuns | null;
  /**
   * A controller this Console carries, left on the host beside its standard
   * one (set up again from an older Console): its device, to be turned off.
   * Null when there is none.
   */
  leftover: { controllerId: string; name: string } | null;
  /**
   * A standard install on this host that failed and couldn't be cleaned up
   * yet: it may still be enrolled in Switch or on the host. Console tries
   * again by itself, when the host is set up or removed, and at start.
   */
  cleanup: { reason: string } | null;
};

export type HostControllerStateEvent = { sshHost: string; serverId: string };
