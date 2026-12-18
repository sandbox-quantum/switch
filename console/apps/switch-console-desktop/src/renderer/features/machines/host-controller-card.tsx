import { Card } from '@switch-console/chat-ui/components/detail-card';
import { useQuery } from '@tanstack/react-query';
import { rpc } from '@renderer/lib/ipc';
import type {
  HostControllerReason,
  HostControllerRuns,
} from '@shared/core/host-controllers/host-controllers';

const REASONS: Record<HostControllerReason, string> = {
  chosen: 'You chose it when you set this host up.',
  dev_build: 'This host was set up from a development build of Switch Console.',
  no_release: 'The server named no release for the standard install when this host was set up.',
  no_systemd:
    'The standard install needs a systemd user manager with lingering on, which this host did not have.',
  no_npm: 'The standard install needs npm, which this host did not have.',
  not_linux: 'The standard install is for Linux hosts.',
  install_failed: 'The standard install was tried when this host was set up, and failed.',
  installed_before: 'This host was set up before the standard install existed.',
};

/** What the card says about the controller an SSH host runs, and why. */
export function hostControllerLines(runs: HostControllerRuns): string[] {
  if (runs.kind === 'standard')
    return [
      `The server’s release, installed at ${runs.installedVersion}. It updates itself to the release the server names.`,
    ];
  return [
    'This Switch Console’s own controller, which Console replaces when it updates.',
    REASONS[runs.reason],
  ];
}

/**
 * Console only: which agent controller an SSH host runs (the standard one,
 * updating itself from the server, or this Console's own) and why, with how
 * to change it. There is no switch: changing it means setting the host up
 * again.
 */
export function HostControllerCard({
  serverId,
  workspaceId,
  sshHost,
}: {
  serverId: string;
  workspaceId: string | null;
  sshHost: string;
}) {
  const overview = useQuery({
    queryKey: ['host-controller-overview', sshHost, serverId],
    queryFn: () => rpc.hostControllers.getOverview({ sshHost, serverId, workspaceId }),
  });
  const runs = overview.data?.runs;
  if (!runs) return null;
  return (
    <Card title="Agent controller">
      <div className="flex flex-col gap-1 text-sm text-foreground">
        {hostControllerLines(runs).map((line) => (
          <p key={line}>{line}</p>
        ))}
        <p className="text-xs text-foreground-muted">
          To change this, turn this host off and set it up again.
        </p>
      </div>
    </Card>
  );
}
