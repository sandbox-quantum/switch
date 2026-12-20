import type {
  HostControllerReason,
  HostControllerRuns,
} from '@shared/core/host-controllers/host-controllers';
import type { MachineDetail } from '@shared/core/managed-agents/managed-agents';

/** Console found this controller on the host at setup and took it back, rather than adding another. */
const TOOK_BACK = 'Took back the controller already on this host.';

const REASONS: Record<HostControllerReason | 'unknown', string> = {
  unknown:
    'A newer Switch Console set this host up with its own controller, for a reason this version can’t name.',
  chosen: 'You chose this Console’s controller when setting up this host.',
  dev_build: 'This is a development build of Switch Console, so it used its own controller.',
  no_release: 'This server does not name a controller release.',
  no_systemd: 'This host has no systemd user manager with lingering enabled.',
  no_npm: 'npm was not found on this host (neither beside node nor on PATH).',
  not_linux: 'Standard self-updating installs are only available on Linux hosts.',
  install_failed:
    'Installing the server’s release failed, so Console fell back to its own controller.',
  installed_before: 'Set up before standard self-updating installs were available.',
};

/**
 * What the card says about the controller an SSH host runs, and why. For the
 * standard one, the version is the one the device reports now (it moves on by
 * itself), against the release the server names; the version it was installed
 * at says only where it came from.
 */
export function hostControllerView(
  runs: HostControllerRuns,
  machine: Pick<MachineDetail, 'version' | 'release'> | null
): {
  title: string;
  lines: string[];
  badge: { label: string; tone: 'ok' | 'warning' } | null;
} {
  if (runs.kind === 'console')
    return {
      title: 'This Console’s controller',
      lines: [
        REASONS[runs.reason],
        ...(runs.detail ? [runs.detail] : []),
        ...(runs.tookBack ? [TOOK_BACK] : []),
      ],
      badge: null,
    };
  const running = machine?.version ?? null;
  const release = machine?.release ?? null;
  // Each version at most once: the server's release only when it differs
  // (the badge says "Up to date" otherwise), and where it came from only once
  // it has moved on from it.
  const names = release && !release.current ? `; the server names ${release.wanted}` : '';
  const installed =
    runs.installedVersion !== running ? ` (installed at ${runs.installedVersion})` : '';
  return {
    title: 'Standard self-updating controller',
    lines: [
      'Follows the controller release named by this Switch server.',
      running ? `Runs ${running}${installed}${names}.` : `Installed at ${runs.installedVersion}.`,
      ...(runs.tookBack ? [TOOK_BACK] : []),
    ],
    badge: release?.current
      ? { label: 'Up to date', tone: 'ok' }
      : release?.behind === true
        ? { label: 'Behind', tone: 'warning' }
        : null,
  };
}
