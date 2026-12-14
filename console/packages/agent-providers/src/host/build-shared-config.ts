import {
  sessionInput,
  type ModelSelection,
  type ProviderCapabilities,
  type RuntimeMode,
} from '../adapter';
import type { ManagedSkill } from './managed-skills';
import type { SharedHostConfig } from './shared-config';

export type SharedHostProvider = SharedHostConfig['start']['provider'];

export interface BuildSharedHostConfigInput {
  session: { sessionId: string; agentId: string; provider: SharedHostProvider };
  launch: {
    cwd: string;
    runtimeMode: RuntimeMode;
    env: Readonly<Record<string, string>>;
    model: ModelSelection | undefined;
  };
  capabilities: Pick<ProviderCapabilities, 'approvals' | 'userInput' | 'steering'>;
  execution: {
    credentialsPath: string;
    inheritEnv: readonly string[];
    binaryPath: string;
    codexConfig: string;
    skill: string;
    skills?: readonly ManagedSkill[];
    context: string;
    agentDefinition: { name: string; path: string } | undefined;
  };
  ids: { hostId: string; epoch: string; connectionId: string };
}

/** Build the shared SDK host contract from values already resolved by its caller. */
export function buildSharedHostConfig(input: BuildSharedHostConfigInput): SharedHostConfig {
  const model = input.launch.model
    ? {
        ...input.launch.model,
        ...(input.launch.model.options ? { options: { ...input.launch.model.options } } : {}),
      }
    : undefined;
  return {
    session: {
      sessionId: input.session.sessionId,
      agentId: input.session.agentId,
      hostId: input.ids.hostId,
      epoch: input.ids.epoch,
      provider: input.session.provider,
      status: 'starting',
      connectivity: 'online',
      pendingRequestIds: [],
      capabilities: {
        input: sessionInput(input.capabilities),
        approvals: input.capabilities.approvals,
        questions: input.capabilities.userInput,
        interrupt: true,
        reset: true,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
    },
    start: {
      provider: input.session.provider,
      input: {
        sessionId: input.session.sessionId,
        cwd: input.launch.cwd,
        runtimeMode: input.launch.runtimeMode,
        env: { ...input.launch.env },
        mcpServers: {},
        ...(model ? { model } : {}),
      },
    },
    roomConnection: { connectionId: input.ids.connectionId },
    execution: {
      credentialsPath: input.execution.credentialsPath,
      inheritEnv: [...input.execution.inheritEnv],
      binaryPath: input.execution.binaryPath,
      codexConfig: input.execution.codexConfig,
      skill: input.execution.skill,
      ...(input.execution.skills?.length ? { skills: [...input.execution.skills] } : {}),
      context: input.execution.context,
      ...(input.execution.agentDefinition
        ? { agentDefinition: { ...input.execution.agentDefinition } }
        : {}),
    },
  };
}
