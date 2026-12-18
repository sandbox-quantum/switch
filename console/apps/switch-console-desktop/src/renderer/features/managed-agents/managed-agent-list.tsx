import { byLatestDirectChat } from '@switch-console/chat-ui/model/agent-conversations';
import { machineRestSentence } from '@switch-console/chat-ui/model/cloud-machine-state';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@switch-console/chat-ui/primitives/tooltip';
import { Cloud, CloudMoon, CloudOff, Moon, Server, ServerOff } from 'lucide-react';
import { observer } from 'mobx-react-lite';
import { chatsStore } from '@renderer/features/chats/stores/chats';
import { agentCloudRest, CLOUD_REST_TEXT } from '@renderer/features/cloud-agents/cloud-rest';
import { useCloudMachines } from '@renderer/features/cloud-agents/use-cloud-agents';
import { isFrozenServer } from '@renderer/features/switch-servers/managed-server-state';
import { switchServersStore } from '@renderer/features/switch-servers/switch-servers-store';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useNavigate, useParams } from '@renderer/lib/layout/navigation-provider';
import { useWorkspaceSlots } from '@renderer/lib/layout/workspace-slots';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import { isCloudMachine, type ManagedAgentView } from '@shared/core/managed-agents/managed-agents';
import { getProvider, isValidProviderId } from '@shared/core/providers/agent-provider-registry';
import { type AgentPresence, SidebarAgentRow } from '../sidebar/agent-row';
import {
  disconnectedLast,
  type ManagedAgentState,
  managedAgentLabel,
  managedAgentState,
} from './managed-agent-state';
import { useMachineRest, useMachineRests } from './use-machine-rest';
import { useManagedAgents, useRunsOnThisComputer } from './use-managed-agents';

/**
 * The active server's managed agents: every one the server lists, whatever
 * machine it runs on and wherever it was created, in the same rows as the
 * agents this Console runs.
 */
export const ManagedAgentList = observer(function ManagedAgentList() {
  const serverId = switchServersStore.activeServerId;
  const agents = useManagedAgents(serverId);
  const restOf = useMachineRests(serverId, agents.data);
  const cloud = useCloudMachines(serverId);
  if (serverId === null) return null;
  // A frozen workspace's banner already says why nothing can be listed.
  const server = switchServersStore.serverById(serverId);
  if (agents.error && !(server && isFrozenServer(server)))
    return (
      <div role="alert" className="px-3 py-2 text-xs text-foreground-destructive">
        {failureText(agents.error, 'Managed agents could not be listed.')}
      </div>
    );
  if (!agents.data?.length) return null;
  const now = Date.now();
  const machines = Array.isArray(cloud.data) ? cloud.data : [];
  // Said once above the list, and only for a machine one of these agents runs on.
  const cloudAtRest =
    agents.data
      .map((agent) => agentCloudRest(agent.machine?.state, machineOf(machines, agent), now))
      .find((r) => r !== null) ?? null;
  // The chats store follows one server, and only while agent_chats is on there.
  const chats =
    chatsStore.serverId === serverId && chatsStore.userId !== null
      ? chatsStore.chats.values()
      : null;
  return (
    <div className="flex flex-col gap-[2px]" aria-label="Managed agents">
      {cloudAtRest && <CloudRestNotice rest={cloudAtRest} />}
      {disconnectedLast(byLatestDirectChat(agents.data, chats), restOf).map((agent) => (
        <ManagedAgentRow key={agent.agentId} agent={agent} />
      ))}
    </div>
  );
});

/** The cloud machine `agent` runs on, when it runs on one of the person's. */
function machineOf(machines: CloudMachine[], agent: ManagedAgentView): CloudMachine | undefined {
  const controllerId = agent.machine?.id;
  return controllerId === undefined
    ? undefined
    : machines.find((machine) => machine.controller_id === controllerId);
}

/**
 * Above the agents while Switch Cloud sleeps or wakes, so nobody takes its
 * agents for broken and clicks around while it comes back.
 */
function CloudRestNotice({ rest }: { rest: 'asleep' | 'waking' }) {
  const text = CLOUD_REST_TEXT[rest];
  return (
    <div
      role="status"
      className="mx-2 mb-1 flex items-start gap-2 rounded-md bg-background-tertiary px-2 py-1.5 text-xs"
    >
      <Moon aria-hidden="true" className="mt-0.5 h-3.5 w-3.5 shrink-0 text-foreground-muted" />
      <span>
        <span className="font-medium text-foreground">{text.title}</span>
        <span className="block text-foreground-muted">{text.detail}</span>
      </span>
    </div>
  );
}

const ManagedAgentRow = observer(function ManagedAgentRow({ agent }: { agent: ManagedAgentView }) {
  const { navigate } = useNavigate();
  const { currentView } = useWorkspaceSlots();
  const { params } = useParams('managedAgent');
  const label = managedAgentLabel(agent);
  const provider = agent.definition.provider;
  const rest = useMachineRest(agent);
  const state = managedAgentState(agent, rest);
  const thisComputer = useRunsOnThisComputer(agent);
  const machineDown = agent.machine !== null && agent.machine.state !== 'online';
  const machineLabel = agent.machine
    ? machineDown
      ? rest
        ? machineRestSentence(agent.machine.name, rest)
        : `${agent.machine.name} is ${agent.machine.state}. The agent resumes when it reconnects.`
      : `Runs on ${agent.machine.name}${agent.definition.directory ? ` · ${agent.definition.directory}` : ''}`
    : 'It has no machine to run on.';
  const providerName = isValidProviderId(provider) ? getProvider(provider)?.name : null;
  return (
    <SidebarAgentRow
      agentId={agent.agentId}
      label={label}
      iconUrl={agent.iconUrl}
      serverId={agent.serverId}
      providerId={isValidProviderId(provider) ? provider : null}
      isActive={currentView === 'managedAgent' && params.agentId === agent.agentId}
      depth={0}
      onOpen={() =>
        navigate('managedAgent', { serverId: agent.serverId, agentId: agent.agentId, name: label })
      }
      presence={{
        tone: PRESENCE_TONE[state.tone],
        label: state.detail ? `${state.label}: ${state.detail}` : state.label,
      }}
      dimmed={machineDown || state.tone === 'idle'}
      showProviderMark={false}
      title={providerName ? `${label} · ${providerName}` : label}
      marks={
        !thisComputer && (
          <Tooltip>
            <TooltipTrigger
              render={
                <span role="img" aria-label={machineLabel} className="flex shrink-0 items-center">
                  {agent.machine && isCloudMachine(agent.machine) ? (
                    machineDown &&
                    (rest === 'asleep' || rest === 'put-away' || rest === 'retained') ? (
                      <CloudMoon
                        aria-hidden="true"
                        className="h-3.5 w-3.5 shrink-0 text-foreground-muted"
                      />
                    ) : machineDown && rest !== 'waking' && rest !== 'starting' ? (
                      <CloudOff
                        aria-hidden="true"
                        className={`h-3.5 w-3.5 shrink-0 ${rest === 'stopped' ? 'text-foreground-muted' : 'text-foreground-destructive'}`}
                      />
                    ) : (
                      <Cloud
                        aria-hidden="true"
                        className="h-3.5 w-3.5 shrink-0 text-foreground-muted"
                      />
                    )
                  ) : machineDown || !agent.machine ? (
                    <ServerOff
                      aria-hidden="true"
                      className="h-3.5 w-3.5 shrink-0 text-foreground-destructive"
                    />
                  ) : (
                    <Server
                      aria-hidden="true"
                      className="h-3.5 w-3.5 shrink-0 text-foreground-muted"
                    />
                  )}
                </span>
              }
            />
            <TooltipContent>{machineLabel}</TooltipContent>
          </Tooltip>
        )
      }
      status={null}
      actions={null}
    />
  );
});

const PRESENCE_TONE: Record<ManagedAgentState['tone'], AgentPresence['tone']> = {
  ok: 'running',
  idle: 'stopped',
  problem: 'problem',
  busy: 'pending',
};
