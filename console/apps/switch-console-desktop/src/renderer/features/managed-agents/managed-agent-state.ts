import {
  type CloudMachineRest,
  cloudMachineRest,
} from '@renderer/features/cloud-agents/cloud-machine-state';
import type { CloudMachine } from '@shared/core/cloud-agents/cloud-agents';
import {
  isCloudMachine,
  type ManagedAgentView,
  type ManagedMachine,
  type OwnedMachine,
} from '@shared/core/managed-agents/managed-agents';
import { providerDisplayName } from '@shared/core/providers/agent-provider-registry';

export type ManagedAgentState = {
  label: string;
  tone: 'ok' | 'busy' | 'idle' | 'problem';
  /** Why, in the machine's words, when it reported a reason. */
  detail: string | null;
};

/**
 * Why the agent's machine is not connected when that is no trouble, from the
 * owner's cloud machines as the server lists them (null before they are read,
 * or where the server has none): only a Switch Cloud machine can be resting,
 * and only while its controller is not connected.
 */
export function agentMachineRest(
  machine: ManagedMachine | null,
  cloudMachines: readonly CloudMachine[] | null,
  now: number
): CloudMachineRest {
  if (!machine || !machineMayRest(machine)) return null;
  const cloud = cloudMachines?.find((candidate) => candidate.controller_id === machine.id);
  return cloud ? cloudMachineRest(cloud, now) : null;
}

/** Whether the machine is not connected for a reason Switch Cloud can explain. */
export function machineMayRest(machine: ManagedMachine): boolean {
  return isCloudMachine(machine) && machine.state !== 'online' && machine.state !== 'revoked';
}

const RESTING: Record<NonNullable<CloudMachineRest>, ManagedAgentState> = {
  asleep: { label: 'Asleep', tone: 'idle', detail: 'wakes on the next message' },
  'put-away': { label: 'Asleep', tone: 'idle', detail: 'start its machine to wake it' },
  stopped: { label: 'Machine stopped', tone: 'idle', detail: 'start its machine to run it' },
  waking: { label: 'Waking up', tone: 'busy', detail: null },
};

/** How a resting machine is said in a sentence about it, by name. */
export function machineRestSentence(name: string, rest: NonNullable<CloudMachineRest>): string {
  switch (rest) {
    case 'asleep':
      return `${name} is asleep. It wakes on the next message.`;
    case 'put-away':
      return `${name} is asleep. Start it from its device page to wake it.`;
    case 'stopped':
      return `${name} is stopped. Start it from its device page to run the agent.`;
    case 'waking':
      return `${name} is waking up.`;
  }
}

/**
 * How a managed agent is doing, from what the server says of it and of its
 * machine. `rest` is why its machine is not connected when that is no trouble
 * (`agentMachineRest`).
 */
export function managedAgentState(
  agent: ManagedAgentView,
  rest: CloudMachineRest
): ManagedAgentState {
  const status = agent.status;
  const detail = status?.detail ?? status?.reason ?? null;
  if (!agent.machine) return { label: 'No machine', tone: 'problem', detail: null };
  if (agent.machine.state === 'revoked')
    return { label: 'Machine removed', tone: 'problem', detail: null };
  if (agent.desiredState === 'stopped') {
    const stillUp =
      status && ['pending', 'starting', 'running', 'stopping'].includes(status.process);
    return stillUp
      ? { label: 'Stopping', tone: 'busy', detail: null }
      : { label: 'Stopped', tone: 'idle', detail: null };
  }
  if (agent.machine.state !== 'online')
    return rest ? RESTING[rest] : { label: 'Machine offline', tone: 'problem', detail: null };
  if (!status) return { label: 'Starting', tone: 'busy', detail: null };
  switch (status.process) {
    case 'running':
      return status.attached
        ? { label: 'Running', tone: 'ok', detail: null }
        : { label: 'Connecting', tone: 'busy', detail };
    case 'crashed':
    case 'failed':
      return { label: 'Failed', tone: 'problem', detail };
    case 'pending':
    case 'starting':
    case 'stopped':
      return { label: 'Starting', tone: 'busy', detail };
    default:
      return { label: status.process, tone: 'busy', detail };
  }
}

/**
 * Where a machine makes an agent's workspace when the agent names no directory:
 * its workspaces folder, then the agent's name. Null when the machine has not
 * said where it keeps them, or there is no name yet.
 */
export function machineWorkspaceFor(machine: OwnedMachine, name: string): string | null {
  const dir = machine.workspacesDir;
  if (dir === null || name.trim() === '') return null;
  const separator = dir.includes('\\') && !dir.includes('/') ? '\\' : '/';
  return `${dir.replace(/[\\/]+$/, '')}${separator}${name.trim()}`;
}

export function managedAgentLabel(agent: ManagedAgentView): string {
  return agent.displayName || agent.name;
}

/**
 * What is wrong with where the agent runs, in a sentence, or null when nothing
 * is. `machine` is the owner's machine as the server lists it, null while that
 * list is not in (or no longer names it), when only the agent's own copy of its
 * machine is known.
 */
export function machineProblem(
  agent: ManagedAgentView,
  machine: OwnedMachine | null,
  rest: CloudMachineRest
): string | null {
  if (!agent.machine) return 'This agent is placed on no machine, so nothing runs it.';
  const name = agent.machine.name;
  if (agent.machine.state === 'revoked')
    return `${name} was removed from your machines, so nothing runs this agent.`;
  if (agent.machine.state !== 'online')
    return rest ? null : `${name} stopped answering. The agent resumes when it reconnects.`;
  const state = managedAgentState(agent, rest);
  if (state.tone === 'problem')
    return state.detail ?? `The agent ${state.label.toLowerCase()} on ${name}.`;
  const provider = machine?.providers.find((entry) => entry.provider === agent.definition.provider);
  if (provider && !provider.ready) {
    const label = providerDisplayName(provider.provider) ?? provider.provider;
    return `${label} is not ready on ${name}${provider.problem ? `: ${provider.problem}` : ''}.${provider.detail ? ` ${provider.detail}` : ''}`;
  }
  return null;
}

/**
 * The colour of the dot beside the agent's machine: green when all is well,
 * red on a problem, grey otherwise, a resting cloud machine included.
 */
export function machineTone(
  agent: ManagedAgentView,
  machine: OwnedMachine | null,
  rest: CloudMachineRest
): 'ok' | 'problem' | 'idle' {
  if (machineProblem(agent, machine, rest) !== null) return 'problem';
  return managedAgentState(agent, rest).tone === 'ok' ? 'ok' : 'idle';
}
