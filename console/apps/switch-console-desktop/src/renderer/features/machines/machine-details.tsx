import { DeviceDetails } from '@switch-console/chat-ui/components/device-details';
import type { DeviceCloudUpdate } from '@switch-console/chat-ui/contracts/devices';
import { CloudMachineCard } from '@renderer/features/cloud-agents/cloud-machine-card';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import {
  useDeviceRests,
  useMachineRests,
} from '@renderer/features/managed-agents/use-machine-rest';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspaceDisplayName } from '@renderer/features/workspaces/workspace-title';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import type { MachineDetail, ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { DevicePermissionsCard } from './device-permissions-card';
import { deviceAgents, useDevicesHost } from './devices-host';
import { HostControllerCard } from './host-controller-card';
import { MachineProviders } from './machine-providers';

/**
 * One device's page, as the shared device page draws it, with what only
 * Console shows there: the Switch Cloud machine's card, its providers through
 * the main process, and this computer's permissions.
 */
export function MachineDetails({
  serverId,
  machine,
  managed,
}: {
  serverId: string;
  machine: MachineDetail;
  /** The person's managed agents, as their list query has them. */
  managed: { data: ManagedAgentView[] | null | undefined; isError: boolean };
}) {
  // Null until the list is read (or when it could not be): nothing can then be said about whose an agent is.
  const mine = managed.isError || managed.data === undefined ? null : (managed.data ?? []);
  const host = useDevicesHost(serverId, managed.data);
  const restOf = useMachineRests(serverId, managed.data);
  const rest = useDeviceRests(serverId, [machine])(machine);
  const owner = switchServersStore.statusFor(serverId)?.user?.name ?? null;
  const detail = { ...machine, rest };

  return (
    <DeviceDetails
      machine={detail}
      managed={deviceAgents(managed, restOf)}
      owner={owner}
      host={host}
      cloudMachine={
        <CloudMachineSection
          serverId={serverId}
          machine={machine}
          update={host.cloudUpdate(detail)}
        />
      }
      providers={<MachineProviders serverId={serverId} machine={machine} />}
      extra={
        machine.local?.kind === 'this-computer' ? (
          <DevicePermissionsCard serverId={serverId} agents={mine} />
        ) : machine.local?.kind === 'ssh-host' ? (
          <HostControllerCard
            serverId={serverId}
            workspaceId={workspacesStore.active?.id ?? null}
            sshHost={machine.local.sshHost}
            machine={machine}
          />
        ) : null
      }
    />
  );
}

/**
 * The Switch Cloud machine's power and disk, and starting and stopping it:
 * the cloud machine as Switch runs it, beside the controller on it that this
 * page is about.
 */
function CloudMachineSection({
  serverId,
  machine,
  update,
}: {
  serverId: string;
  machine: MachineDetail;
  update: DeviceCloudUpdate | null;
}) {
  const cloud = useCloudMachines(serverId);
  const hosted = cloud.data?.find((candidate) => candidate.controller_id === machine.id);
  if (cloud.error)
    return (
      <p role="alert" className="text-sm text-destructive">
        {failureText(cloud.error, 'Could not read the cloud machine.')}
      </p>
    );
  if (!hosted) return null;
  // Each workspace has its own cloud device: say whose this one is.
  const active = workspacesStore.active;
  const server = active ? switchServersStore.serverById(active.serverId) : null;
  const workspace = active && server ? workspaceDisplayName(active, server) : null;
  return (
    <>
      <CloudMachineCard machine={hosted} serverId={serverId} update={update} />
      {workspace && (
        <p className="text-xs text-foreground-muted">
          This cloud device belongs to {workspace}. Its files stay in this workspace.
        </p>
      )}
    </>
  );
}
