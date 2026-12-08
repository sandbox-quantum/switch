import { Card } from '@switch-console/chat-ui/components/detail-card';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { Spinner } from '@switch-console/chat-ui/primitives/spinner';
import { TonePill } from '@switch-console/chat-ui/primitives/tone-pill';
import { observer } from 'mobx-react-lite';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import { MachineProviders } from '@renderer/features/machines/machine-providers';
import {
  type DeviceGroup,
  devicesIn,
  machineConnection,
} from '@renderer/features/machines/machine-state';
import { RefreshFailed } from '@renderer/features/machines/refresh-failed';
import { useMachineDetails } from '@renderer/features/machines/use-machines';
import { useDeviceRests } from '@renderer/features/managed-agents/use-machine-rest';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';

/**
 * Settings → AI providers beside this computer: Switch Cloud above it, or the
 * person's other devices below, on the active server, each with its providers,
 * where they sign in, recheck or remove a login as on the device's own page.
 * Installing a provider there still happens on that device. Nothing shows on
 * a server without agent management, or while there are no other devices.
 */
export const DevicesProviders = observer(function DevicesProviders({
  group,
}: {
  group: DeviceGroup;
}) {
  const serverId = workspacesStore.activeServerId;
  if (!serverId) return null;
  return <DevicesOn serverId={serverId} group={group} />;
});

function DevicesOn({ serverId, group }: { serverId: string; group: DeviceGroup }) {
  const { navigate } = useNavigate();
  const machines = useMachineDetails(serverId);
  const restOf = useDeviceRests(serverId, machines.data);

  if (machines.data === undefined)
    return machines.isPending && group === 'others' ? <Spinner className="mt-4" /> : null;
  if (machines.data === null) return null;
  const devices = devicesIn(machines.data, group);
  if (devices.length === 0) return group === 'cloud' ? <SetUpCloud serverId={serverId} /> : null;
  const headingId = `devices-providers-${group}`;

  return (
    <section
      aria-labelledby={headingId}
      className={group === 'cloud' ? 'flex flex-col gap-3 pt-4' : 'flex flex-col gap-3 pb-6'}
    >
      {/* Switch Cloud's card names it; the others share a heading. */}
      <h2
        id={headingId}
        className={
          group === 'cloud' ? 'sr-only' : 'px-3 pt-2 text-[13px] font-semibold text-foreground'
        }
      >
        {group === 'cloud' ? 'Switch Cloud' : 'Your other devices'}
      </h2>
      {machines.error && group === 'others' && (
        <RefreshFailed error={machines.error} frozen={false} />
      )}
      {devices.map((machine) => {
        const connection = machineConnection({ ...machine, rest: restOf(machine) });
        return (
          <MachineProviders
            key={machine.id}
            serverId={serverId}
            machine={machine}
            title={
              <span className="flex items-center gap-2">
                <button
                  type="button"
                  className="cursor-pointer underline-offset-2 hover:underline"
                  onClick={() =>
                    navigate('machine', { serverId, machineId: machine.id, name: machine.name })
                  }
                >
                  {machine.name}
                </button>
                <TonePill
                  tone={connection.tone}
                  label={connection.label}
                  title={connection.title}
                />
              </span>
            }
          />
        );
      })}
    </section>
  );
}

/**
 * Where the person has no Switch Cloud machine but the workspace may claim
 * one (`hosted_agents`, and a cloud machine list the server answers): the
 * web dashboard's "set it up" card. Switch Cloud is set up by creating its
 * first agent there, so the button opens New agent on Switch Cloud.
 */
function SetUpCloud({ serverId }: { serverId: string }) {
  const offered = useFeatureFlags(serverId)['hosted_agents'] ?? false;
  const cloud = useCloudMachines(offered ? serverId : null);
  const showAddAgentModal = useShowModal('addAgentModal');
  if (!offered || !Array.isArray(cloud.data) || cloud.data.length > 0) return null;
  return (
    <section className="pt-4">
      <Card
        title="Switch Cloud"
        subtitle="Your Switch Cloud device isn't set up yet. It runs your agents while this computer is off. Set it up by creating an agent on it, then sign in to its AI providers here."
      >
        <Button
          variant="outline"
          size="sm"
          onClick={() =>
            showAddAgentModal({
              entryPoint: 'ai_providers',
              machine: null,
              cloudServerId: serverId,
            })
          }
        >
          Set up Switch Cloud
        </Button>
      </Card>
    </section>
  );
}
