import {
  type DeviceFilter,
  DevicesGrid,
  DevicesHeader,
  shownFilter,
} from '@switch-console/chat-ui/components/devices-settings';
import {
  MACHINE_CATEGORY_LABELS,
  type MachineCategory,
} from '@switch-console/chat-ui/model/device-state';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import {
  useDeviceRests,
  useMachineRests,
} from '@renderer/features/managed-agents/use-machine-rest';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { isFrozenServer } from '@renderer/features/switch-servers/managed-server-state';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import { deviceAgents, useDevicesHost } from './devices-host';
import { addDeviceRefusal, emptyCategoryText } from './machine-state';
import { RefreshFailed } from './refresh-failed';
import { useMachineDetails } from './use-machines';

/**
 * Settings → Devices: the computers that run the signed-in person's managed
 * agents on the server the window is on, one card each, opening its page.
 * The server returns the whole list in one response, unpaged, and only this
 * person's own devices.
 */
export const DevicesSettingsPage = observer(function DevicesSettingsPage() {
  const serverId = workspacesStore.activeServerId;
  const server = switchServersStore.servers.find((s) => s.id === serverId);
  const [filter, setFilter] = useState<DeviceFilter>('all');
  // The Cloud filter is shown only where the server runs Switch Cloud machines.
  const cloudOffered = useFeatureFlags(serverId)['hosted_agents'] ?? false;
  const categories = (Object.keys(MACHINE_CATEGORY_LABELS) as MachineCategory[]).filter(
    (category) => category !== 'cloud' || cloudOffered
  );
  const showAddMachineModal = useShowModal('addMachineModal');
  // Not offered where no other device could reach the server; the page says why instead.
  const addDeviceRefused = server ? addDeviceRefusal(server) : null;

  const filterShown = shownFilter(filter, categories);

  return (
    <>
      <DevicesHeader
        description="Devices that host your agents on Switch Rooms."
        categories={categories}
        filter={filter}
        onFilterChange={setFilter}
        onAddDevice={
          serverId && addDeviceRefused === null ? () => showAddMachineModal({ serverId }) : null
        }
      />
      {serverId === null || !server ? (
        <p className="pt-4 text-sm text-foreground-muted">Pick a workspace to see its devices.</p>
      ) : (
        <DevicesBody
          serverId={serverId}
          server={server}
          filter={filterShown}
          frozen={isFrozenServer(server)}
          addDeviceRefused={addDeviceRefused}
        />
      )}
    </>
  );
});

function DevicesBody({
  serverId,
  server,
  filter,
  frozen,
  addDeviceRefused,
}: {
  serverId: string;
  server: SwitchServer;
  filter: DeviceFilter;
  frozen: boolean;
  /** Why Add device is not offered here, or null where it is. */
  addDeviceRefused: string | null;
}) {
  const machines = useMachineDetails(serverId);
  const managed = useManagedAgents(serverId);
  const host = useDevicesHost(serverId, managed.data);
  const restOf = useMachineRests(serverId, managed.data);
  const deviceRestOf = useDeviceRests(serverId, machines.data);

  // A frozen workspace's banner already says why the server cannot answer.
  if (machines.error && !machines.data)
    return frozen ? (
      <p className="pt-4 text-sm text-foreground-muted">
        Devices show here once the server answers again.
      </p>
    ) : (
      <p role="alert" className="pt-4 text-sm text-destructive">
        {failureText(machines.error, 'Could not load your devices.')}
      </p>
    );
  if (machines.data === undefined) return <Spinner className="mt-4" />;
  if (machines.data === null)
    return (
      <p className="pt-4 text-sm text-foreground-muted">
        This server does not have agent management turned on.
      </p>
    );

  return (
    <DevicesGrid
      machines={machines.data.map((machine) => ({ ...machine, rest: deviceRestOf(machine) }))}
      managed={deviceAgents(managed, restOf)}
      filter={filter}
      notices={
        <>
          {machines.error && <RefreshFailed error={machines.error} frozen={frozen} />}
          {addDeviceRefused && (
            <p role="note" className="text-sm text-foreground-muted">
              {addDeviceRefused}
            </p>
          )}
        </>
      }
      emptyText={{
        none: addDeviceRefused
          ? 'No devices yet. This computer joins when you run a managed agent on it.'
          : 'No devices yet. This computer joins when you run a managed agent on it, and so does an SSH host; a standalone machine joins once it is enrolled.',
        category: (category) => emptyCategoryText(category, server),
      }}
      host={host}
    />
  );
}
