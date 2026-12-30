import {
  CommandNotRecordedError,
  sessionCommandStatus,
  submitSessionCommand,
} from './session-commands';
import { stopSharedSession } from './stop-shared-session';
export { stopSharedSession } from './stop-shared-session';
import { announceSessionIssue, recordRemoteHostFailure } from './host-failures';
import { reconcileInitialPrompt } from './initial-prompt';
import { stopLegacySidecar } from './legacy-sidecar';
import { localWatcherRoot, readLocalHostFailure, startLocalSession } from './local-host';
import { deploySharedHost, resolveWatcherRoot } from './shared-host-deployment';
import { withSidecar } from './sidecar-control';
import { ensureWatcherCanContinueCliConversation } from './watcher-bundle-check';
export { deploySharedHost } from './shared-host-deployment';
import { randomUUID } from 'node:crypto';
import { join, posix } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import {
  agentLaunchDefinitionSchema,
  controllerConnectionId,
  EXECUTION_INHERIT_ENV,
  type HostStartSource,
  providerAgentEnvironment,
  providerRuntime,
  runtimeModeFor,
  SessionHostFailedError,
  sessionInput,
  sharedConfigSchema,
  sharedSessionRoot,
  type SharedHostConfig,
} from '@switch-console/agent-providers';
import { sessionLaunchFrom } from '@switch-console/plugins/agents';
import {
  commandStatusSchema,
  hasOwnActivity,
  type Snapshot,
} from '@switch-console/shared/session-v1';
import {
  AgentManagedByControllerError,
  managedRecordFor,
} from '@main/core/agent-migration/managed-agents-store';
import { providerAdapterRegistry } from '@main/core/agent-runtime/impl/provider-adapter-registry';
import type { AgentRuntimeProvider } from '@main/core/agent-runtime/types';
import { agentLaunchConfig } from '@main/core/agents/agent-launch-config';
import { getAgentById } from '@main/core/agents/getAgentById';
import { agentSettingsRelativePath } from '@main/core/agents/switch-settings-paths';
import { hostDependencyStore } from '@main/core/dependencies/host-dependency-store';
import { featureFlagsService } from '@main/core/feature-flags/feature-flags';
import { localAppsService } from '@main/core/local-apps/service';
import type { LocationTransport } from '@main/core/locations/location-transport';
import { ensureServerSessionReady } from '@main/core/managed-switch-server/session-readiness';
import { getPlugin } from '@main/core/providers/plugin-registry';
import { cliConversationForkInFlight } from '@main/core/sessions/cli-conversation-forks';
import { setInitialPromptDelivery } from '@main/core/sessions/operations/set-initial-prompt-delivery';
import { loadSessionWithAgent } from '@main/core/sessions/session-join';
import { getPersistedRoomConnection } from '@main/core/switch-rooms/session-room-store';
import { switchNotificationPoller } from '@main/core/switch-rooms/switch-notification-poller';
import { switchRoomService } from '@main/core/switch-rooms/switch-room-service';
import { workspaceServer } from '@main/core/workspaces/workspace-session';
import { log } from '@main/lib/logger';
import { providerNamesSentence } from '@shared/core/providers/agent-provider-registry';
import { makeHookSessionId } from '@shared/core/providers/hook-session-id';
import type { Session } from '@shared/core/sessions/sessions';
import { JournalUnavailableError } from './host-journal';
import { currentSnapshot } from './transcripts';

/** A host that stopped on an interrupted reset is online and waits for the user's explicit reset. */
function awaitingResetDecision(snapshot: Snapshot): boolean {
  return (
    snapshot.session.status === 'error' &&
    snapshot.session.capabilities.reset === true &&
    !snapshot.turns.some((turn) => turn.status === 'queued' || turn.status === 'running') &&
    !snapshot.requests.some((request) => request.state === 'open' || request.state === 'submitting')
  );
}

function launchSettled(snapshot: Snapshot): boolean {
  return (
    ['ready', 'running', 'stopped'].includes(snapshot.session.status) ||
    awaitingResetDecision(snapshot)
  );
}

export class SharedAgentRuntime implements AgentRuntimeProvider {
  private workspaceId: string | null = null;
  private starting: Promise<void> | null = null;
  private opened: Promise<void> | null = null;
  private startupError: string | null = null;
  private startupStage = 'Preparing the session…';

  startupStatus() {
    return {
      status: this.startupError
        ? ('error' as const)
        : this.starting
          ? ('starting' as const)
          : ('ready' as const),
      message: this.startupError ?? (this.starting ? this.startupStage : null),
    };
  }
  constructor(
    private readonly transport: LocationTransport,
    private readonly params: {
      sessionId: string;
      sessionPath: string;
      sessionEnvVars: Record<string, string>;
      shellSetup?: string;
    }
  ) {}

  hostCameUp(): void {
    if (!this.starting) this.setStartupError(null);
  }

  private setStartupError(error: string | null): void {
    if (this.startupError === error) return;
    this.startupError = error;
    announceSessionIssue(this.params.sessionId);
  }

  async start(
    session: Session,
    isResuming?: boolean,
    initialPrompt?: string,
    startSource: HostStartSource | null = null
  ): Promise<void> {
    if (this.starting) return this.opened ?? this.starting;
    this.setStartupError(null);
    let connected!: () => void;
    let failed!: (error: unknown) => void;
    this.opened = new Promise<void>((resolve, reject) => {
      connected = resolve;
      failed = reject;
    });
    this.starting = this.open(
      session,
      initialPrompt,
      isResuming ?? false,
      false,
      startSource,
      connected
    );
    void this.starting
      .then(connected, (error: unknown) => {
        this.setStartupError(error instanceof Error ? error.message : String(error));
        log.error('Background session startup failed', {
          sessionId: session.id,
          error: this.startupError,
        });
        failed(error);
      })
      .finally(() => {
        this.starting = null;
      });
    return this.opened;
  }

  private async open(
    session: Session,
    initialPrompt: string | undefined,
    isResuming: boolean,
    restart: boolean,
    startSource: HostStartSource | null,
    connected: () => void
  ): Promise<void> {
    this.startupStage = 'Preparing the session on its host…';
    const agent = await getAgentById(session.agentId);
    if (!agent?.switchAgentId || !agent.workspaceId)
      throw new Error('Link this agent to a Switch workspace before starting a session.');
    // Its controller runs its sessions; one started here would act as the
    // agent with a key Switch refuses while the agent is managed.
    if (await managedRecordFor(agent.id, agent.switchAgentId))
      throw new AgentManagedByControllerError(agent.name);
    this.workspaceId = agent.workspaceId;
    this.startupStage = 'Waiting for the Switch server to be ready…';
    await ensureServerSessionReady(await workspaceServer(agent.workspaceId));
    this.startupStage = 'Preparing the session on its host…';
    const intended = switchNotificationPoller.getSharedIntent(session.id, agent.switchAgentId);
    const config = await buildSharedHostConfig(session, this.params, this.transport);
    const previousEpoch = restart ? await journalEpoch(session.agentId, session.id) : null;
    let root: string;
    let readFailure: () => Promise<unknown>;
    recordRemoteHostFailure(session.id, null);
    this.startupStage = restart
      ? 'Stopping the previous process and starting its replacement…'
      : 'Starting the session process…';
    if (this.transport.kind === 'ssh') {
      const deployed = await deploySharedHost(
        this.transport,
        this.params.sessionPath,
        session.id,
        false
      );
      root = deployed.root;
      await stopLegacySidecar(
        deployed.ctx,
        this.params.sessionPath,
        config.execution!.credentialsPath
      );
      readFailure = async () => {
        const result = await deployed.ctx.exec('node', [
          '-e',
          "const fs=require('node:fs');try{console.log(fs.readFileSync(process.argv[1],'utf8'))}catch(e){if(e.code!=='ENOENT')throw e;console.log('null')}",
          posix.join(deployed.root, 'supervisor', 'failure.json'),
        ]);
        return JSON.parse(result.stdout);
      };
      // Checked only before the first start, the one that imports the
      // conversation: a relaunch goes ahead as any other session's does.
      if (config.importHistory && !isResuming)
        await ensureWatcherCanContinueCliConversation(
          deployed.ctx,
          this.transport.host,
          agent.switchAgentId
        );
      // Started by the agent's sidecar, which is then its parent: it talks to
      // the session over IPC, and Console reaches it through the sidecar.
      await withSidecar(session.agentId, (client) =>
        client.ensure({ config, resuming: isResuming, restart, startSource })
      );
    } else {
      // A local session is supervised by Console, so it ends when Console does.
      root = sharedSessionRoot(session.id);
      readFailure = () => readLocalHostFailure(root);
      await startLocalSession(root, config, { resuming: isResuming, restart, startSource });
    }
    this.startupStage = 'Connecting to the session host…';
    let roomBound = false;
    const bindRoom = async () => {
      if (roomBound) return;
      const roomContext = {
        sessionId: session.id,
        providerId: session.providerId,
        ptyId: makeHookSessionId(session.providerId, session.id),
      };
      if (intended.rooms[0])
        switchRoomService.setSessionRoom(roomContext, intended.rooms[0], agent.switchAgentId, null);
      else await switchRoomService.restoreConnection(roomContext);
      switchNotificationPoller.clearSharedIntent(session.id);
      roomBound = true;
    };
    let snapshot;
    const deadline = Date.now() + 120000;
    let nextFailureCheck = 0;
    // Quick at first, when the host usually answers within a beat, then
    // slower: a host still installing its provider can take a minute, and
    // every wait here is a read of the whole session from Switch.
    let pause = 50;
    let reported = '';
    while (Date.now() < deadline) {
      if (Date.now() >= nextFailureCheck) {
        const failure = await readFailure();
        if (failure && typeof failure === 'object' && 'message' in failure)
          throw new Error(`Shared SDK host failed: ${String(failure.message)}`);
        nextFailureCheck = Date.now() + 2000;
      }
      try {
        snapshot = await currentSnapshot(session.agentId, session.id);
        if (
          snapshot.session.epoch !== previousEpoch &&
          snapshot.session.connectivity === 'online' &&
          snapshot.session.status === 'starting'
        ) {
          this.startupStage = 'Initializing the provider and checking authentication…';
          await bindRoom();
          connected();
        }
        if (
          snapshot.session.epoch !== previousEpoch &&
          snapshot.session.connectivity === 'online' &&
          launchSettled(snapshot)
        )
          break;
      } catch (error) {
        if (error instanceof SessionHostFailedError)
          throw new Error(`Shared SDK host failed: ${error.failure}`);
        if (Date.now() + 500 >= deadline) throw error;
        // No journal yet is the host not having started, which is the wait itself.
        const notYet = error instanceof JournalUnavailableError;
        if (!notYet && String(error) !== reported) {
          reported = String(error);
          log.warn('Shared SDK host readiness check failed; still waiting', {
            sessionId: session.id,
            error: reported,
          });
        }
      }
      await delay(pause);
      pause = Math.min(pause * 1.5, 1000);
    }
    if (
      !snapshot ||
      snapshot.session.epoch === previousEpoch ||
      snapshot.session.connectivity !== 'online' ||
      !launchSettled(snapshot)
    )
      throw new Error(
        `Shared SDK host did not become ready. Inspect ${root}/supervisor.log on the execution host.`
      );
    await bindRoom();
    if (!awaitingResetDecision(snapshot))
      await this.deliverInitialPrompt(session, initialPrompt, snapshot);
  }

  private async deliverInitialPrompt(
    session: Session,
    initialPrompt: string | undefined,
    snapshot: Snapshot
  ): Promise<void> {
    const epoch = snapshot.session.epoch;
    const saved = (await loadSessionWithAgent(session.id))?.row.config;
    const prompt = (saved?.initialPrompt ?? initialPrompt)?.trim();
    if (!prompt) return;
    const outcome = await reconcileInitialPrompt({
      prompt,
      epoch,
      record: saved?.initialPromptDelivery,
      legacyCommandId: `initial-${session.id}`,
      // History copied in from a CLI conversation is not this session having
      // run: its first prompt is still owed.
      hasPriorActivity: hasOwnActivity(snapshot),
      lookup: async (commandId) => {
        try {
          const status = await sessionCommandStatus(session.agentId, session.id, commandId);
          return {
            recorded: true,
            status: status.status,
            code: status.code,
            message: status.message,
          };
        } catch (error) {
          if (error instanceof CommandNotRecordedError) return { recorded: false };
          throw error;
        }
      },
      persist: (record) => setInitialPromptDelivery(session.id, record),
      submit: async (commandId, commandEpoch) => {
        const receipt = commandStatusSchema.parse(
          await submitSessionCommand(session.agentId, {
            contractVersion: 1,
            sessionId: session.id,
            epoch: commandEpoch,
            commandId,
            body: {
              type: 'message.send',
              text: prompt,
              attachments: [],
              delivery: 'queue',
            },
          })
        );
        return {
          recorded: true,
          status: receipt.status,
          code: receipt.code,
          message: receipt.message,
        };
      },
      newCommandId: () => randomUUID(),
      now: () => new Date().toISOString(),
    });
    // An undelivered prompt leaves the session open and usable, so it is
    // reported rather than fatal.
    if (outcome.action === 'unresolved')
      log.warn('Initial prompt delivery is unresolved', {
        event: 'sdk_host.initial_prompt',
        stage: 'unresolved',
        sessionId: session.id,
        commandId: outcome.record.commandId,
        reason: outcome.record.reason,
      });
    if (outcome.action === 'rejected')
      log.error('Initial prompt was rejected', {
        event: 'sdk_host.initial_prompt',
        stage: 'rejected',
        sessionId: session.id,
        commandId: outcome.record.commandId,
        errorCode: outcome.record.code,
        detail: outcome.record.message,
      });
  }

  async restart(session: Session): Promise<void> {
    await this.resolveWorkspace();
    if (this.starting) await this.starting;
    this.setStartupError(null);
    this.starting = this.open(session, undefined, true, true, null, () => {});
    try {
      await this.starting;
    } catch (error) {
      this.setStartupError(error instanceof Error ? error.message : String(error));
      throw error;
    } finally {
      this.starting = null;
    }
  }

  async dehydrate(): Promise<void> {}
  async detach(): Promise<void> {}
  async destroy(): Promise<void> {
    await this.stop();
  }
  async stop(): Promise<void> {
    if (this.starting) await this.starting.catch(() => {});
    const joined = await loadSessionWithAgent(this.params.sessionId);
    if (!joined) throw new Error('The session is no longer recorded in Console.');
    await stopSharedSession(joined.row.agentId, this.params.sessionId);
  }
  private async resolveWorkspace(): Promise<string> {
    if (this.workspaceId) return this.workspaceId;
    const session = await loadSessionWithAgent(this.params.sessionId);
    if (!session?.workspaceId) throw new Error('The session’s Switch workspace is missing.');
    this.workspaceId = session.workspaceId;
    return this.workspaceId;
  }
}

/**
 * What a provider keeps once per machine that must stay this agent's own
 * (Qwen Code's saved memory), as folders under the agent's state root: its
 * room watcher's, here or on its SSH host, as an agent controller uses its
 * own. Looked up only for a provider that keeps something so.
 */
async function agentEnvironment(
  provider: string,
  switchAgentId: string,
  sessionPath: string,
  transport: LocationTransport
): Promise<Record<string, string>> {
  if (!providerRuntime(provider).agentEnvironment) return {};
  const root =
    transport.kind === 'ssh'
      ? (await resolveWatcherRoot(transport, sessionPath, switchAgentId)).root
      : localWatcherRoot(switchAgentId);
  return providerAgentEnvironment(provider, root);
}

export async function buildSharedHostConfig(
  session: Pick<
    Session,
    'id' | 'agentId' | 'providerId' | 'agentName' | 'providerSessionId' | 'cliConversation'
  >,
  params: { sessionPath: string; sessionEnvVars: Record<string, string>; shellSetup?: string },
  transport: LocationTransport
): Promise<SharedHostConfig> {
  const providerSessionId = session.providerSessionId ?? (await copyBeingMade(session));
  const agent = await getAgentById(session.agentId);
  if (!agent?.switchAgentId) throw new Error('Link the agent to Switch before launching its host.');
  const launch = await agentLaunchConfig(session.agentId);
  if (!providerAdapterRegistry.supports(session.providerId))
    throw new Error(
      `SDK sessions support ${providerNamesSentence()}. Choose one of these providers.`
    );
  if (transport.kind !== 'ssh' && process.platform === 'win32')
    throw new Error(
      'Persistent SDK sessions require a POSIX execution host. Configure an SSH host for Windows Console.'
    );
  const provider = sharedConfigSchema.shape.start.shape.provider.parse(session.providerId);
  const selection = await hostDependencyStore.getSelection(
    transport.kind === 'ssh' ? transport.connectionId : 'local',
    provider
  );
  const binaryPath =
    selection?.kind === 'pinned'
      ? selection.realpath
      : selection?.kind === 'path'
        ? selection.path
        : selection?.kind === 'cli'
          ? selection.command
          : undefined;
  const capabilities = providerAdapterRegistry.get(provider).capabilities;
  const slug = session.agentName ?? agent.name ?? agent.id;
  const subagent = slug !== agent.name;
  const repoAgents = getPlugin(provider).behavior.repoAgents;
  const sessionLaunch = sessionLaunchFrom({
    provider,
    slug,
    cwd: params.sessionPath,
    sources: {
      specialization: launch.specialization,
      definition: subagent ? undefined : launch.definition,
    },
  });
  const persistedRoom = await getPersistedRoomConnection(session.id);
  const localAppsEnabled =
    agent.serverId !== null
      ? featureFlagsService.get(agent.serverId).flags.local_apps
      : featureFlagsService.anyEnabled('local_apps');
  const localAppMcp =
    transport.kind === 'local' && localAppsEnabled
      ? await localAppsService.provisionSessionMcpServers({
          sessionId: session.id,
          agentId: agent.switchAgentId,
          workingDir: params.sessionPath,
          runtimeMode: runtimeModeFor(agent),
        })
      : { mcpServers: {}, connectorMcpServers: [] };

  const config: SharedHostConfig = {
    session: {
      sessionId: session.id,
      agentId: agent.switchAgentId,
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
        sessionId: session.id,
        cwd: params.sessionPath,
        runtimeMode: runtimeModeFor(agent),
        env: {
          ...params.sessionEnvVars,
          ...(await agentEnvironment(provider, agent.switchAgentId, params.sessionPath, transport)),
        },
        mcpServers: { ...localAppMcp.mcpServers },
        ...(localAppMcp.connectorMcpServers.length > 0
          ? { connectorMcpServers: localAppMcp.connectorMcpServers }
          : {}),
        ...(providerSessionId ? { resume: { nativeSessionId: providerSessionId } } : {}),
        ...(sessionLaunch.agent
          ? {
              agentName: sessionLaunch.agent.name,
              agentDefinition: parseLaunchDefinition(slug, sessionLaunch.agent.definition),
            }
          : {}),
        ...(sessionLaunch.model ? { model: sessionLaunch.model } : {}),
        ...(sessionLaunch.settings ? { settings: sessionLaunch.settings } : {}),
      },
    },
    ...(session.cliConversation ? { importHistory: true } : {}),
    // Every session of an agent is reached over that agent's one connection,
    // held by its controller, so the identity is derived rather than minted:
    // a session that restarts binds to the same one it did before.
    roomConnection: {
      connectionId: controllerConnectionId(agent.switchAgentId),
      ...(persistedRoom?.switchAgentId === agent.switchAgentId
        ? { restoreRoomId: persistedRoom.roomId }
        : {}),
    },
    execution: {
      credentialsPath: (transport.kind === 'ssh' ? posix.join : join)(
        params.sessionPath,
        agentSettingsRelativePath(slug)
      ),
      inheritEnv: [...EXECUTION_INHERIT_ENV],
      ...(binaryPath ? { binaryPath } : {}),
      ...(params.shellSetup ? { shellSetup: params.shellSetup } : {}),
      // A subagent watched under its parent is Claude Code's own: it has no
      // Switch config of its own yet, so it runs from its definition file.
      ...(subagent && repoAgents
        ? { agentDefinition: { name: slug, path: repoAgents.definitionPath(slug) } }
        : {}),
      codexConfig: sessionLaunch.codexConfig,
      skill: sessionLaunch.skill,
      context: sessionLaunch.context,
      instructions: sessionLaunch.instructions,
    },
  };
  return config;
}

/**
 * The copy a session that continues a CLI conversation resumes, when the
 * session as it was read does not hold one: the session is saved before its
 * copy is made, so one started meanwhile waits for the copy, and one read
 * before the copy was recorded finds it in its row now. With neither, Console
 * stopped while copying, and the session refuses to start rather than open a
 * new conversation in place of the one it was made to continue. Undefined for
 * every other session.
 */
async function copyBeingMade(
  session: Pick<Session, 'id' | 'cliConversation'>
): Promise<string | undefined> {
  if (!session.cliConversation) return undefined;
  const inFlight = cliConversationForkInFlight(session.id);
  if (inFlight) return inFlight;
  const recorded = (await loadSessionWithAgent(session.id))?.row.config?.providerSessionId;
  if (recorded) return recorded;
  const started = cliConversationForkInFlight(session.id);
  if (started) return started;
  throw new Error(
    `This session was to continue the Claude Code conversation “${session.cliConversation.title}”, but its copy was never made. Delete it and start a new session from that conversation.`
  );
}

/** The generation a session's host last recorded, or null if it has recorded none. */
async function journalEpoch(agentId: string, sessionId: string): Promise<string | null> {
  try {
    return (await currentSnapshot(agentId, sessionId)).session.epoch;
  } catch (error) {
    if (error instanceof JournalUnavailableError) return null;
    throw error;
  }
}

/**
 * The launch definition, checked against what the host accepts. A value the
 * host would refuse fails here, naming the agent and the setting, rather than
 * as a validation error from inside the host.
 */
function parseLaunchDefinition(name: string, definition: unknown) {
  const parsed = agentLaunchDefinitionSchema.safeParse(definition);
  if (parsed.success) return parsed.data;
  const problems = parsed.error.issues
    .map((issue) => `${issue.path.join('.') || 'definition'}: ${issue.message}`)
    .join('; ');
  throw new Error(`Agent ${name} has settings its session cannot start with (${problems}).`);
}
