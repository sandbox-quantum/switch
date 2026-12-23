import {
  PROVIDER_NOT_INSTALLED,
  type DeviceDetail,
  type DeviceNotice,
  type DeviceWords,
  type PlacedAgents,
} from '../contracts/devices';
import type { Tone } from '../primitives/tone-pill';
import { MACHINE_REST_BADGE } from './cloud-machine-state';
import { neverSignedIn } from './provider-placement';
import { releaseLine } from './release-line';

/** What a self-updating device's Controller updates card shows (`controllerUpdates`). */
export type ControllerUpdates = {
  badge: { label: string; tone: Tone } | null;
  running: string | null;
  /** The release Switch names it; null when it names none. */
  serverRelease: string | null;
  failed: { title: string; body: string } | null;
  waiting: string | null;
  /** It installed the release and needs restarting to run it: what it said. */
  restartNeeded: string | null;
  /** Why the release Switch names isn't named to it: it is on the other line. */
  withheld: string | null;
  /** Switch names no release at all. */
  noRelease: boolean;
  /** Why it can't be placed against a release: its controller version couldn't be read. */
  unreadable: string | null;
};

/** Whether the device updates itself, and so gets the Controller updates card: not a Switch Cloud box. */
export function updatesItself(machine: Pick<DeviceDetail, 'updatedBy' | 'cloud'>): boolean {
  return machine.updatedBy === 'self' && !machine.cloud;
}

/** A short label with its tone, and the sentence behind it for its hover title. */
export type DeviceBadge = { label: string; tone: Tone; title: string };

function when(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
}

/**
 * The sentences about a device that name it or Switch, in the app's words:
 * whether it is connected, where its controller stands against its release,
 * what kind of device it is, and what needs saying above its details.
 */
export function deviceState(words: DeviceWords) {
  const disconnectReason: Record<string, string> = {
    socket_closed: 'its controller stopped or lost its connection',
    heartbeat_lapsed: 'its connection stopped responding',
    server_shutdown: `${words.switchLost} restarted`,
    server_lost: `${words.switchLost} stopped responding`,
    taken_over: 'another instance of its controller took over',
    revoked: 'it was removed',
  };

  /**
   * Whether the machine is connected, with when it connected or when and why
   * it stopped. A resting Switch Cloud device says why it rests instead.
   */
  function machineConnection(machine: DeviceDetail): DeviceBadge {
    const connection = machine.connection;
    if (machine.state === 'revoked')
      return {
        label: 'Removed',
        tone: 'idle',
        title: machine.revokedAt ? `Removed from Switch ${when(machine.revokedAt)}.` : 'Removed.',
      };
    // Online is decided by the server; the connection ledger can be empty even
    // then (the server sends none until it has recorded a connect), so it only
    // adds when.
    if (machine.state === 'online')
      return {
        label: 'Online',
        tone: 'ok',
        title: connection ? `Connected since ${when(connection.connectedAt)}.` : 'Connected.',
      };
    if (machine.rest) return MACHINE_REST_BADGE[machine.rest];
    if (machine.state === 'unknown' || connection === null)
      return {
        label: 'Never connected',
        tone: 'idle',
        title: 'Has never connected to Switch. It does once its controller is started.',
      };
    const why = connection.disconnectReason
      ? (disconnectReason[connection.disconnectReason] ?? connection.disconnectReason)
      : null;
    const at = connection.disconnectedAt ? ` ${when(connection.disconnectedAt)}` : '';
    return {
      label: 'Offline',
      tone: 'problem',
      title: `Disconnected${at}${why ? `: ${why}` : ''}.`,
    };
  }

  /**
   * The device type, as the person tells devices apart: this computer, an SSH
   * host this Console set up, the Switch Cloud machine, another computer running
   * Switch Console, or a standalone machine running the agents controller.
   */
  function machineKindLabel(machine: Pick<DeviceDetail, 'local' | 'cloud' | 'kind'>): string {
    if (machine.local?.kind === 'this-computer') return 'This computer';
    if (machine.local?.kind === 'ssh-host') return 'SSH host';
    if (machine.cloud) return 'Switch Cloud';
    if (machine.kind === 'console') return 'Computer';
    return `Standalone ${words.machineWord}`;
  }

  /**
   * Where the controller stands against the release Switch names for it: on
   * it, updated with Console, moving to it, failed to, or behind. Null badge
   * when there is nothing to flag, as for a controller ahead of the release or
   * one on the other release line. "Behind" only when the server says so
   * (`release.behind`), or, from a server too old to say, on any difference.
   */
  function controllerRelease(machine: DeviceDetail): {
    title: string;
    badge: { label: string; tone: Tone } | null;
  } {
    const release = machine.release;
    if (release === null || release.current)
      return {
        title:
          release !== null
            ? `Runs ${release.wanted}, the release Switch names.`
            : machine.cloud
              ? 'Updated with each Switch Cloud release.'
              : machine.releaseWithheld
                ? withheldText(machine.releaseWithheld)
                : machine.kind === 'console' || machine.updatedBy === 'console'
                  ? 'Updates with Switch Console, which runs it.'
                  : releaseLine(machine.version) === null
                    ? unreadableText(machine.version)
                    : `Switch names no controller release for this ${words.machineWord}.`,
        badge: null,
      };
    const names = `Runs ${machine.version ?? 'an unknown version'}; Switch names ${release.wanted}.`;
    const update = machine.update;
    if (machine.state === 'online' && update && update.target === release.wanted) {
      if (update.state === 'waiting_idle')
        return {
          title: `${names} It moves to it once no session is running on it.`,
          badge: { label: 'Updating when idle', tone: 'warning' },
        };
      if (update.state === 'restart_needed')
        return {
          title: `${names} ${update.problem ?? 'It installed it; restart it to run it.'}`,
          badge: { label: 'Restart needed', tone: 'warning' },
        };
      return {
        title: `${names} ${update.problem ?? 'It did not say why.'}`,
        badge: { label: 'Update failed', tone: 'problem' },
      };
    }
    const behind = release.behind === undefined ? true : release.behind === true;
    if (!behind) return { title: names, badge: null };
    return {
      title: `${names} ${
        machine.state === 'online'
          ? 'It has said nothing about moving to it: a controller older than self-update never does, and needs reinstalling once.'
          : 'It moves to it once it is connected again.'
      }`,
      badge: { label: 'Behind', tone: 'warning' },
    };
  }

  /**
   * The Controller updates card of a device that updates itself: its badge,
   * the version it runs against the one Switch names, and what to say about
   * an update it is waiting to make, one that failed (with the reason the
   * device gave, as after the start guard undid it), or a release on the other
   * line that Switch doesn't name it.
   */
  function controllerUpdates(machine: DeviceDetail): ControllerUpdates {
    const release = machine.release;
    const update =
      machine.update && release && machine.update.target === release.wanted ? machine.update : null;
    // A failed update is the last thing the device said, so it stands while
    // the device is offline too. Waiting and restart needed describe a
    // connected device, and only show while it is (as controllerRelease).
    const failed =
      update && update.state !== 'waiting_idle' && update.state !== 'restart_needed'
        ? update
        : null;
    const online = machine.state === 'online';
    const status = controllerRelease(machine);
    const badge = failed
      ? { label: 'Update failed', tone: 'problem' as const }
      : (status.badge ?? (release?.current ? { label: 'Up to date', tone: 'ok' as const } : null));
    return {
      badge,
      running: machine.version,
      serverRelease: release?.wanted ?? null,
      failed: failed
        ? {
            title: `Update to ${failed.target} failed`,
            body: failed.problem ?? 'It did not say why.',
          }
        : null,
      waiting:
        online && update?.state === 'waiting_idle'
          ? `Waiting for running sessions to finish before installing ${update.target} and restarting.`
          : null,
      restartNeeded:
        online && update?.state === 'restart_needed'
          ? (update.problem ?? 'It installed it; restart it to run it.')
          : null,
      withheld: machine.releaseWithheld ? withheldText(machine.releaseWithheld) : null,
      noRelease:
        release === null &&
        machine.releaseWithheld === null &&
        releaseLine(machine.version) !== null,
      unreadable:
        release === null &&
        machine.releaseWithheld === null &&
        releaseLine(machine.version) === null
          ? unreadableText(machine.version)
          : null,
    };
  }

  /** A version Switch couldn't read: it then names it nothing, whatever release it has. */
  function unreadableText(version: string | null): string {
    return `This ${words.machineWord}'s controller version couldn't be read (${version === null ? 'it reported none' : `it reported "${version}"`}), so Switch can't tell whether it runs the release Switch names.`;
  }

  /** Why Switch names a device no release on the other line from the one it runs. */
  function withheldText(withheld: { named: string; running: string }): string {
    const dev = releaseLine(withheld.running) === 'prerelease';
    return dev
      ? `This ${words.machineWord} runs a development build (${withheld.running}). This server offers ${withheld.named}, a stable release, so it doesn't update this ${words.machineWord}. To move it, install the server's release on that ${words.machineWord}.`
      : `This ${words.machineWord} runs a stable release (${withheld.running}). This server offers ${withheld.named}, a development build, so it doesn't update this ${words.machineWord}. To move it, install the server's release on that ${words.machineWord}.`;
  }

  /**
   * What needs saying before the details: that it is offline, resting, removed
   * or never connected, that its controller is behind the release Switch names, and
   * which installed providers cannot run an agent. None for a healthy machine.
   * A provider merely never signed in there is said only when an agent on it
   * runs on that provider (`usedProviders`, the ids of the providers its
   * agents run on; null while they aren't known): a machine offers every
   * provider, and most go unused.
   */
  function machineNotices(
    machine: DeviceDetail,
    usedProviders: ReadonlySet<string> | null
  ): DeviceNotice[] {
    const connection = machineConnection(machine);
    if (machine.state === 'revoked')
      return [
        {
          key: 'connection',
          tone: 'idle',
          title: 'Removed',
          body: `${connection.title} It no longer runs agents and cannot reconnect.`,
        },
      ];
    const notices: DeviceNotice[] = [];
    if (machine.state !== 'online' && machine.rest)
      notices.push({
        key: 'connection',
        tone: connection.tone,
        title: connection.label,
        body: connection.title,
      });
    else if (machine.state === 'offline')
      notices.push({
        key: 'connection',
        tone: 'problem',
        title: 'Offline',
        body: `${connection.title} The agents placed on it do not run until it is back.`,
      });
    else if (
      machine.state === 'unknown' ||
      (machine.state !== 'online' && machine.connection === null)
    )
      notices.push({
        key: 'connection',
        tone: 'idle',
        title: 'Not connected yet',
        body: connection.title,
      });
    const release = controllerRelease(machine);
    // A device that updates itself says this on its Controller updates card.
    if (release.badge && !updatesItself(machine))
      notices.push({
        key: 'release',
        tone: release.badge.tone,
        title: `Controller: ${release.badge.label.toLowerCase()}`,
        body: release.title,
      });
    const stuck = machine.providers.filter(
      (p) =>
        !p.ready &&
        p.problem !== PROVIDER_NOT_INSTALLED &&
        (!neverSignedIn(p.problem) || usedProviders?.has(p.provider) === true)
    );
    if (stuck.length > 0)
      notices.push({
        key: 'providers',
        tone: 'warning',
        title:
          stuck.length === 1 ? 'A provider cannot run agents' : 'Some providers cannot run agents',
        body: stuck
          .map((p) => `${words.providerName(p.provider)}: ${p.problem ?? 'not ready'}`)
          .join(' · '),
      });
    return notices;
  }

  return {
    machineConnection,
    machineKindLabel,
    controllerRelease,
    controllerUpdates,
    machineNotices,
  };
}

/**
 * The last time Switch heard from the machine at all: now while it is
 * connected, else the latest of its status report, its connecting and its
 * going.
 */
export function lastContact(machine: DeviceDetail, now: Date): string | null {
  if (machine.state === 'online') return now.toISOString();
  const times = [
    machine.lastSeenAt,
    machine.connection?.connectedAt,
    machine.connection?.disconnectedAt,
  ]
    .filter((time): time is string => typeof time === 'string')
    .sort((a, b) => Date.parse(b) - Date.parse(a));
  return times[0] ?? null;
}

const OS_NAMES: Record<string, string> = {
  macos: 'macOS',
  darwin: 'macOS',
  linux: 'Linux',
  windows: 'Windows',
  win32: 'Windows',
};

/** Its operating system, version and architecture, as it reported them; null when it did not. */
export function platformLabel(platform: DeviceDetail['platform']): string | null {
  if (!platform) return null;
  const os = OS_NAMES[platform.os.toLowerCase()] ?? platform.os;
  return [platform.osVersion ? `${os} ${platform.osVersion}` : os, platform.arch]
    .filter(Boolean)
    .join(' · ');
}

const KIND_ORDER: Record<string, number> = { 'this-computer': 0, 'ssh-host': 1 };
const STATE_ORDER: Record<DeviceDetail['state'], number> = {
  online: 0,
  offline: 2,
  unknown: 3,
  revoked: 4,
};

/** Connected first, then resting (it comes back on its own), then offline, never connected, removed. */
function connectionRank(machine: DeviceDetail): number {
  return machine.state !== 'online' && machine.rest ? 1 : STATE_ORDER[machine.state];
}

/**
 * The machines in the order the page lists them, the removed ones apart: this
 * computer first, then its SSH hosts, then the rest, each by whether it is
 * connected (a resting Switch Cloud device just after the connected ones)
 * and then by name.
 */
export function arrangeMachines<M extends DeviceDetail>(
  machines: M[]
): {
  live: M[];
  removed: M[];
} {
  const rank = (machine: M) => KIND_ORDER[machine.local?.kind ?? ''] ?? 2;
  const sorted = [...machines].sort(
    (a, b) =>
      rank(a) - rank(b) || connectionRank(a) - connectionRank(b) || a.name.localeCompare(b.name)
  );
  return {
    live: sorted.filter((machine) => machine.state !== 'revoked'),
    removed: sorted
      .filter((machine) => machine.state === 'revoked')
      .sort((a, b) => (b.revokedAt ?? '').localeCompare(a.revokedAt ?? '')),
  };
}

/** How full a resource is, as "X free of Y", or null when the machine reported none of it. */
export function resourceLabel(
  free: number,
  total: number,
  format: (bytes: number) => string
): string | null {
  if (total <= 0) return null;
  return `${format(free)} free of ${format(total)}`;
}

/** How many sessions it runs, against its limit when it enforces one (a limit of 0 means none). */
export function sessionsLabel(resources: NonNullable<DeviceDetail['resources']>): string {
  return resources.sessionsMax > 0
    ? `${resources.sessionsRunning} of ${resources.sessionsMax}`
    : `${resources.sessionsRunning}`;
}

/** The groups the machines page filters by: what a machine is, as the person tells them apart. */
export type MachineCategory = 'cloud' | 'ssh-host' | 'computer';

export const MACHINE_CATEGORY_LABELS: Record<MachineCategory, string> = {
  cloud: 'Switch Cloud',
  'ssh-host': 'SSH hosts',
  computer: 'Computers',
};

/**
 * Which group a machine falls in: the Switch Cloud machine, an SSH host this
 * Console set up, or any other computer, this one and headless controllers
 * alike. An SSH host enrolled from another Console is a computer here, since
 * only the Console that set it up knows it is one.
 */
export function machineCategory(machine: Pick<DeviceDetail, 'local' | 'cloud'>): MachineCategory {
  if (machine.cloud) return 'cloud';
  if (machine.local?.kind === 'ssh-host') return 'ssh-host';
  return 'computer';
}

export function placedAgents(
  managed: {
    data: readonly { machine: { id: string } | null }[] | null | undefined;
    isError: boolean;
  },
  machineId: string
): PlacedAgents {
  if (managed.isError) return { kind: 'unreadable' };
  if (managed.data === undefined) return { kind: 'loading' };
  return {
    kind: 'known',
    count: (managed.data ?? []).filter((agent) => agent.machine?.id === machineId).length,
  };
}
