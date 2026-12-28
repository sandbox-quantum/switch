import {
  type ParamSpec,
  placeholdersIn,
} from '@switch-console/switch-client/model/template-params';
import type { ParsedAgentEntry, UnsaidRuntime } from '@main/core/agent-templates/template-document';
import type { SlotStatus, SlotStep } from './creates-rail';

/** What a document is missing for one of its agents, in one sentence. */
export function unsaidMessage(unsaid: UnsaidRuntime): string {
  const what =
    unsaid.field === 'provider'
      ? `which coding agent runs ${unsaid.label}`
      : unsaid.field === 'location'
        ? `which machine ${unsaid.label} runs on`
        : `which directory ${unsaid.label} works in`;
  const fields = unsaid.field === 'location' ? ['location', 'machine'] : [unsaid.field];
  const said = fields.map((f) => `\`${f}:\``).join(' or ');
  const params = fields.map((f) => `\`${f}\``).join(' or ');
  return `The template never says ${what}. Give it a ${said} or declare a ${params} param.`;
}

/**
 * The params only the room part reads: written into the room document and
 * into no agent entry. They do nothing when the room is not created.
 */
export function roomOnlyParams(
  params: ParamSpec[],
  agents: Pick<ParsedAgentEntry, 'placeholders'>[],
  roomText: string
): Set<string> {
  const inRoom = new Set(placeholdersIn(roomText));
  return new Set(
    params
      .filter((p) => inRoom.has(p.name) && !agents.some((a) => a.placeholders.includes(p.name)))
      .map((p) => p.name)
  );
}

export type CreateStepStatus = 'waiting' | 'running' | 'done' | 'failed';

/** One call the page makes while creating, as a row of the creating screen. */
export type CreateStep = {
  key: string;
  label: string;
  status: CreateStepStatus;
  /** A problem that did not stop the run, such as a repository that could not be cloned. */
  warning?: string | null;
  /** Why the step failed, when it says. */
  error?: string | null;
};

export function createStepStatus(status: SlotStatus): CreateStepStatus {
  return status === 'created'
    ? 'done'
    : status === 'creating'
      ? 'running'
      : status === 'failed'
        ? 'failed'
        : 'waiting';
}

/**
 * The rows for one new agent: its directory, the agent, and who may address
 * it when the template sets that. Rows before the call in progress are done,
 * the one at it is running or failed, the ones after it wait.
 */
export function agentCreateSteps(
  index: number,
  agent: {
    name: string;
    status: SlotStatus;
    step: SlotStep | null;
    clones: boolean;
    setsPolicy: boolean;
    cloneWarning: string | null;
    /** A managed agent: the server makes it, its directory and who may address it in one call, on `machine`. */
    managed: { machine: string | null } | null;
    error: string | null;
  }
): CreateStep[] {
  if (agent.managed) {
    return [
      {
        key: `${index}:create`,
        label: agent.managed.machine
          ? `Create ${agent.name} on ${agent.managed.machine}`
          : `Create ${agent.name}`,
        status: createStepStatus(agent.status),
        error: agent.status === 'failed' ? agent.error : null,
      },
    ];
  }
  const order: SlotStep[] = agent.setsPolicy
    ? ['prepare', 'create', 'policy']
    : ['prepare', 'create'];
  const at = agent.step ? order.indexOf(agent.step) : -1;
  return order.map((step, k) => ({
    key: `${index}:${step}`,
    label:
      step === 'prepare'
        ? agent.clones
          ? `Prepare the directory of ${agent.name} and clone the repository`
          : `Prepare the directory of ${agent.name}`
        : step === 'create'
          ? `Create ${agent.name}`
          : `Set who can talk to ${agent.name}`,
    status:
      agent.status === 'created'
        ? 'done'
        : agent.status === 'idle' || k > at
          ? 'waiting'
          : k < at
            ? 'done'
            : createStepStatus(agent.status),
    warning: step === 'prepare' ? agent.cloneWarning : null,
    error: k === at && agent.status === 'failed' ? agent.error : null,
  }));
}
