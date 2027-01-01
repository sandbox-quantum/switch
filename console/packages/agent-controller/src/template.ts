import { randomUUID } from 'node:crypto';
import {
  agentLaunchDefinitionSchema,
  controllerConnectionId,
  EXECUTION_INHERIT_ENV,
  providerRuntime,
  runtimeModeFor,
  sessionInput,
  type ProviderCapabilities,
  type RoomDefinition,
  type SharedHostConfig,
  sharedConfigSchema,
} from '@switch-console/agent-providers';
import { advancedConfigProblem, sessionLaunchConfig } from '@switch-console/plugins/agents';
import type { LocalAppMcpServers } from './local-apps-mcp';
import { MODEL_LOGIN_FIELD } from './model-logins';

/**
 * The advanced configuration field holding the context size, in tokens, at
 * which an agent's session compacts as soon as a turn ends. The session host
 * applies it, not the provider.
 */
export const COMPACT_AT_TOKENS_FIELD = 'compactAtTokens';

/** The agent's early-compaction threshold, or undefined when it leaves compaction to the provider. */
function compactAtTokens(config: AgentDefinition['advanced_config']): number | undefined {
  const value = config[COMPACT_AT_TOKENS_FIELD];
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : undefined;
}
import type { AgentDefinition, Provider } from './schemas';

/** By provider and executable: whether a session can steer can follow the executable. */
const capabilityCache = new Map<string, ProviderCapabilities>();

/** What the provider's adapter says it can do; the session record advertises the same. */
function adapterCapabilities(provider: Provider, binaryPath: string | null): ProviderCapabilities {
  const key = `${provider}\u0000${binaryPath ?? ''}`;
  const cached = capabilityCache.get(key);
  if (cached) return cached;
  const adapter = providerRuntime(provider).createAdapter({
    binaryPath: binaryPath ?? undefined,
    logger: undefined,
    skill: '',
    serviceSkills: [],
  });
  capabilityCache.set(key, adapter.capabilities);
  return adapter.capabilities;
}

/** The session id the watcher's template carries, as Console names it. */
export function watcherSessionId(agentId: string): string {
  return `watcher-${agentId}`;
}

/**
 * What keeps an agent's advanced configuration from being applied as defined,
 * naming the field, or null when nothing does. The server checked the values
 * against its fields when the definition was written; what is left to refuse
 * here is a field this build's plugin does not apply, or a value of a shape it
 * cannot apply, rather than ignore it: a newer server may send one an older
 * controller cannot apply.
 */
export function advancedConfigDefinitionProblem(
  provider: Provider,
  definition: Pick<AgentDefinition, 'name' | 'model' | 'advanced_config' | 'instructions'>
): string | null {
  const problem = advancedConfigProblem(provider, providerSettings(definition.advanced_config));
  if (problem) return problem;
  const agent = launchFor(provider, definition, '').agent;
  if (!agent) return null;
  const parsed = agentLaunchDefinitionSchema.safeParse(agent.definition);
  if (parsed.success) return null;
  const problems = parsed.error.issues
    .map((issue) => `${issue.path.join('.') || 'definition'}: ${issue.message}`)
    .join('; ');
  return `The advanced configuration has settings a session cannot start with (${problems}).`;
}

/** The permission mode the agent definition a session of this agent runs as names; null for none. */
export function launchPermissionMode(
  provider: Provider,
  definition: Pick<AgentDefinition, 'name' | 'model' | 'advanced_config' | 'instructions'>
): string | null {
  const mode = launchFor(provider, definition, '').agent?.definition.permissionMode;
  return typeof mode === 'string' ? mode : null;
}

function launchFor(
  provider: Provider,
  definition: Pick<AgentDefinition, 'name' | 'model' | 'advanced_config' | 'instructions'>,
  cwd: string
) {
  return sessionLaunchConfig({
    provider,
    slug: definition.name,
    description: '',
    cwd,
    model: definition.model,
    advancedConfig: providerSettings(definition.advanced_config),
    instructions: definition.instructions,
  });
}

type RoomSettings = NonNullable<AgentDefinition['room_settings']>[string];

/**
 * The agent's definition as it stands in a room where it has settings of its
 * own: the room's model in place of the agent's, the room's advanced
 * configuration merged over the agent's, and the room's instructions after
 * the agent's.
 */
export function definitionInRoom<
  D extends Pick<AgentDefinition, 'name' | 'model' | 'advanced_config' | 'instructions'>,
>(definition: D, room: RoomSettings): D {
  const extra = room.instructions?.trim();
  return {
    ...definition,
    model: room.model ?? definition.model,
    advanced_config: { ...definition.advanced_config, ...room.advanced_config },
    instructions: extra
      ? definition.instructions.trim()
        ? `${definition.instructions.trimEnd()}\n\n${extra}`
        : extra
      : definition.instructions,
  };
}

/** What the watcher's template carries for one room: its launch, as `buildWatcherTemplate` lays one out. */
function roomDefinition(
  launch: ReturnType<typeof launchFor>,
  compactAt: number | undefined
): RoomDefinition {
  return {
    ...(compactAt !== undefined ? { compactAtTokens: compactAt } : {}),
    ...(launch.model ? { model: launch.model } : {}),
    ...(launch.settings ? { settings: launch.settings } : {}),
    ...(launch.agent
      ? {
          agentName: launch.agent.name,
          agentDefinition: agentLaunchDefinitionSchema.parse(launch.agent.definition),
        }
      : {}),
    codexConfig: launch.codexConfig,
    skill: launch.skill,
    context: launch.context,
    instructions: launch.instructions,
  };
}

/**
 * An agent's advanced configuration but the box model login it picks
 * (`modelLogin`), which the controller reads to choose its login
 * (`modelLoginOf`) and no provider's session applies.
 */
function providerSettings(
  config: AgentDefinition['advanced_config']
): AgentDefinition['advanced_config'] {
  const { [MODEL_LOGIN_FIELD]: _picked, [COMPACT_AT_TOKENS_FIELD]: _compactAt, ...rest } = config;
  return rest;
}

/**
 * The configuration a managed agent's room watcher runs from: the same
 * `SharedHostConfig` Console's `buildSharedHostConfig` writes for a watcher, so
 * the sessions it starts behave as Console-started ones do. The model, the
 * advanced configuration and the instructions are applied as Console applies
 * its own agents' (`sessionLaunchConfig`). Validated before it is returned; a
 * template the host would refuse is a bug here, not on the host.
 *
 * Differences from Console, all because v1's definition does not carry them:
 * no per-location environment or shell setup, and no description for the
 * agent definition Claude Code runs as, which takes the agent's name instead.
 */
export function buildWatcherTemplate(input: {
  agentId: string;
  provider: Provider;
  definition: Pick<
    AgentDefinition,
    | 'name'
    | 'model'
    | 'advanced_config'
    | 'instructions'
    | 'skills'
    | 'auto_approve'
    | 'auto_mode'
    | 'room_settings'
  >;
  cwd: string;
  credentialsPath: string;
  binaryPath: string | null;
  /** Local-app broker servers published by Console, when this controller runs beside it. */
  localAppMcp?: LocalAppMcpServers;
}): SharedHostConfig {
  const { provider } = input;
  const capabilities = adapterCapabilities(provider, input.binaryPath);
  const sessionId = watcherSessionId(input.agentId);
  const launch = launchFor(provider, input.definition, input.cwd);
  const roomDefinitionFor = (definition: typeof input.definition) =>
    roomDefinition(
      launchFor(provider, definition, input.cwd),
      compactAtTokens(definition.advanced_config)
    );
  const compactAt = compactAtTokens(input.definition.advanced_config);
  const rooms = Object.fromEntries(
    Object.entries(input.definition.room_settings ?? {}).map(([roomId, room]) => [
      roomId,
      roomDefinitionFor(definitionInRoom(input.definition, room)),
    ])
  );
  const runtimeMode = runtimeModeFor({
    autoApprove: input.definition.auto_approve,
    autoMode: input.definition.auto_mode,
  });
  return sharedConfigSchema.parse({
    session: {
      sessionId,
      agentId: input.agentId,
      hostId: randomUUID(),
      epoch: randomUUID(),
      provider,
      status: 'starting',
      connectivity: 'online',
      pendingRequestIds: [],
      capabilities: {
        input: sessionInput(capabilities),
        approvals: capabilities.approvals,
        questions: capabilities.userInput,
        interrupt: true,
        reset: true,
        compact: false,
        modelChange: false,
        attachmentMimeTypes: [],
      },
    },
    start: {
      provider,
      input: {
        sessionId,
        cwd: input.cwd,
        runtimeMode,
        env: {},
        mcpServers: { ...input.localAppMcp?.mcpServers },
        ...(input.localAppMcp && input.localAppMcp.connectorMcpServers.length > 0
          ? { connectorMcpServers: [...input.localAppMcp.connectorMcpServers] }
          : {}),
        ...(launch.agent
          ? {
              agentName: launch.agent.name,
              agentDefinition: agentLaunchDefinitionSchema.parse(launch.agent.definition),
            }
          : {}),
        ...(launch.model ? { model: launch.model } : {}),
        ...(launch.settings ? { settings: launch.settings } : {}),
      },
    },
    roomConnection: { connectionId: controllerConnectionId(input.agentId) },
    ...(compactAt !== undefined ? { compactAtTokens: compactAt } : {}),
    ...(Object.keys(rooms).length ? { rooms } : {}),
    execution: {
      credentialsPath: input.credentialsPath,
      inheritEnv: [...EXECUTION_INHERIT_ENV],
      ...(input.binaryPath ? { binaryPath: input.binaryPath } : {}),
      codexConfig: launch.codexConfig,
      ...(provider === 'codex' ? { defaultCodexSandbox: true } : {}),
      skill: launch.skill,
      ...(input.definition.skills?.length ? { skills: input.definition.skills } : {}),
      context: launch.context,
      instructions: launch.instructions,
    },
  } satisfies SharedHostConfig);
}
