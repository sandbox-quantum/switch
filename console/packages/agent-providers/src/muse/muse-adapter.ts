import { randomUUID } from 'node:crypto';
import { lstat, mkdir, readdir, readFile, realpath } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import type { ModelChoice, SessionContext } from '@switch-console/shared/session-v1';
import {
  type McpServerSpec,
  type ModelSelection,
  type ProviderAdapter,
  type ProviderCapabilities,
  ProviderConversationUnavailableError,
  type ProviderSendTurnInput,
  type ProviderSession,
  ProviderSessionError,
  type ProviderSessionStartInput,
  type ProviderTurnStartResult,
  type RuntimeMode,
  SteerNotSentError,
  type TurnAttachment,
} from '../adapter';
import type {
  ApprovalDecision,
  ProviderRuntimeEvent,
  SessionStatus,
  TokenUsage,
  TurnErrorKind,
  TurnOutcome,
  UsageLimit,
  UserInputAnswers,
  UserInputQuestion,
} from '../events';
import { withinDirectory } from '../host/device-policy';
import { linkHomeAsset } from '../host/provider-home';
import {
  JsonRpcError,
  noopLogger,
  type ProviderLogger,
  StdioJsonRpcClient,
} from '../transport/stdio-json-rpc';
import { mergeUsage } from '../usage';
import { mapMuseApprovalRequest, mapMuseItem, pickMuseApprovalChoice } from './item-mapping';
import {
  MUSE_CLIENT_METHODS,
  MUSE_CLIENT_NOTIFICATIONS,
  MUSE_REASONING_EFFORTS,
  MUSE_SERVER_NOTIFICATIONS,
  MUSE_SERVER_REQUESTS,
  type MuseApprovalMode,
  type MuseApprovalRequestParams,
  type MuseApprovalResolvedNotification,
  type MuseApprovalUpdatedNotification,
  type MuseInitializeParams,
  type MuseItem,
  type MuseItemDeltaNotification,
  type MuseItemNotification,
  type MuseModelCatalogEntry,
  type MuseModelListResult,
  type MuseReasoningEffort,
  type MuseSessionConfig,
  type MuseSessionContextUsageNotification,
  type MuseSessionMcpServerConfig,
  type MuseSessionResumeParams,
  type MuseSessionResumeResult,
  type MuseSessionStartParams,
  type MuseSessionStartResult,
  type MuseSessionTokenUsageNotification,
  type MuseTurnCompletedNotification,
  type MuseTurnInputPart,
  type MuseTurnStartedNotification,
  type MuseTurnStartParams,
  type MuseTurnStartResult,
  type MuseTurnSteerParams,
  type MuseTurnSteerResult,
  type MuseUserInputAnswer,
  type MuseUserInputQuestion,
  type MuseUserInputRequestParams,
  type MuseUserInputSettledNotification,
  uuidv7,
} from './protocol';
import { MUSE_CONFIG_HOME_ENV, museConfigDir } from './sign-in';

const PROVIDER = 'muse';
/**
 * Environment variable naming a custom Meta Model API base URL for `muse serve`
 * (passed through `-c endpoint_transport.base_url=<url>`). On Switch Cloud, the
 * provider gateway sets this to its own address so `META_API_KEY` stays with
 * the gateway.
 */
export const MUSE_BASE_URL_ENV = 'SWITCH_MUSE_BASE_URL';
const CLIENT_NAME = 'switch_console';
const CLIENT_TITLE = 'Switch Console';
const CLIENT_VERSION = '0.1.0';

export interface MuseAdapterOptions {
  /** Defaults to `muse` on PATH. */
  binaryPath?: string;
  logger?: ProviderLogger;
}

type EmittableEvent<T = ProviderRuntimeEvent> = T extends ProviderRuntimeEvent
  ? Omit<T, 'eventId' | 'provider' | 'sessionId' | 'createdAt'>
  : never;

interface MuseSessionState {
  sessionId: string;
  cwd: string;
  attachmentRoots: string[];
  nativeSessionId: string;
  client: StdioJsonRpcClient;
  runtimeMode: RuntimeMode;
  mcpServerNames: Set<string>;
  connectorMcpServers: Set<string>;
  model?: string;
  effort?: MuseReasoningEffort;
  activeNativeTurnId?: string;
  /** Caller turn ids handed to `turn/start` before the native turn id is bound. */
  unboundTurnIds: string[];
  turnIdByNative: Map<string, string>;
  nativeTurnIdByCaller: Map<string, string>;
  items: Map<string, MuseItem>;
  openSubagents: Set<string>;
  approvals: Map<string, MuseApprovalRequestParams>;
  userInputs: Map<string, MuseUserInputRequestParams>;
  turnUsage: Map<string, TokenUsage[]>;
  context: Omit<SessionContext, 'updatedAt'> | null;
  stopping: boolean;
  exited: boolean;
}

function approvalModeFor(mode: RuntimeMode): MuseApprovalMode {
  return mode === 'full-access' ? 'allowAll' : 'onRequest';
}

function permissionProfileFor(mode: RuntimeMode, isResume: boolean): string | undefined {
  if (mode === 'approval-required' || mode === 'auto-accept-edits') {
    return ':ask-me';
  }
  if (isResume && mode === 'auto') {
    return ':auto-review';
  }
  return undefined;
}

/**
 * Makes the folder of a Muse Code sign-in given to the machine
 * (`MUSE_CONFIG_HOME_ENV`) an overlay of the person's own config folder, and
 * answers it, for `muse serve` to run with as its XDG_CONFIG_HOME; null when no
 * sign-in was given. Muse reads its sign-in only from that folder, and the
 * agent's tools inherit Muse's environment, so everything in the person's
 * config folder is linked in (git's, gh's, Muse's own settings), and only
 * `muse/auth.json` is the given sign-in, a file of the overlay's own that Muse
 * renews in place. Links are added on each start, for what the person added
 * since; what is already there is kept.
 */
export async function museConfigOverlay(env: Record<string, string>): Promise<string | null> {
  const overlay = env[MUSE_CONFIG_HOME_ENV]?.trim();
  if (!overlay) return null;
  const home = env.HOME?.trim() || env.USERPROFILE?.trim() || homedir();
  // An agent configured before the overlay may still name it as XDG_CONFIG_HOME.
  const person: Record<string, string> = { ...env, [MUSE_CONFIG_HOME_ENV]: '' };
  if (person.XDG_CONFIG_HOME && resolve(person.XDG_CONFIG_HOME) === resolve(overlay))
    delete person.XDG_CONFIG_HOME;
  const ownRoot = person.XDG_CONFIG_HOME?.trim() || join(home, '.config');
  const ownMuse = museConfigDir(person);
  await mkdir(join(overlay, 'muse'), { recursive: true, mode: 0o700 });
  for (const entry of await entries(ownRoot))
    if (entry !== 'muse') await linkHomeAsset(join(ownRoot, entry), join(overlay, entry));
  for (const entry of await entries(ownMuse))
    if (entry !== 'auth.json' && entry !== '.auth.json.lock')
      await linkHomeAsset(join(ownMuse, entry), join(overlay, 'muse', entry));
  return overlay;
}

async function entries(directory: string): Promise<string[]> {
  try {
    return await readdir(directory);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
    throw error;
  }
}

function serveArgsFor(input: ProviderSessionStartInput): string[] {
  const args = ['serve', '--trust-workspace'];
  if (input.runtimeMode === 'full-access') {
    args.push('--disable-sandbox');
  }
  if (input.model?.id) {
    args.push('--model', input.model.id);
  }
  const baseUrl = input.env?.[MUSE_BASE_URL_ENV]?.trim();
  if (baseUrl) {
    // Muse sends its telemetry to api.meta.ai whatever the base URL, with the
    // key it holds, which on a Switch Cloud box is the agent's gateway token.
    args.push(
      '-c',
      `endpoint_transport.base_url=${JSON.stringify(baseUrl)}`,
      '-c',
      'telemetry.enabled=false'
    );
  }
  return args;
}

function toMuseMcpServers(
  servers: Record<string, McpServerSpec>
): Record<string, MuseSessionMcpServerConfig> | undefined {
  const entries = Object.entries(servers);
  if (entries.length === 0) return undefined;
  const mapped: Record<string, MuseSessionMcpServerConfig> = {};
  for (const [name, spec] of entries) {
    if (spec.transport === 'stdio') {
      mapped[name] = {
        transport: 'stdio',
        command: spec.command,
        args: spec.args,
        ...(spec.env ? { env: spec.env } : {}),
        mode: 'required',
      };
    } else {
      mapped[name] = {
        transport: 'streamableHttp',
        url: spec.url,
        ...(spec.headers ? { headers: spec.headers } : {}),
        mode: 'required',
      };
    }
  }
  return mapped;
}

function toMuseSessionConfig(input: ProviderSessionStartInput): MuseSessionConfig | undefined {
  const mcpServers = toMuseMcpServers(input.mcpServers);
  const developerPrompt = input.systemContext?.trim() || undefined;
  if (!mcpServers && !developerPrompt) return undefined;
  return {
    ...(developerPrompt ? { developerPrompt } : {}),
    ...(mcpServers ? { mcpServers } : {}),
  };
}

function reasoningEffortOf(model: ModelSelection | undefined): MuseReasoningEffort | undefined {
  const raw = model?.options?.effort ?? model?.options?.reasoningEffort;
  if (raw && MUSE_REASONING_EFFORTS.has(raw)) {
    return raw as MuseReasoningEffort;
  }
  return undefined;
}

/** A path runs through a symbolic link whose target does not exist, so where it leads cannot be told. */
class DanglingLinkError extends Error {}

/**
 * `path` with every symbolic link resolved, as far as it exists: the real path
 * of its nearest existing ancestor, with the missing rest joined on. A link
 * whose target is missing is refused rather than taken for a missing file,
 * since its target could be created anywhere.
 */
async function realpathOfNearest(path: string): Promise<string> {
  const missing: string[] = [];
  let current = path;
  for (;;) {
    try {
      return join(await realpath(current), ...missing.reverse());
    } catch (error) {
      const parent = dirname(current);
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT' || parent === current) throw error;
      const entry = await lstat(current).catch((statError: NodeJS.ErrnoException) => {
        if (statError.code === 'ENOENT') return null;
        throw statError;
      });
      if (entry) throw new DanglingLinkError(`${current} is a symbolic link to nothing.`);
      missing.push(basename(current));
      current = parent;
    }
  }
}

function isConversationMissingError(error: unknown): boolean {
  if (!(error instanceof JsonRpcError)) return false;
  const kind = (error.data as { kind?: unknown } | undefined)?.kind;
  if (kind === 'sessionNotFound' || kind === 'notFound') return true;
  return /session.*not found|notFound/i.test(error.message);
}

function isSteerRejectedError(error: unknown): boolean {
  if (!(error instanceof JsonRpcError)) return false;
  const kind = (error.data as { kind?: unknown } | undefined)?.kind;
  if (kind === 'commandRejected' || kind === 'notFound' || kind === 'invalidParams') return true;
  return /not running|no active turn|turn.*completed|not active|expectedTurnId/i.test(
    error.message
  );
}

function mapTurnErrorKind(kind: string | undefined): TurnErrorKind | undefined {
  if (!kind) return undefined;
  switch (kind) {
    case 'authRequired':
      return 'auth';
    case 'contextOverflow':
      return 'too_large';
    case 'overloaded':
      return 'overloaded';
    case 'environmentError':
    case 'mcpLinkError':
      return 'network';
    default:
      return 'other';
  }
}

function mapModelEntry(entry: MuseModelCatalogEntry): ModelChoice {
  const efforts = Array.isArray(entry.variants) ? entry.variants : undefined;
  const options: Record<string, string[]> =
    efforts && efforts.length > 0 ? { effort: [...efforts] } : {};

  return {
    id: entry.modelId,
    label: entry.displayLabel || entry.modelId,
    options,
  };
}

function isMultiSelectQuestion(selection: MuseUserInputQuestion['selection']): boolean {
  if (selection === 'multiple') return true;
  if (selection && typeof selection === 'object' && 'mode' in selection) {
    return selection.mode === 'multiple';
  }
  return false;
}

function mapUserInputQuestions(questions: readonly MuseUserInputQuestion[]): UserInputQuestion[] {
  return questions.map((q) => ({
    id: q.id,
    ...(q.header ? { header: q.header } : {}),
    question: q.question,
    options: q.options.map((o) => ({
      label: o.label,
      value: o.label,
      ...(o.description ? { description: o.description } : {}),
    })),
    multiSelect: isMultiSelectQuestion(q.selection),
    allowCustomAnswer: true,
  }));
}

function mapUserInputAnswers(
  questions: readonly MuseUserInputQuestion[],
  answers: UserInputAnswers
): MuseUserInputAnswer[] {
  return questions.map((q) => {
    const raw = answers[q.id];
    const multi = isMultiSelectQuestion(q.selection);
    const optionLabels = new Set(q.options.map((o) => o.label));

    if (Array.isArray(raw)) {
      const selected = raw.filter((v) => optionLabels.has(v));
      const free = raw.filter((v) => !optionLabels.has(v)).join(', ');
      return {
        questionId: q.id,
        ...(multi && selected.length > 0 ? { selectedLabels: selected } : {}),
        ...(!multi && selected[0] ? { selectedLabel: selected[0] } : {}),
        ...(free ? { freeText: free } : {}),
      };
    }

    const value = typeof raw === 'string' ? raw : '';
    if (multi) {
      return optionLabels.has(value)
        ? { questionId: q.id, selectedLabels: [value] }
        : { questionId: q.id, ...(value ? { freeText: value } : {}) };
    }
    return optionLabels.has(value)
      ? { questionId: q.id, selectedLabel: value }
      : { questionId: q.id, ...(value ? { freeText: value } : {}) };
  });
}

export class MuseAdapter implements ProviderAdapter {
  readonly provider = PROVIDER;
  readonly capabilities: ProviderCapabilities = {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: true,
  };

  private readonly binaryPath: string;
  private readonly logger: ProviderLogger;
  private readonly sessions = new Map<string, MuseSessionState>();
  private readonly listeners = new Set<(event: ProviderRuntimeEvent) => void>();

  constructor(options: MuseAdapterOptions = {}) {
    this.binaryPath = options.binaryPath ?? 'muse';
    this.logger = options.logger ?? noopLogger;
  }

  subscribe(listener: (event: ProviderRuntimeEvent) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  hasSession(sessionId: string): boolean {
    const session = this.sessions.get(sessionId);
    return session !== undefined && !session.exited;
  }

  async startSession(input: ProviderSessionStartInput): Promise<ProviderSession> {
    if (this.sessions.has(input.sessionId)) {
      throw new ProviderSessionError(PROVIDER, input.sessionId, 'Session already exists');
    }

    let configHome: string | null;
    try {
      configHome = await museConfigOverlay(input.env);
    } catch (cause) {
      throw new ProviderSessionError(
        PROVIDER,
        input.sessionId,
        `Could not set up the Muse Code sign-in Switch gave: ${(cause as Error).message}`,
        { cause }
      );
    }

    const cwd = await realpathOfNearest(resolve(input.cwd));
    const attachmentRoots = [cwd];
    if (input.attachmentRoot) {
      attachmentRoots.push(await realpathOfNearest(resolve(input.attachmentRoot)));
    }

    const stateRef: { current?: MuseSessionState } = {};
    const client = new StdioJsonRpcClient({
      command: this.binaryPath,
      args: serveArgsFor(input),
      cwd: input.cwd,
      env: {
        ...input.env,
        ...(configHome ? { XDG_CONFIG_HOME: configHome } : {}),
        MUSE_NO_AUTO_UPDATE: '1',
      },
      logger: this.logger,
      onExit: (reason) => {
        const s = stateRef.current;
        if (!s || s.exited) return;
        s.exited = true;
        this.sessions.delete(s.sessionId);
        if (!s.stopping) {
          this.emit(s.sessionId, { type: 'session.exited', reason });
        }
      },
    });

    const state: MuseSessionState = {
      sessionId: input.sessionId,
      cwd,
      attachmentRoots,
      nativeSessionId: '',
      client,
      runtimeMode: input.runtimeMode,
      mcpServerNames: new Set(Object.keys(input.mcpServers)),
      connectorMcpServers: new Set(input.connectorMcpServers),
      model: input.model?.id,
      effort: reasoningEffortOf(input.model),
      unboundTurnIds: [],
      turnIdByNative: new Map(),
      nativeTurnIdByCaller: new Map(),
      items: new Map(),
      openSubagents: new Set(),
      approvals: new Map(),
      userInputs: new Map(),
      turnUsage: new Map(),
      context: null,
      stopping: false,
      exited: false,
    };
    stateRef.current = state;

    this.registerHandlers(state);

    try {
      const initParams: MuseInitializeParams = {
        clientInfo: {
          name: CLIENT_NAME,
          title: CLIENT_TITLE,
          version: CLIENT_VERSION,
        },
        capabilities: {
          experimentalApi: false,
          requestedCapabilities: ['sessionMcp'],
          userInputDialogs: true,
        },
      };
      await client.request(MUSE_CLIENT_METHODS.initialize, initParams);
      client.notify(MUSE_CLIENT_NOTIFICATIONS.initialized, undefined);

      const config = toMuseSessionConfig(input);
      if (input.resume?.nativeSessionId) {
        const resumeProfile = permissionProfileFor(input.runtimeMode, true);
        const resumeParams: MuseSessionResumeParams = {
          commandId: uuidv7(),
          sessionId: input.resume.nativeSessionId,
          excludeItems: true,
          ...(resumeProfile ? { permissionProfile: resumeProfile } : {}),
          ...(input.model?.id ? { modelId: input.model.id } : {}),
          ...(config ? { config } : {}),
        };
        let resumed: MuseSessionResumeResult;
        try {
          resumed = await client.request<MuseSessionResumeResult>(
            MUSE_CLIENT_METHODS.sessionResume,
            resumeParams
          );
        } catch (error) {
          if (isConversationMissingError(error)) {
            throw new ProviderConversationUnavailableError(
              PROVIDER,
              input.sessionId,
              `Muse session ${input.resume.nativeSessionId} is no longer available`,
              { cause: error }
            );
          }
          throw error;
        }
        state.nativeSessionId = resumed.session.sessionId;
        state.model = resumed.session.modelId ?? state.model;
        await client.request(MUSE_CLIENT_METHODS.sessionSetApprovalMode, {
          commandId: uuidv7(),
          sessionId: state.nativeSessionId,
          mode: approvalModeFor(input.runtimeMode),
        });
      } else {
        const startProfile = permissionProfileFor(input.runtimeMode, false);
        const startParams: MuseSessionStartParams = {
          commandId: uuidv7(),
          workspaceRoot: input.cwd,
          approvalMode: approvalModeFor(input.runtimeMode),
          ...(startProfile ? { permissionProfile: startProfile } : {}),
          ...(input.model?.id ? { modelId: input.model.id } : {}),
          ...(config ? { config } : {}),
        };
        const started = await client.request<MuseSessionStartResult>(
          MUSE_CLIENT_METHODS.sessionStart,
          startParams
        );
        state.nativeSessionId = started.session.sessionId;
        state.model = started.session.modelId ?? state.model;
      }

      if (state.effort) {
        await client.request(MUSE_CLIENT_METHODS.sessionSetReasoningEffort, {
          commandId: uuidv7(),
          sessionId: state.nativeSessionId,
          reasoningEffort: state.effort,
        });
      }
    } catch (error) {
      state.stopping = true;
      await client.dispose().catch(() => {});
      if (error instanceof ProviderSessionError) throw error;
      throw new ProviderSessionError(
        PROVIDER,
        input.sessionId,
        error instanceof Error ? error.message : String(error),
        { cause: error }
      );
    }

    this.sessions.set(input.sessionId, state);
    this.emit(input.sessionId, {
      type: 'session.started',
      nativeSessionId: state.nativeSessionId,
    });
    this.emit(input.sessionId, {
      type: 'session.state.changed',
      status: 'ready',
    });

    return {
      sessionId: input.sessionId,
      nativeSessionId: state.nativeSessionId,
      provider: PROVIDER,
    };
  }

  async sendTurn(input: ProviderSendTurnInput): Promise<ProviderTurnStartResult> {
    const session = this.requireSession(input.sessionId);
    const parts = await this.buildTurnInput(session, input.text, input.attachments);
    const requestedEffort = reasoningEffortOf(input.model);

    const steerTargetNative = input.expectedTurnId
      ? session.nativeTurnIdByCaller.get(input.expectedTurnId)
      : undefined;

    if (input.expectedTurnId && !steerTargetNative) {
      throw new SteerNotSentError('Expected turn is no longer active.');
    }

    if (steerTargetNative && session.activeNativeTurnId === steerTargetNative) {
      const steerParams: MuseTurnSteerParams = {
        commandId: uuidv7(),
        sessionId: session.nativeSessionId,
        expectedTurnId: steerTargetNative,
        input: parts,
        ...(requestedEffort ? { reasoningEffort: requestedEffort } : {}),
      };
      try {
        const steered = await session.client.request<MuseTurnSteerResult>(
          MUSE_CLIENT_METHODS.turnSteer,
          steerParams
        );
        const callerTurnId = session.turnIdByNative.get(steered.turnId) ?? input.turnId;
        return { turnId: callerTurnId, steeredInto: callerTurnId };
      } catch (error) {
        if (isSteerRejectedError(error)) {
          throw new SteerNotSentError(error instanceof Error ? error.message : String(error));
        }
        throw new ProviderSessionError(
          PROVIDER,
          input.sessionId,
          error instanceof Error ? error.message : String(error),
          { cause: error }
        );
      }
    }

    if (input.model && (input.model.id !== session.model || requestedEffort !== session.effort)) {
      await this.setModel(input.sessionId, input.model);
    }

    const startParams: MuseTurnStartParams = {
      commandId: uuidv7(),
      sessionId: session.nativeSessionId,
      input: parts,
      ifBusy: 'queue',
      ...(requestedEffort ? { reasoningEffort: requestedEffort } : {}),
    };

    // Enqueue before awaiting so a `turn/started` arriving in the same stdout
    // chunk as the RPC response binds immediately to the caller's turn id.
    session.unboundTurnIds.push(input.turnId);

    let result: MuseTurnStartResult;
    try {
      result = await session.client.request<MuseTurnStartResult>(
        MUSE_CLIENT_METHODS.turnStart,
        startParams
      );
    } catch (error) {
      const idx = session.unboundTurnIds.indexOf(input.turnId);
      if (idx >= 0) session.unboundTurnIds.splice(idx, 1);
      throw new ProviderSessionError(
        PROVIDER,
        input.sessionId,
        error instanceof Error ? error.message : String(error),
        { cause: error }
      );
    }

    if (result.disposition === 'steered') {
      const idx = session.unboundTurnIds.indexOf(input.turnId);
      if (idx >= 0) session.unboundTurnIds.splice(idx, 1);
      const callerTurnId = session.turnIdByNative.get(result.turnId) ?? input.turnId;
      return { turnId: callerTurnId, steeredInto: callerTurnId };
    }

    this.bindTurn(session, result.turnId, input.turnId);
    return { turnId: input.turnId };
  }

  async interruptTurn(sessionId: string): Promise<void> {
    const session = this.requireSession(sessionId);
    await session.client.request(MUSE_CLIENT_METHODS.turnInterrupt, {
      commandId: uuidv7(),
      sessionId: session.nativeSessionId,
      ...(session.activeNativeTurnId ? { turnId: session.activeNativeTurnId } : {}),
    });
  }

  async respondToRequest(
    sessionId: string,
    requestId: string,
    decision: ApprovalDecision
  ): Promise<void> {
    const session = this.requireSession(sessionId);
    const pending = session.approvals.get(requestId);
    if (!pending) {
      throw new ProviderSessionError(PROVIDER, sessionId, `Unknown approval request: ${requestId}`);
    }
    const choice = pickMuseApprovalChoice(pending.availableChoices, decision);
    if (!choice) {
      throw new ProviderSessionError(
        PROVIDER,
        sessionId,
        `No Muse approval choice matches decision ${decision}`
      );
    }
    await session.client.request(MUSE_CLIENT_METHODS.approvalDecide, {
      commandId: uuidv7(),
      sessionId: session.nativeSessionId,
      approvalId: pending.approvalId,
      choiceId: choice.choiceId,
      requirementId: pending.currentRequirementId,
    });
    session.approvals.delete(requestId);
    this.emit(sessionId, {
      type: 'request.resolved',
      requestId,
      decision,
    });
  }

  async respondToUserInput(
    sessionId: string,
    requestId: string,
    answers: UserInputAnswers
  ): Promise<void> {
    const session = this.requireSession(sessionId);
    const pending = session.userInputs.get(requestId);
    if (!pending) {
      throw new ProviderSessionError(
        PROVIDER,
        sessionId,
        `Unknown user-input request: ${requestId}`
      );
    }
    const mapped = mapUserInputAnswers(pending.questions, answers);
    await session.client.request(MUSE_CLIENT_METHODS.userInputAnswer, {
      commandId: uuidv7(),
      sessionId: session.nativeSessionId,
      userInputId: pending.userInputId,
      answers: mapped,
    });
    session.userInputs.delete(requestId);
    this.emit(sessionId, {
      type: 'user-input.resolved',
      requestId,
    });
  }

  async listModels(sessionId: string): Promise<ModelChoice[]> {
    const session = this.requireSession(sessionId);
    const result = await session.client.request<MuseModelListResult>(
      MUSE_CLIENT_METHODS.modelList,
      { sessionId: session.nativeSessionId }
    );
    return (result.models ?? []).map(mapModelEntry);
  }

  async setModel(sessionId: string, model: ModelSelection): Promise<void> {
    const session = this.requireSession(sessionId);
    if (model.id && model.id !== session.model) {
      await session.client.request(MUSE_CLIENT_METHODS.sessionSetModel, {
        commandId: uuidv7(),
        sessionId: session.nativeSessionId,
        model: { modelId: model.id },
      });
      session.model = model.id;
    }
    const effort = reasoningEffortOf(model);
    if (effort && effort !== session.effort) {
      await session.client.request(MUSE_CLIENT_METHODS.sessionSetReasoningEffort, {
        commandId: uuidv7(),
        sessionId: session.nativeSessionId,
        reasoningEffort: effort,
      });
      session.effort = effort;
    }
  }

  async canCompact(sessionId: string): Promise<boolean> {
    return this.hasSession(sessionId);
  }

  async compactSession(sessionId: string): Promise<void> {
    const session = this.requireSession(sessionId);
    await session.client.request(MUSE_CLIENT_METHODS.sessionCompact, {
      commandId: uuidv7(),
      sessionId: session.nativeSessionId,
    });
  }

  async contextUsage(sessionId: string): Promise<Omit<SessionContext, 'updatedAt'> | null> {
    const session = this.sessions.get(sessionId);
    return session?.context ?? null;
  }

  async stopSession(sessionId: string): Promise<void> {
    const session = this.sessions.get(sessionId);
    if (!session) return;
    session.stopping = true;
    session.exited = true;
    this.sessions.delete(sessionId);
    try {
      await session.client.dispose();
    } catch (error) {
      this.logger.warn('Failed to close Muse session cleanly', {
        sessionId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
    this.emit(sessionId, { type: 'session.state.changed', status: 'stopped' });
    this.emit(sessionId, { type: 'session.exited', reason: 'stopped' });
  }

  async stopAll(): Promise<void> {
    await Promise.all([...this.sessions.keys()].map((id) => this.stopSession(id)));
  }

  private requireSession(sessionId: string): MuseSessionState {
    const session = this.sessions.get(sessionId);
    if (!session || session.exited) {
      throw new ProviderSessionError(PROVIDER, sessionId, 'Session is not running');
    }
    return session;
  }

  private async resolveAttachmentPath(
    session: MuseSessionState,
    attachmentPath: string
  ): Promise<string> {
    if (!attachmentPath || typeof attachmentPath !== 'string' || attachmentPath.includes('\0')) {
      throw new ProviderSessionError(
        this.provider,
        session.sessionId,
        `Invalid attachment path: ${String(attachmentPath)}`
      );
    }
    let real: string;
    try {
      real = await realpathOfNearest(resolve(session.cwd, attachmentPath));
    } catch (error) {
      if (!(error instanceof DanglingLinkError)) throw error;
      throw new ProviderSessionError(
        this.provider,
        session.sessionId,
        `Attachment path '${attachmentPath}' leads through a symbolic link to nothing.`,
        { cause: error }
      );
    }
    if (!session.attachmentRoots.some((root) => withinDirectory(root, real))) {
      throw new ProviderSessionError(
        this.provider,
        session.sessionId,
        `Attachment path '${attachmentPath}' is outside the session workspace and its staged attachments.`
      );
    }
    return real;
  }

  private async buildTurnInput(
    session: MuseSessionState,
    text: string,
    attachments: readonly TurnAttachment[] | undefined
  ): Promise<MuseTurnInputPart[]> {
    const parts: MuseTurnInputPart[] = [];
    const nonImagePaths: string[] = [];

    for (const attachment of attachments ?? []) {
      const path = await this.resolveAttachmentPath(session, attachment.path);
      if (attachment.mimeType.startsWith('image/')) {
        const data = await readFile(path);
        parts.push({
          type: 'image',
          base64Data: data.toString('base64'),
          mediaType: attachment.mimeType,
        });
      } else {
        nonImagePaths.push(path);
      }
    }

    const fullText =
      nonImagePaths.length > 0
        ? `${text}\n\nAttached files:\n${nonImagePaths.map((p) => `- ${p}`).join('\n')}`
        : text;

    if (fullText.length > 0 || parts.length === 0) {
      parts.unshift({ type: 'text', text: fullText });
    }
    return parts;
  }

  private bindTurn(
    session: MuseSessionState,
    nativeTurnId: string,
    explicitCallerTurnId?: string
  ): string {
    const existing = session.turnIdByNative.get(nativeTurnId);
    if (existing) {
      if (explicitCallerTurnId) {
        const idx = session.unboundTurnIds.indexOf(explicitCallerTurnId);
        if (idx >= 0) session.unboundTurnIds.splice(idx, 1);
      }
      return existing;
    }
    let callerTurnId: string | undefined;
    if (explicitCallerTurnId) {
      const idx = session.unboundTurnIds.indexOf(explicitCallerTurnId);
      if (idx >= 0) session.unboundTurnIds.splice(idx, 1);
      callerTurnId = explicitCallerTurnId;
    } else {
      callerTurnId = session.unboundTurnIds.shift();
    }
    const resolved = callerTurnId ?? nativeTurnId;
    session.turnIdByNative.set(nativeTurnId, resolved);
    session.nativeTurnIdByCaller.set(resolved, nativeTurnId);
    return resolved;
  }

  private resolveTurnId(session: MuseSessionState, nativeTurnId: string | undefined): string {
    if (nativeTurnId) {
      const mapped = session.turnIdByNative.get(nativeTurnId);
      if (mapped) return mapped;
    }
    if (session.activeNativeTurnId) {
      const mapped = session.turnIdByNative.get(session.activeNativeTurnId);
      if (mapped) return mapped;
    }
    return nativeTurnId ?? 'unknown-turn';
  }

  private registerHandlers(session: MuseSessionState): void {
    const { client } = session;

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.turnStarted, (raw) => {
      const params = raw as MuseTurnStartedNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      session.activeNativeTurnId = params.turnId;
      const turnId = this.bindTurn(session, params.turnId);
      this.emit(session.sessionId, {
        type: 'session.state.changed',
        status: 'running',
      });
      this.emit(session.sessionId, {
        type: 'turn.started',
        turnId,
        raw: { source: MUSE_SERVER_NOTIFICATIONS.turnStarted, payload: raw },
      });
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.turnCompleted, (raw) => {
      const params = raw as MuseTurnCompletedNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      const turnId = this.resolveTurnId(session, params.turnId);
      if (session.activeNativeTurnId === params.turnId) {
        session.activeNativeTurnId = undefined;
      }

      const usage = session.turnUsage.get(params.turnId) ?? [];
      session.turnUsage.delete(params.turnId);
      if (usage.length === 0 && params.usage) {
        const u = params.usage;
        usage.push({
          model: session.model ?? '',
          inputTokens: u.inputTokens,
          outputTokens: u.outputTokens,
          cacheReadTokens: u.cacheReadTokens ?? u.cachedTokens ?? 0,
          cacheWriteTokens: u.cacheWriteTokens ?? 0,
        });
      }

      let outcome: TurnOutcome;
      if (params.terminal === 'cancelled') {
        outcome = 'interrupted';
      } else if (params.terminal === 'failed') {
        outcome = 'error';
      } else {
        outcome = 'completed';
      }

      const usageLimit: UsageLimit | undefined = params.error?.quota
        ? { resetsAt: params.error.quota.resetsAtMs ?? null }
        : undefined;
      const errorKind =
        outcome === 'error'
          ? usageLimit
            ? 'rate_limited'
            : mapTurnErrorKind(params.error?.kind)
          : undefined;
      const message = params.error?.message ?? (outcome === 'error' ? params.reason : undefined);

      // Muse keeps subagent items open after their result lands until explicitly
      // closed; settle any still-open subagent items for this turn so the
      // transcript does not leave them spinning.
      for (const itemId of [...session.openSubagents]) {
        const sub = session.items.get(itemId);
        if (sub && sub.turnId === params.turnId) {
          session.openSubagents.delete(itemId);
          const mapped = mapMuseItem(sub, session.mcpServerNames, this.logger);
          if (mapped) {
            this.emit(session.sessionId, {
              type: 'item.completed',
              turnId,
              item: {
                ...mapped,
                status: outcome === 'completed' ? 'completed' : 'failed',
              },
            });
          }
        }
      }

      // Prune completed turn's items and turn-id mappings so memory stays
      // bounded and finished turn ids cannot accidentally resolve for steers.
      for (const [id, item] of session.items) {
        if (item.turnId === params.turnId) {
          session.items.delete(id);
        }
      }
      session.turnIdByNative.delete(params.turnId);
      if (session.nativeTurnIdByCaller.get(turnId) === params.turnId) {
        session.nativeTurnIdByCaller.delete(turnId);
      }

      this.emit(session.sessionId, {
        type: 'turn.completed',
        turnId,
        outcome,
        ...(message ? { message } : {}),
        ...(usageLimit ? { usageLimit } : {}),
        ...(errorKind ? { errorKind } : {}),
        usage,
        raw: { source: MUSE_SERVER_NOTIFICATIONS.turnCompleted, payload: raw },
      });
      this.emit(session.sessionId, {
        type: 'session.state.changed',
        status: 'ready',
      });
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.sessionTokenUsage, (raw) => {
      const params = raw as MuseSessionTokenUsageNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      const entry: TokenUsage = {
        model: params.modelId ?? session.model ?? '',
        inputTokens: params.usage.inputTokens,
        outputTokens: params.usage.outputTokens,
        cacheReadTokens: params.usage.cacheReadTokens ?? params.usage.cachedTokens ?? 0,
        cacheWriteTokens: params.usage.cacheWriteTokens ?? 0,
      };
      const existing = session.turnUsage.get(params.turnId) ?? [];
      session.turnUsage.set(params.turnId, mergeUsage(existing, [entry]));
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.sessionContextUsage, (raw) => {
      const params = raw as MuseSessionContextUsageNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      if (params.windowTokens && params.windowTokens > 0) {
        session.context = {
          usedTokens: params.usedTokens,
          windowTokens: params.windowTokens,
        };
      }
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.sessionStatusChanged, (raw) => {
      const params = raw as { sessionId?: string; status?: string };
      if (params.sessionId !== session.nativeSessionId) return;
      let status: SessionStatus | undefined;
      if (params.status === 'running') status = 'running';
      else if (params.status === 'idle') status = 'ready';
      if (status) {
        this.emit(session.sessionId, { type: 'session.state.changed', status });
      }
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.itemStarted, (raw) => {
      const params = raw as MuseItemNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      session.items.set(params.item.itemId, params.item);
      if (params.item.kind === 'subagent') {
        session.openSubagents.add(params.item.itemId);
      }
      const mapped = mapMuseItem(params.item, session.mcpServerNames, this.logger);
      if (!mapped) return;
      this.emit(session.sessionId, {
        type: 'item.started',
        turnId: this.resolveTurnId(session, params.item.turnId),
        item: mapped,
        raw: { source: MUSE_SERVER_NOTIFICATIONS.itemStarted, payload: raw },
      });
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.itemUpdated, (raw) => {
      const params = raw as MuseItemNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      session.items.set(params.item.itemId, params.item);
      const mapped = mapMuseItem(params.item, session.mcpServerNames, this.logger);
      if (!mapped) return;
      const turnId = this.resolveTurnId(session, params.item.turnId);
      if (
        params.item.kind === 'subagent' &&
        params.item.result !== undefined &&
        session.openSubagents.has(params.item.itemId)
      ) {
        session.openSubagents.delete(params.item.itemId);
        this.emit(session.sessionId, {
          type: 'item.completed',
          turnId,
          item: { ...mapped, status: 'completed' },
          raw: { source: MUSE_SERVER_NOTIFICATIONS.itemUpdated, payload: raw },
        });
        return;
      }
      this.emit(session.sessionId, {
        type: 'item.updated',
        turnId,
        item: mapped,
        raw: { source: MUSE_SERVER_NOTIFICATIONS.itemUpdated, payload: raw },
      });
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.itemDelta, (raw) => {
      const params = raw as MuseItemDeltaNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      const item = session.items.get(params.itemId);
      if (!item) return;
      const turnId = this.resolveTurnId(session, item.turnId);
      if (item.kind === 'agentMessage') {
        this.emit(session.sessionId, {
          type: 'content.delta',
          turnId,
          itemId: params.itemId,
          delta: params.delta,
          raw: { source: MUSE_SERVER_NOTIFICATIONS.itemDelta, payload: raw },
        });
      } else if (item.kind === 'reasoning' || item.kind === 'toolCall') {
        this.emit(session.sessionId, {
          type: 'item.delta',
          turnId,
          itemId: params.itemId,
          delta: params.delta,
          raw: { source: MUSE_SERVER_NOTIFICATIONS.itemDelta, payload: raw },
        });
      }
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.itemCompleted, (raw) => {
      const params = raw as MuseItemNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      session.items.set(params.item.itemId, params.item);
      if (params.item.kind === 'subagent') {
        if (!session.openSubagents.has(params.item.itemId)) return;
        session.openSubagents.delete(params.item.itemId);
      }
      const mapped = mapMuseItem(params.item, session.mcpServerNames, this.logger);
      if (!mapped) return;
      this.emit(session.sessionId, {
        type: 'item.completed',
        turnId: this.resolveTurnId(session, params.item.turnId),
        item: mapped,
        raw: { source: MUSE_SERVER_NOTIFICATIONS.itemCompleted, payload: raw },
      });
    });

    client.onServerRequest(MUSE_SERVER_REQUESTS.approvalRequest, async (raw) => {
      const params = raw as MuseApprovalRequestParams;
      if (params.sessionId === session.nativeSessionId) {
        this.handleApprovalRequest(session, params);
      }
      // MSP requires an empty RequestReceipt acknowledgment; the actual decision
      // travels separately via `approval/decide`.
      return {};
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.approvalUpdated, (raw) => {
      const params = raw as MuseApprovalUpdatedNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      const pending = session.approvals.get(params.approvalId);
      if (!pending) return;
      session.approvals.set(params.approvalId, {
        ...pending,
        ...(params.availableChoices ? { availableChoices: params.availableChoices } : {}),
        ...(params.currentRequirementId
          ? { currentRequirementId: params.currentRequirementId }
          : {}),
      });
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.approvalResolved, (raw) => {
      const params = raw as MuseApprovalResolvedNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      if (!session.approvals.has(params.approvalId)) return;
      session.approvals.delete(params.approvalId);
      const decision: ApprovalDecision =
        params.policyResult === 'allow'
          ? params.decision === 'approvedForSession'
            ? 'acceptForSession'
            : 'accept'
          : 'decline';
      this.emit(session.sessionId, {
        type: 'request.resolved',
        requestId: params.approvalId,
        decision,
      });
    });

    client.onServerRequest(MUSE_SERVER_REQUESTS.userInputRequest, async (raw) => {
      const params = raw as MuseUserInputRequestParams;
      if (params.sessionId === session.nativeSessionId) {
        session.userInputs.set(params.userInputId, params);
        this.emit(session.sessionId, {
          type: 'user-input.requested',
          turnId: this.resolveTurnId(session, params.turnId),
          requestId: params.userInputId,
          questions: mapUserInputQuestions(params.questions),
          raw: { source: MUSE_SERVER_REQUESTS.userInputRequest, payload: raw },
        });
      }
      return {};
    });

    client.onNotification(MUSE_SERVER_NOTIFICATIONS.userInputSettled, (raw) => {
      const params = raw as MuseUserInputSettledNotification;
      if (params.sessionId !== session.nativeSessionId) return;
      if (!session.userInputs.has(params.userInputId)) return;
      session.userInputs.delete(params.userInputId);
      this.emit(session.sessionId, {
        type: 'user-input.resolved',
        requestId: params.userInputId,
      });
    });
  }

  private handleApprovalRequest(
    session: MuseSessionState,
    params: MuseApprovalRequestParams
  ): void {
    const mapped = mapMuseApprovalRequest(
      params,
      session.mcpServerNames,
      session.connectorMcpServers
    );

    const autoAllow =
      session.runtimeMode === 'full-access' ||
      (mapped.mcpServer !== undefined && mapped.connector === undefined) ||
      (session.runtimeMode === 'auto-accept-edits' && mapped.isFileEdit && !params.protectedWrite);

    if (autoAllow) {
      const choice = pickMuseApprovalChoice(params.availableChoices, 'accept');
      if (choice) {
        // Defer until after StdioJsonRpcClient flushes the `{}` RequestReceipt
        // for `approval/request` so MSP never sees a decide before its receipt.
        setImmediate(() => {
          if (session.exited) return;
          void session.client
            .request(MUSE_CLIENT_METHODS.approvalDecide, {
              commandId: uuidv7(),
              sessionId: session.nativeSessionId,
              approvalId: params.approvalId,
              choiceId: choice.choiceId,
              requirementId: params.currentRequirementId,
            })
            .catch((error) => {
              this.logger.warn('Failed to auto-approve Muse request', {
                sessionId: session.sessionId,
                approvalId: params.approvalId,
                error: error instanceof Error ? error.message : String(error),
              });
            });
        });
        return;
      }
    }

    session.approvals.set(params.approvalId, params);
    this.emit(session.sessionId, {
      type: 'request.opened',
      turnId: this.resolveTurnId(session, params.turnId),
      requestId: params.approvalId,
      requestType: mapped.requestType,
      title: mapped.title,
      ...(mapped.detail ? { detail: mapped.detail } : {}),
      options: mapped.options,
      ...(mapped.connector ? { connector: mapped.connector } : {}),
      raw: { source: MUSE_SERVER_REQUESTS.approvalRequest, payload: params },
    });
  }

  private emit(sessionId: string, event: EmittableEvent): void {
    const full: ProviderRuntimeEvent = {
      ...event,
      eventId: randomUUID(),
      provider: PROVIDER,
      sessionId,
      createdAt: new Date().toISOString(),
    };
    for (const listener of this.listeners) {
      try {
        listener(full);
      } catch (error) {
        this.logger.error('Provider event listener threw', {
          sessionId,
          eventType: full.type,
          error: error instanceof Error ? error.message : String(error),
        });
      }
    }
  }
}

export function createMuseAdapter(options: MuseAdapterOptions = {}): MuseAdapter {
  return new MuseAdapter(options);
}
