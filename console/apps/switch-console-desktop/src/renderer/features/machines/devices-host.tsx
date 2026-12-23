import type {
  DeviceAgent,
  DeviceNotice,
  DevicesHost,
} from '@switch-console/chat-ui/contracts/devices';
import type { MachineRest } from '@switch-console/chat-ui/model/cloud-machine-state';
import type { Tone } from '@switch-console/chat-ui/primitives/tone-pill';
import { useQueryClient } from '@tanstack/react-query';
import { useMemo } from 'react';
import {
  CLOUD_MACHINES_KEY,
  useCloudMachines,
} from '@renderer/features/cloud-agents/use-cloud-agents';
import {
  managedAgentLabel,
  managedAgentState,
} from '@renderer/features/managed-agents/managed-agent-state';
import type { ManagedTone } from '@renderer/features/switch-servers/managed-server-state';
import { MessageBox } from '@renderer/features/switch-servers/server-page-ui';
import { AgentAvatar } from '@renderer/lib/components/agent-avatar';
import { toast } from '@renderer/lib/hooks/use-toast';
import { rpc } from '@renderer/lib/ipc';
import { useNavigate } from '@renderer/lib/layout/navigation-provider';
import { useShowModal } from '@renderer/lib/modal/modal-provider';
import type { ManagedAgentView, ManagedMachine } from '@shared/core/managed-agents/managed-agents';
import { providerDisplayName } from '@shared/core/providers/agent-provider-registry';
import { CONSOLE_DEVICE_WORDS } from './machine-state';
import { useDeviceActions } from './use-device-actions';

/** A notice's box, in the server page's hues. */
const NOTICE_TONE: Record<Tone, ManagedTone> = {
  ok: 'running',
  warning: 'attention',
  problem: 'failed',
  idle: 'stopped',
};

const AGENT_TONE: Record<ReturnType<typeof managedAgentState>['tone'], Tone> = {
  ok: 'ok',
  busy: 'warning',
  idle: 'idle',
  problem: 'problem',
};

function DeviceNoticeBox({ notice }: { notice: DeviceNotice }) {
  return (
    <MessageBox tone={NOTICE_TONE[notice.tone]} title={notice.title}>
      <p>{notice.body}</p>
    </MessageBox>
  );
}

/** One of the person's managed agents as a device's page lists it. */
function deviceAgent(agent: ManagedAgentView, rest: MachineRest | null): DeviceAgent {
  const state = managedAgentState(agent, rest);
  return {
    agentId: agent.agentId,
    name: managedAgentLabel(agent),
    iconUrl: agent.iconUrl,
    machine: agent.machine,
    state: { tone: AGENT_TONE[state.tone], label: state.label, detail: state.detail ?? null },
    folder: agent.status?.directory ?? agent.definition.directory,
    provider: providerDisplayName(agent.definition.provider) ?? agent.definition.provider,
    providerId: agent.definition.provider,
  };
}

/**
 * The person's managed agents query as the devices list and a device's page
 * read it. `restOf` says why a machine is not connected when that is no
 * trouble (`useMachineRests`).
 */
export function deviceAgents(
  managed: {
    data: ManagedAgentView[] | null | undefined;
    isError: boolean;
  },
  restOf: (machine: ManagedMachine | null) => MachineRest | null
): { data: DeviceAgent[] | null | undefined; isError: boolean } {
  return {
    data: managed.data
      ? managed.data.map((agent) => deviceAgent(agent, restOf(agent.machine)))
      : managed.data,
    isError: managed.isError,
  };
}

/**
 * The devices list's and a device's page's way to Switch on `serverId`: the
 * device actions through the main process, and Console's own pages, modals,
 * avatars and notice boxes.
 */
export function useDevicesHost(
  serverId: string,
  managed: ManagedAgentView[] | null | undefined
): DevicesHost {
  const { navigate } = useNavigate();
  const showAddAgentModal = useShowModal('addAgentModal');
  const showPlacement = useShowModal('agentPlacementModal');
  // One component per server, so a page's avatars are not drawn anew on each render.
  const avatar = useMemo(
    () =>
      function DeviceAgentAvatar({ agent, size }: { agent: DeviceAgent; size: number }) {
        return (
          <AgentAvatar
            agentId={agent.agentId}
            name={agent.name}
            iconUrl={agent.iconUrl}
            serverId={serverId}
            size={size}
          />
        );
      },
    [serverId]
  );
  const view = (agent: DeviceAgent) => managed?.find((each) => each.agentId === agent.agentId);
  const cloud = useCloudMachines(serverId);
  const queryClient = useQueryClient();
  return {
    words: CONSOLE_DEVICE_WORDS,
    useDeviceActions: function useServerDeviceActions(machine, placed) {
      return useDeviceActions(serverId, machine, placed);
    },
    openDevice: (machine) =>
      navigate('machine', { serverId, machineId: machine.id, name: machine.name }),
    ownerOf: null,
    openAgent: (agent) =>
      navigate('managedAgent', {
        serverId: view(agent)?.serverId ?? serverId,
        agentId: agent.agentId,
        name: agent.name,
      }),
    moveAgent: (agent) => {
      const found = view(agent);
      if (found) showPlacement({ agent: found });
    },
    newAgent: (machine) =>
      showAddAgentModal({
        entryPoint: 'machine_page',
        machine: { serverId, machineId: machine.id },
      }),
    AgentAvatar: avatar,
    Notice: DeviceNoticeBox,
    cloudUpdate: (machine) => {
      if (!machine.cloud) return null;
      const hosted = cloud.data?.find((candidate) => candidate.controller_id === machine.id);
      if (!hosted?.version) return null;
      return {
        version: hosted.version,
        sleeping: hosted.sleeping,
        start: (request) =>
          rpc.switchServers.updateCloudMachine(serverId, hosted.machine_id, request),
        onChanged: () => void queryClient.invalidateQueries({ queryKey: [CLOUD_MACHINES_KEY] }),
        notify: (text) => toast({ title: text }),
      };
    },
  };
}
