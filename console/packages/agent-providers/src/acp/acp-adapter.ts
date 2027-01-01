import { randomUUID } from 'node:crypto';
import { readFile, realpath } from 'node:fs/promises';
import { basename, isAbsolute, relative, resolve, sep } from 'node:path';
import { pathToFileURL } from 'node:url';
import type { ModelChoice } from '@switch-console/shared/session-v1';
import type {
  ModelSelection,
  ProviderAdapter,
  ProviderCapabilities,
  ProviderSendTurnInput,
  ProviderSessionStartInput,
  ProviderTurnStartResult,
} from '../adapter';
import {
  ProviderConversationUnavailableError,
  ProviderSessionError,
  SteerNotSentError,
  withoutProviderTag,
} from '../adapter';
import type {
  ApprovalDecision,
  ProviderItem,
  ProviderRuntimeEvent,
  ContextFill,
  TokenUsage,
  UserInputAnswers,
  UserInputQuestion,
} from '../events';
import { noAskSkillsDir } from '../host/managed-skills';
import {
  loginCommandOf,
  readiness,
  SIGNED_OUT_ERROR,
  signInWith,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';
import {
  JsonRpcError,
  noopLogger,
  StdioJsonRpcClient,
  type ProviderLogger,
} from '../transport/stdio-json-rpc';
import { pathScope } from '../workspace-scope';
import type {
  AcpAdapterOptions,
  AcpCompactionProgress,
  AcpProviderHooks,
  AcpSelectedAnswer,
  AcpSessionContext,
} from './hooks';
import { acpMcpServers, requireHttpMcp } from './mcp';
import {
  ACP_CANCELLED,
  modelConfigOption,
  effortConfigOption,
  modelsFromConfig,
  modelsFromList,
  type AcpConfigOption,
  type AcpInitializeResult,
  type AcpPermissionRequest,
  type AcpPromptCapabilities,
  type AcpPromptUsage,
  type AcpSessionResult,
  type AcpSessionUpdate,
  type AcpToolCall,
} from './protocol';

export const ACP_CLIENT_INFO = { name: 'switch-console', version: '0.1.0' } as const;

/** The `initialize` request every ACP session and sign-in check opens with. */
export async function acpInitialize(
  client: StdioJsonRpcClient,
  hooks: Pick<AcpProviderHooks, 'clientCapabilities'>
): Promise<AcpInitializeResult> {
  return await client.request<AcpInitializeResult>('initialize', {
    protocolVersion: 1,
    clientInfo: ACP_CLIENT_INFO,
    clientCapabilities: {
      fs: { readTextFile: false, writeTextFile: false },
      terminal: false,
      ...hooks.clientCapabilities,
    },
  });
}

/** A provider's sign-in check, run the way its hooks say, always tidying up the process. */
export async function checkAcpSignIn(
  hooks: AcpProviderHooks,
  input: SignInCheckInput
): Promise<ProviderReadiness> {
  let client: StdioJsonRpcClient | undefined;
  let cleanup: (() => Promise<void>) | undefined;
  const handshake = async () => {
    const { cleanup: tidy, ...launch } = await hooks.launch(input);
    cleanup = tidy;
    client = new StdioJsonRpcClient({
      ...launch,
      cwd: input.cwd,
      logger: noopLogger,
      onExit: () => {},
    });
    return await acpInitialize(client, hooks);
  };
  const request = async <T>(method: string, params: unknown): Promise<T> => {
    if (!client) throw new Error(`${hooks.label} was asked ${method} before its handshake.`);
    return await client.request<T>(method, params);
  };
  const connection = () => {
    if (!client)
      throw new Error(
        `${hooks.label}'s sign-in check asked for the agent's connection before its handshake opened one.`
      );
    return client;
  };
  try {
    if (hooks.checkSignIn)
      return await hooks.checkSignIn({ ...input, handshake, request, connection });
    await handshake();
    return readiness(
      'unknown',
      `${hooks.label} started but has no sign-in check. If its sessions fail, run ${loginCommandOf(hooks, input.binaryPath)} on this device to sign in.`
    );
  } finally {
    await client?.dispose();
    try {
      await cleanup?.();
    } catch {
      // The check's answer stands; a failed removal must not replace it.
    }
  }
}

interface PendingDecision {
  responses: Map<ApprovalDecision, unknown>;
  settle: (value: unknown) => void;
}
interface PendingQuestion {
  questions: UserInputQuestion[];
  answer: (selected: AcpSelectedAnswer[]) => unknown;
  settle: (value: unknown) => void;
}
interface State {
  id: string;
  cwd: string;
  /** The environment the session's agent runs with, which `explainFailure` reads. */
  env: Record<string, string>;
  nativeId: string;
  client: StdioJsonRpcClient;
  turn: string | null;
  /** Called once when the running turn ends. */
  turnEnded: Array<() => void>;
  /**
   * Whether a `session/prompt` sent while one runs steers the running turn,
   * for this session's executable: see {@link AcpProviderHooks.steersRunningTurn}.
   */
  steering: boolean;
  /**
   * The running turn's latest `session/prompt`, counted from the session's
   * start: once a turn has been steered, only the answer to its latest prompt
   * ends it. Undefined until the turn's first prompt has been sent.
   */
  latestPrompt: number | undefined;
  /**
   * The running turn's prompts in the order sent, each with its answer once
   * it has one: a steered prompt the agent rejects hands the turn back to the
   * one before it.
   */
  turnPrompts: SentPrompt[];
  /**
   * What steered prompts the agent rejected carried, sent again once the
   * turn's other prompts have been answered: the host has already counted
   * them as delivered into the turn, so they are never dropped quietly.
   */
  undelivered: Array<Array<Record<string, unknown>>>;
  /** How many `session/prompt` requests the session has sent. */
  prompts: number;
  queue: ProviderSendTurnInput[];
  items: Map<string, ProviderItem>;
  decisions: Map<string, PendingDecision>;
  questions: Map<string, PendingQuestion>;
  messageId: string;
  messageText: string;
  /** The reasoning the agent is streaming now, shown as one item until something else arrives. */
  thought: { id: string; agentMessageId: string | undefined; text: string } | null;
  /** The running turn's spend, from the agent's answer to its prompt. */
  usage: TokenUsage[];
  /** How full the context is, from the agent's latest `usage_update`; unset until one arrives. */
  contextFill?: ContextFill;
  /** The model the session's models list says is selected, for an agent with no `model` option. */
  currentModelId: string | undefined;
  stopping: boolean;
  interrupted: boolean;
  /** Whether someone cancelled or declined one of this turn's approval requests. */
  refusedRequest: boolean;
  /**
   * Whether a message was steered into the turn (`hooks.steerMethod`): Junie
   * drops the tool call it is making when it takes the message, one it
   * started as the message came included, and never closes it, so a call
   * still open at the end of such a turn is closed as dropped rather than
   * failing the turn.
   */
  steered: boolean;
  context: string;
  /** The session's skills folder (`noAskSkillsDir`), or null for none. */
  skillsDir: string | null;
  runtimeMode: ProviderSessionStartInput['runtimeMode'];
  mcpNames: Set<string>;
  /** The registered servers whose tools are allowed without asking: all but the connectors. */
  autoApprovedMcpNames: Set<string>;
  /**
   * The latest announcement or update of each tool call this turn that
   * `mcpServerOf` placed on a server, by id.
   */
  mcpToolCalls: Map<string, AcpToolCall>;
  /**
   * Every kind and file each tool call this turn has named across its
   * announcement and updates, by id: an update or a permission request may
   * leave out what the call named before (`readsOnlySkills`).
   */
  toolCallsNamed: Map<string, NamedByToolCall>;
  prompt: AcpPromptCapabilities;
  configOptions: AcpConfigOption[];
  models: ModelChoice[];
  /** What the provider's `launch` prepared for this process, removed once it exits. */
  cleanup: (() => Promise<void>) | undefined;
  /** The removal of what `launch` prepared, once it has begun. */
  tidied: Promise<void> | undefined;
  /** A compaction `compactSession` asked for, with the latest progress the agent reported. */
  compaction: { progress: AcpCompactionProgress | undefined } | null;
}

/** How the agent answered one `session/prompt`. */
type PromptAnswer = { reason: string } | { error: unknown };

/** One `session/prompt` of the running turn. */
interface SentPrompt {
  seq: number;
  content: Array<Record<string, unknown>>;
  /** `steered` was sent into a running turn; `resent` again after the agent rejected that. */
  kind: 'first' | 'steered' | 'resent';
  answer?: PromptAnswer;
}

/**
 * A turn's spend with another answer's added: each `session/prompt` answer
 * reports only its own, and a turn whose rejected steer was sent again ran
 * more than one.
 */
function addUsage(total: TokenUsage[], more: TokenUsage[]): TokenUsage[] {
  const sum = total.map((entry) => ({ ...entry }));
  for (const entry of more) {
    const same = sum.find((existing) => existing.model === entry.model);
    if (!same) sum.push({ ...entry });
    else
      for (const key of [
        'inputTokens',
        'outputTokens',
        'cacheReadTokens',
        'cacheWriteTokens',
      ] as const)
        same[key] += entry[key];
  }
  return sum;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function fold(path: string): string {
  const resolved = resolve(path);
  return process.platform === 'darwin' || process.platform === 'win32'
    ? resolved.toLowerCase()
    : resolved;
}

function withinDirectory(root: string, path: string): boolean {
  const rest = relative(fold(root), fold(path));
  return rest === '' || (rest !== '..' && !rest.startsWith(`..${sep}`) && !isAbsolute(rest));
}

type Emittable<T = ProviderRuntimeEvent> = T extends ProviderRuntimeEvent
  ? Omit<T, 'eventId' | 'provider' | 'sessionId' | 'createdAt'>
  : never;

/**
 * One adapter for every agent that speaks the Agent Client Protocol. The
 * protocol is handled here, choosing behaviour from what the agent advertises
 * (`session/load` or `session/resume`, a models list or a `model` config
 * option); what differs between CLIs comes from {@link AcpProviderHooks}.
 */
/** Format `read_skill` MCP calls across ACP providers with the skill name and optional path. */
export function readSkillToolTitle(call: AcpToolCall): string | undefined {
  const title = call.title?.trim() ?? '';
  if (title !== 'read_skill' && !/(?:__|[_/:.])read_skill$/.test(title)) return undefined;
  const input = call.rawInput;
  if (!input || typeof input !== 'object') return undefined;
  const rawName = (input as Record<string, unknown>).name;
  const name = typeof rawName === 'string' && rawName.trim() ? rawName.trim() : undefined;
  if (!name) return undefined;
  const rawPath = (input as Record<string, unknown>).path;
  const path = typeof rawPath === 'string' && rawPath.trim() ? rawPath.trim() : undefined;
  return path ? `read_skill: ${name}/${path}` : `read_skill: ${name}`;
}

export class AcpAdapter implements ProviderAdapter {
  readonly provider: string;
  readonly capabilities: ProviderCapabilities;
  private readonly sessions = new Map<string, State>();
  private readonly listeners = new Set<(event: ProviderRuntimeEvent) => void>();
  private readonly logger: ProviderLogger;

  constructor(
    private readonly hooks: AcpProviderHooks,
    private readonly options: AcpAdapterOptions
  ) {
    this.provider = hooks.provider;
    // Steering follows the executable too: what a session advertises for a
    // mid-turn message is read from here, so a runtime that cannot steer
    // says so rather than having each steer refused.
    const binaryPath = options.binaryPath ?? hooks.defaultBinary;
    this.capabilities = {
      ...hooks.capabilities,
      steering: hooks.capabilities.steering && (hooks.steersRunningTurn?.(binaryPath) ?? true),
    };
    this.logger = options.logger ?? noopLogger;
  }

  subscribe(listener: (event: ProviderRuntimeEvent) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }
  hasSession(id: string): boolean {
    return this.sessions.has(id);
  }

  async startSession(input: ProviderSessionStartInput) {
    const { hooks } = this;
    if (this.hasSession(input.sessionId))
      throw new ProviderSessionError(hooks.provider, input.sessionId, 'session already started');
    const cwd = await realpath(input.cwd);
    const skillsDir = await noAskSkillsDir(input.skillsDir);
    const prefix = hooks.nativeSessionIdPrefix;
    if (input.resume && prefix && !input.resume.nativeSessionId.startsWith(prefix.prefix))
      throw new ProviderConversationUnavailableError(
        hooks.provider,
        input.sessionId,
        prefix.legacyMessage
      );
    const binaryPath = this.options.binaryPath ?? hooks.defaultBinary;
    const { cleanup, ...launch } = await hooks.launch({
      binaryPath,
      cwd,
      env: input.env,
      runtimeMode: input.runtimeMode,
      mcpServers: input.mcpServers,
      ...(skillsDir && input.nativeSkillsDir ? { skillsDir } : {}),
      ...(input.settings ? { settings: input.settings } : {}),
    });
    let client: StdioJsonRpcClient;
    try {
      client = new StdioJsonRpcClient({
        ...launch,
        cwd,
        logger: this.logger,
        onExit: (reason) => this.exited(input.sessionId, reason),
      });
    } catch (cause) {
      try {
        await cleanup?.();
      } catch {
        // The failed start is the answer; a failed removal must not replace it.
      }
      throw cause;
    }
    const state: State = {
      id: input.sessionId,
      cwd,
      env: input.env,
      nativeId: '',
      client,
      turn: null,
      turnEnded: [],
      steering: this.capabilities.steering,
      latestPrompt: undefined,
      turnPrompts: [],
      undelivered: [],
      prompts: 0,
      queue: [],
      compaction: null,
      items: new Map(),
      decisions: new Map(),
      questions: new Map(),
      messageId: '',
      messageText: '',
      thought: null,
      usage: [],
      currentModelId: undefined,
      stopping: false,
      interrupted: false,
      refusedRequest: false,
      steered: false,
      context: input.systemContext ?? '',
      skillsDir,
      runtimeMode: input.runtimeMode,
      mcpNames: new Set(Object.keys(input.mcpServers)),
      autoApprovedMcpNames: new Set(
        Object.keys(input.mcpServers).filter((name) => !input.connectorMcpServers.includes(name))
      ),
      mcpToolCalls: new Map(),
      toolCallsNamed: new Map(),
      prompt: {},
      configOptions: [],
      models: [],
      cleanup,
      tidied: undefined,
    };
    try {
      this.sessions.set(state.id, state);
      const context = this.context(state);
      client.onNotification('session/update', (params) => {
        const payload = params as { sessionId: string; update: AcpSessionUpdate };
        if (payload.sessionId === state.nativeId) this.update(state, payload.update);
      });
      client.onServerRequest('session/request_permission', (params) =>
        this.permission(state, context, params as AcpPermissionRequest)
      );
      hooks.extensions?.(context, {
        request: (method, handler) => client.onServerRequest(method, async (p) => handler(p)),
        notification: (method, handler) => client.onNotification(method, handler),
      });
      this.emit(state, { type: 'session.state.changed', status: 'starting' });
      const initialized = await acpInitialize(client, hooks);
      const agent = initialized.agentCapabilities ?? {};
      if (!hooks.mcpServersAtLaunch)
        requireHttpMcp(
          hooks.label,
          input.mcpServers,
          agent.mcpCapabilities?.http || hooks.mcpCapabilities?.http
        );
      state.prompt = {
        image: Boolean(agent.promptCapabilities?.image || hooks.promptCapabilities?.image),
        audio: Boolean(agent.promptCapabilities?.audio || hooks.promptCapabilities?.audio),
        embeddedContext: Boolean(
          agent.promptCapabilities?.embeddedContext || hooks.promptCapabilities?.embeddedContext
        ),
      };
      // Signing in belongs here: starting a session is work the user asked
      // for, so a browser opening is an answer to something they did. Sign-in
      // checks stop at the handshake above.
      const authMethodId = hooks.authMethodId?.(
        input.env,
        binaryPath,
        (initialized.authMethods ?? []).flatMap((method) => (method.id ? [method.id] : []))
      );
      if (
        authMethodId &&
        !(await hooks.alreadySignedIn?.({
          binaryPath,
          env: input.env,
          request: <T>(method: string, params: unknown) => client.request<T>(method, params),
        }))
      )
        await client.request('authenticate', { methodId: authMethodId });
      const mcpServers = hooks.mcpServersAtLaunch ? [] : acpMcpServers(input.mcpServers, input.env);
      let method = 'session/new';
      if (input.resume) {
        method = agent.loadSession
          ? 'session/load'
          : agent.sessionCapabilities?.resume
            ? 'session/resume'
            : '';
        if (!method)
          throw new ProviderConversationUnavailableError(
            hooks.provider,
            input.sessionId,
            `This ${hooks.label} cannot resume saved conversations.`
          );
        state.nativeId = input.resume.nativeSessionId.slice(prefix?.prefix.length ?? 0);
      }
      const result = await client
        .request<AcpSessionResult>(method, {
          cwd,
          mcpServers,
          ...(input.resume ? { sessionId: state.nativeId } : {}),
        })
        .catch((cause: unknown) => {
          if (input.resume && cause instanceof JsonRpcError && hooks.conversationMissing?.(cause))
            throw new ProviderConversationUnavailableError(
              hooks.provider,
              input.sessionId,
              `${hooks.label} has no saved conversation ${state.nativeId} to resume.`,
              { cause }
            );
          throw cause;
        });
      state.nativeId = result.sessionId ?? state.nativeId;
      if (!state.nativeId) throw new Error(`${hooks.label} returned no session ID.`);
      state.configOptions = result.configOptions ?? [];
      state.models = modelConfigOption(state.configOptions)
        ? modelsFromConfig(state.configOptions)
        : modelsFromList(result.models);
      state.currentModelId = result.models?.currentModelId;
      const mode = hooks.sessionMode?.(input.runtimeMode, result.modes);
      if (mode)
        await client.request('session/set_mode', { sessionId: state.nativeId, modeId: mode });
      const configured = hooks.sessionConfigOptions?.(input.runtimeMode, state.configOptions) ?? {};
      for (const [configId, value] of Object.entries(configured))
        await this.setConfigOption(state, configId, value);
      if (input.model && !state.models.length && hooks.listsItsModels?.(binaryPath, input.env))
        throw new Error(
          `${hooks.label} offered no models for this session, so it cannot run ${input.model.id}.`
        );
      const optionSettings = Object.fromEntries(
        (hooks.modelOptionSettings ?? []).flatMap((key) => {
          const value = input.settings?.[key];
          return value ? [[key, value]] : [];
        })
      );
      if (input.model) await this.selectModel(state, input.model, optionSettings);
      else {
        await this.selectLaunchModel(state, hooks.launchModel?.(input.env));
        await this.setModelOptions(
          state,
          this.currentModelId(state) ?? 'its model',
          {},
          optionSettings
        );
      }
      const nativeSessionId = `${prefix?.prefix ?? ''}${state.nativeId}`;
      this.emit(state, { type: 'session.started', nativeSessionId });
      this.emit(state, { type: 'session.state.changed', status: 'ready' });
      return { provider: hooks.provider, sessionId: state.id, nativeSessionId };
    } catch (cause) {
      await client.dispose();
      this.sessions.delete(state.id);
      await this.tidy(state);
      if (cause instanceof ProviderConversationUnavailableError) throw cause;
      const details =
        cause instanceof JsonRpcError &&
        typeof cause.data === 'object' &&
        cause.data !== null &&
        'details' in cause.data
          ? String(cause.data.details)
          : '';
      const signIn =
        cause instanceof JsonRpcError &&
        cause.code === -32000 &&
        SIGNED_OUT_ERROR.test(cause.message)
          ? `. ${signInWith(loginCommandOf(hooks, binaryPath))}`
          : '';
      // The cause's own words: never its class, nor the `[provider:session]` tag a provider error carries.
      const reason = cause instanceof Error ? withoutProviderTag(cause.message) : String(cause);
      const said = `${reason || String(cause)}${details ? `: ${details}` : ''}`;
      const stderr = withoutNoise(client.stderr, hooks.stderrNoise);
      const explained = hooks.explainFailure?.(`${said}\n${stderr}`, input.env);
      throw new ProviderSessionError(
        hooks.provider,
        state.id,
        `Could not start ${hooks.label}: ${said}${signIn}${explained ? `\n${explained}` : ''}${stderr ? `\n${stderr}` : ''}`,
        { cause }
      );
    }
  }

  /**
   * A message sent while a turn runs steers it where the session can. Through
   * the agent's own steering request where it has one (OpenCode's), or else
   * as another `session/prompt`, after which the turn ends with the answer
   * to its latest prompt: agy (1.5.17) answers the earlier prompt `end_turn`
   * as soon as the later one arrives and carries on in the same turn, so an
   * earlier prompt's answer ends nothing. Otherwise the message queues as a
   * turn of its own, except one sent with `expectedTurnId`: that is refused
   * with {@link SteerNotSentError}, having sent nothing, so the host queues it
   * instead.
   */
  async sendTurn(input: ProviderSendTurnInput): Promise<ProviderTurnStartResult> {
    const state = this.require(input.sessionId);
    for (const attachment of input.attachments ?? []) {
      await this.resolveAttachmentPath(state, attachment.path);
    }
    const { steerMethod } = this.hooks;
    if (steerMethod) {
      const running = state.turn && !state.interrupted ? state.turn : null;
      if (input.expectedTurnId && running !== input.expectedTurnId)
        throw new SteerNotSentError('The authorized turn is no longer running.');
      // A message waits its turn behind queued ones, and one that changes the
      // model runs as its own turn, where the model is applied.
      const blocked = !running
        ? null
        : state.queue.length
          ? 'Earlier messages are still waiting.'
          : input.model && !this.isCurrentModel(state, input.model)
            ? 'It changes the model.'
            : null;
      if (running && blocked && input.expectedTurnId)
        throw new SteerNotSentError(`Not steered into the running turn: ${blocked}`);
      if (running && !blocked) {
        const context = state.context;
        const prompt = await this.promptContent(state, input, context);
        // An agent that refuses the request (a build without it) has taken
        // nothing: the message queues, or the host queues it.
        const answer = await state.client
          .request<{ outcome?: unknown }>(steerMethod, { sessionId: state.nativeId, prompt })
          .catch((cause: unknown) => ({ refused: errorText(cause) }));
        if ('refused' in answer) {
          if (input.expectedTurnId)
            throw new SteerNotSentError(`${this.hooks.label} refused the steer: ${answer.refused}`);
        } else if (answer.outcome === 'injected') {
          if (state.context === context) state.context = '';
          state.steered = true;
          return { turnId: input.turnId, steeredInto: running };
        } else {
          if (answer.outcome !== 'promptRequired')
            throw new ProviderSessionError(
              this.hooks.provider,
              state.id,
              `${this.hooks.label} answered a steer with ${JSON.stringify(answer)}.`
            );
          if (input.expectedTurnId)
            throw new SteerNotSentError(`${this.hooks.label} had no running turn to steer.`);
        }
      }
    } else if (state.steering) {
      const turnId = state.turn;
      if (input.expectedTurnId && turnId !== input.expectedTurnId)
        throw new SteerNotSentError('The authorized turn is no longer running.');
      if (turnId && this.canSteer(state, input)) {
        const context = state.context;
        const content = await this.promptContent(state, input, context);
        // The turn may have ended, or stopped being steerable, while the
        // attachments were read.
        if (state.turn === turnId && this.canSteer(state, input)) {
          if (state.context === context) state.context = '';
          this.settle(
            state,
            turnId,
            Promise.resolve(this.prompt(state, turnId, content, 'steered'))
          );
          return { turnId: input.turnId, steeredInto: turnId };
        }
      }
      if (input.expectedTurnId)
        throw new SteerNotSentError(`${this.hooks.label} is not ready to take a message mid-turn.`);
    } else if (input.expectedTurnId) {
      throw new SteerNotSentError(`${this.hooks.label} cannot steer a running turn.`);
    }
    state.queue.push(input);
    if (!state.turn) this.drain(state);
    return { turnId: input.turnId };
  }

  /**
   * Whether a prompt sent now would steer the running turn: not before the
   * turn's first prompt has been sent (the second would reach the agent
   * first), once it is being interrupted, while it waits on an approval or a
   * question (the prompt would be read in place of the answer), behind
   * messages already waiting, or for a message that changes the model, which
   * runs as its own turn where the model is applied.
   */
  private canSteer(state: State, input: ProviderSendTurnInput): boolean {
    return (
      state.steering &&
      state.turn !== null &&
      !state.queue.length &&
      !(input.model && !this.isCurrentModel(state, input.model)) &&
      state.latestPrompt !== undefined &&
      !state.interrupted &&
      !state.decisions.size &&
      !state.questions.size
    );
  }

  private drain(state: State): void {
    if (state.turn || state.compaction || state.stopping || !this.hasSession(state.id)) return;
    const input = state.queue.shift();
    if (!input) return;
    state.turn = input.turnId;
    state.latestPrompt = undefined;
    state.turnPrompts = [];
    state.undelivered = [];
    state.interrupted = false;
    state.refusedRequest = false;
    state.steered = false;
    state.messageId = randomUUID();
    state.thought = null;
    state.usage = [];
    state.items.clear();
    state.mcpToolCalls.clear();
    state.toolCallsNamed.clear();
    this.emit(state, { type: 'turn.started', turnId: input.turnId });
    this.emit(state, { type: 'session.state.changed', status: 'running' });
    this.settle(state, input.turnId, this.run(state, input));
  }

  /**
   * Ends turn `turnId` with the answer to one of its prompts, unless a later
   * prompt has been sent into it since: that one's answer ends it instead. A
   * steered prompt the agent rejects outright was never taken into the turn:
   * it leaves the turn's prompts, the turn goes on to end with the latest
   * real answer, and its message is sent again first, still in this turn.
   */
  private settle(
    state: State,
    turnId: string,
    prompt: Promise<{ seq: number; stopReason: Promise<string> }>
  ): void {
    let entry: SentPrompt | undefined;
    const answered = (answer: PromptAnswer) => {
      if (state.turn !== turnId) return;
      if (!entry) {
        // The turn's first prompt failed before it was sent.
        this.finish(state, answer);
        return;
      }
      entry.answer = answer;
      if ('error' in answer && entry.kind !== 'first' && !state.interrupted) {
        state.turnPrompts.splice(state.turnPrompts.indexOf(entry), 1);
        if (entry.kind === 'resent') {
          this.complete(
            state,
            'error',
            `${this.hooks.label} did not take a message sent mid-turn, sent again after the turn: ${errorText(answer.error)}`
          );
          return;
        }
        state.undelivered.push(entry.content);
        this.emit(state, {
          type: 'runtime.warning',
          message: `${this.hooks.label} did not take the message sent mid-turn (${errorText(answer.error)}); it will be sent again when the turn's current work is done.`,
        });
        if (entry.seq !== state.latestPrompt) return;
        const latest = state.turnPrompts.at(-1)!;
        state.latestPrompt = latest.seq;
        if (latest.answer) this.conclude(state, turnId, latest.answer);
        return;
      }
      if (entry.seq !== state.latestPrompt) return;
      this.conclude(state, turnId, answer);
    };
    void prompt
      .then((sent) => {
        entry = state.turnPrompts.find((sentPrompt) => sentPrompt.seq === sent.seq);
        return sent.stopReason;
      })
      .then(
        (reason) => answered({ reason }),
        (error: unknown) => answered({ error })
      );
  }

  /**
   * The turn's latest prompt has its answer. Messages the agent rejected
   * mid-turn are sent again first, together, as the turn's next prompt; once
   * none are left the turn ends with the answer.
   */
  private conclude(state: State, turnId: string, answer: PromptAnswer): void {
    const undelivered = state.undelivered.splice(0);
    if (
      undelivered.length &&
      !state.interrupted &&
      !('error' in answer) &&
      answer.reason === 'end_turn'
    ) {
      this.settle(
        state,
        turnId,
        Promise.resolve(this.prompt(state, turnId, undelivered.flat(), 'resent'))
      );
      return;
    }
    if (undelivered.length)
      this.emit(state, {
        type: 'runtime.warning',
        message: `${undelivered.length === 1 ? 'A message' : `${undelivered.length} messages`} sent mid-turn that ${this.hooks.label} did not take ${undelivered.length === 1 ? 'was' : 'were'} not sent again: the turn ended first.`,
      });
    this.finish(state, answer);
  }

  /** Ends the running turn with the answer to its latest prompt. */
  private finish(state: State, answer: PromptAnswer): void {
    if ('error' in answer) {
      if (state.interrupted) {
        this.complete(state, 'interrupted', 'Interrupted.');
        return;
      }
      const said = promptErrorText(answer.error);
      const explained = this.hooks.explainFailure?.(said, state.env);
      this.complete(state, 'error', explained ? `${said}\n${explained}` : said);
      return;
    }
    const { reason } = answer;
    const failed =
      reason === 'end_turn' && !state.interrupted && state.messageText
        ? this.hooks.failedReply?.(state.messageText)
        : undefined;
    if (failed) {
      this.complete(state, 'error', failed);
      return;
    }
    // `cancelled` answers our own `session/cancel`, or follows a request
    // someone cancelled or declined; an agent that cancels unasked (Junie,
    // when every model refuses it) has failed.
    const interrupted = state.interrupted || (reason === 'cancelled' && state.refusedRequest);
    // What it was saying when it gave up is its reason (Junie writes a model
    // call's error as its reply, then cancels), else the turn would end bare.
    const said = state.messageText.trim();
    this.complete(
      state,
      interrupted ? 'interrupted' : reason === 'end_turn' ? 'completed' : 'error',
      interrupted
        ? 'Interrupted.'
        : reason === 'end_turn'
          ? undefined
          : reason === 'cancelled'
            ? `${this.hooks.label} cancelled the turn itself, without being interrupted${said ? `: ${said}` : '.'}`
            : `${this.hooks.label} stopped: ${reason}`
    );
  }

  private async run(
    state: State,
    input: ProviderSendTurnInput
  ): Promise<{ seq: number; stopReason: Promise<string> }> {
    if (input.model) await this.setModel(state.id, input.model);
    const context = state.context;
    const content = await this.promptContent(state, input, context);
    if (state.context === context) state.context = '';
    return this.prompt(state, input.turnId, content, 'first');
  }

  /**
   * Sends one `session/prompt` into turn `turnId` and makes it the turn's
   * latest. Its number is taken as it is sent, so a later prompt is always
   * later here. agy reports usage only on the answer that ends its turn (an
   * earlier prompt it answers early carries none), and every answer's usage
   * is added to the turn's.
   */
  private prompt(
    state: State,
    turnId: string,
    prompt: Array<Record<string, unknown>>,
    kind: SentPrompt['kind']
  ): { seq: number; stopReason: Promise<string> } {
    const seq = ++state.prompts;
    state.latestPrompt = seq;
    state.turnPrompts.push({ seq, content: prompt, kind });
    const stopReason = state.client
      .request<{ stopReason: string; usage?: AcpPromptUsage }>('session/prompt', {
        sessionId: state.nativeId,
        prompt,
      })
      .then(({ stopReason, usage }) => {
        if (usage && state.turn === turnId)
          state.usage = addUsage(state.usage, this.turnUsage(state, usage));
        return stopReason;
      });
    return { seq, stopReason };
  }

  /** A turn's spend, under the model selected when it ended. */
  private turnUsage(state: State, usage: AcpPromptUsage): TokenUsage[] {
    const counts = {
      inputTokens: usage.inputTokens ?? 0,
      outputTokens:
        (usage.outputTokens ?? 0) +
        (this.hooks.thoughtTokensSeparate ? (usage.thoughtTokens ?? 0) : 0),
      cacheReadTokens: usage.cachedReadTokens ?? 0,
      cacheWriteTokens: usage.cachedWriteTokens ?? 0,
    };
    if (Object.values(counts).every((count) => count === 0)) return [];
    const model =
      modelConfigOption(state.configOptions)?.currentValue ?? state.currentModelId ?? 'unknown';
    return [{ model, ...counts }];
  }

  private async resolveAttachmentPath(state: State, attachmentPath: string): Promise<string> {
    if (!attachmentPath || typeof attachmentPath !== 'string' || attachmentPath.includes('\0')) {
      throw new ProviderSessionError(
        this.provider,
        state.id,
        `Invalid attachment path: ${String(attachmentPath)}`
      );
    }
    const target = resolve(state.cwd, attachmentPath);
    if (!withinDirectory(state.cwd, target)) {
      throw new ProviderSessionError(
        this.provider,
        state.id,
        `Attachment path '${attachmentPath}' is outside the session workspace.`
      );
    }
    let real: string;
    try {
      real = await realpath(target);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') {
        return target;
      }
      throw error;
    }
    if (!withinDirectory(state.cwd, real)) {
      throw new ProviderSessionError(
        this.provider,
        state.id,
        `Attachment path '${attachmentPath}' is outside the session workspace.`
      );
    }
    return real;
  }

  /**
   * The ACP prompt content for a message: its text, with `context` first, and
   * its attachments. The caller clears the pending context once a request has
   * taken it.
   */
  private async promptContent(
    state: State,
    input: ProviderSendTurnInput,
    context: string
  ): Promise<Array<Record<string, unknown>>> {
    const prompt: Array<Record<string, unknown>> = [
      { type: 'text', text: context ? `${context}\n\n${input.text}` : input.text },
    ];
    for (const attachment of input.attachments ?? []) {
      const { mimeType } = attachment;
      const path = await this.resolveAttachmentPath(state, attachment.path);
      const media = mimeType.startsWith('image/')
        ? state.prompt.image && 'image'
        : mimeType.startsWith('audio/')
          ? state.prompt.audio && 'audio'
          : undefined;
      if (media) {
        prompt.push({ type: media, data: (await readFile(path)).toString('base64'), mimeType });
      } else if (state.prompt.embeddedContext) {
        prompt.push({
          type: 'resource',
          resource: {
            uri: pathToFileURL(path).href,
            mimeType,
            ...(mimeType.startsWith('text/') || /json|xml/.test(mimeType)
              ? { text: await readFile(path, 'utf8') }
              : { blob: (await readFile(path)).toString('base64') }),
          },
        });
      } else {
        prompt.push({
          type: 'resource_link',
          uri: pathToFileURL(path).href,
          name: basename(path),
          mimeType,
        });
      }
    }
    return prompt;
  }

  async contextUsage(id: string): Promise<ContextFill | null> {
    return this.require(id).contextFill ?? null;
  }

  async canCompact(id: string): Promise<boolean> {
    this.require(id);
    return this.hooks.compaction !== undefined;
  }

  /**
   * Sends the agent's compaction prompt between turns and resolves once the
   * agent reports the compaction completed. Messages sent meanwhile wait
   * behind it.
   */
  async compactSession(id: string): Promise<void> {
    const state = this.require(id);
    const { compaction, label } = this.hooks;
    if (!compaction)
      throw new ProviderSessionError(
        this.provider,
        id,
        `${label} sessions cannot be compacted from Switch.`
      );
    if (state.turn || state.queue.length || state.compaction) throw new Error('SESSION_BUSY');
    const requested: { progress: AcpCompactionProgress | undefined } = { progress: undefined };
    state.compaction = requested;
    try {
      const { stopReason } = await state.client.request<{ stopReason: string }>('session/prompt', {
        sessionId: state.nativeId,
        prompt: [{ type: 'text', text: compaction.prompt }],
      });
      const progress = requested.progress as AcpCompactionProgress | undefined;
      if (progress?.status === 'failed')
        throw new Error(`${label} could not compact the session: ${progress.message}`);
      if (progress?.status !== 'completed')
        throw new Error(
          `${label} answered ${compaction.prompt} (${stopReason}) without completing a compaction.`
        );
    } finally {
      state.compaction = null;
      this.drain(state);
    }
  }

  async interruptTurn(id: string): Promise<void> {
    const state = this.require(id);
    if (!state.turn) return;
    state.interrupted = true;
    state.client.notify('session/cancel', { sessionId: state.nativeId });
    this.cancelPending(state);
  }

  async listModels(id: string): Promise<ModelChoice[]> {
    return this.require(id).models;
  }

  async setModel(id: string, model: ModelSelection): Promise<void> {
    await this.selectModel(this.require(id), model, {});
  }

  /**
   * Selects the model, then the reasoning effort it runs at: the one it was
   * chosen with, or else the one among `settings`, the agent's advanced
   * settings that are model options. The model goes first because selecting
   * one can change the levels on offer.
   */
  private async selectModel(
    state: State,
    chosen: ModelSelection,
    settings: Record<string, string>
  ): Promise<void> {
    const model = this.selectionOf(state, chosen);
    const modelId = this.sessionModelId(state, model);
    if (!modelConfigOption(state.configOptions)) {
      await state.client.request('session/set_model', {
        sessionId: state.nativeId,
        modelId,
      });
      state.currentModelId = modelId;
    } else {
      if (!state.models.some((choice) => choice.id === modelId))
        throw new ProviderSessionError(this.provider, state.id, `Unavailable model: ${chosen.id}`);
      await this.requestConfigOption(state, 'model', modelId);
    }
    await this.setModelOptions(state, chosen.id, model.options ?? {}, settings);
  }

  /**
   * Sets the options the model named `model` runs with: `chosen`, those it was
   * chosen with, over `settings`, the agent's advanced settings that are model
   * options.
   */
  private async setModelOptions(
    state: State,
    model: string,
    chosen: Record<string, string>,
    settings: Record<string, string>
  ): Promise<void> {
    const fromSettings = this.optionsByConfigId(settings);
    const options = new Map([...fromSettings, ...this.optionsByConfigId(chosen)]);
    for (const [configId, option] of options) {
      if (effortConfigOption(state.configOptions)?.id !== configId)
        throw new ProviderSessionError(
          this.provider,
          state.id,
          fromSettings.get(configId) === option
            ? `${this.hooks.label} offers no '${option.key}' option for ${model}. Clear the agent's ${option.key} setting, or choose a model that takes it.`
            : `${this.hooks.label} offers no '${option.key}' option for ${model}. Choose the model again.`
        );
      await this.setConfigOption(state, configId, option.value);
    }
  }

  /**
   * Model options by the session config option each sets, with the key it was
   * saved under. Where two keys set the same one, the later wins.
   */
  private optionsByConfigId(
    options: Record<string, string>
  ): Map<string, { key: string; value: string }> {
    return new Map(
      Object.entries(options).map(([key, value]) => [this.optionConfigId(key), { key, value }])
    );
  }

  /** `model` as the session selects it (`hooks.modelSelection`). */
  private selectionOf(state: State, model: ModelSelection): ModelSelection {
    const selection = this.hooks.modelSelection?.(model.id, state.models, state.env);
    return selection
      ? { id: selection.id, options: { ...selection.options, ...model.options } }
      : model;
  }

  /** The id of the model the session runs now, where it has said. */
  private currentModelId(state: State): string | undefined {
    return modelConfigOption(state.configOptions)?.currentValue ?? state.currentModelId;
  }

  /**
   * `hooks.launchModel`'s model, where the session started on another and
   * lists none by that id: selected as the agent's own picker would, without
   * the check that it is offered.
   */
  private async selectLaunchModel(state: State, model: string | undefined): Promise<void> {
    if (!model || state.models.some((choice) => choice.id === model)) return;
    if (this.currentModelId(state) === model) return;
    if (modelConfigOption(state.configOptions)) {
      await this.requestConfigOption(state, 'model', model);
      return;
    }
    await state.client.request('session/set_model', { sessionId: state.nativeId, modelId: model });
    state.currentModelId = model;
  }

  /** The session config option a saved model option key sets. */
  private optionConfigId(key: string): string {
    return this.hooks.modelOptionAliases?.[key] ?? key;
  }

  /** The session's own id for `model` (`hooks.sessionModelId`). */
  private sessionModelId(state: State, model: ModelSelection): string {
    return this.hooks.sessionModelId?.(model.id, state.models, state.env) ?? model.id;
  }

  /** Whether `chosen` is what the session runs now, options included. */
  private isCurrentModel(state: State, chosen: ModelSelection): boolean {
    const model = this.selectionOf(state, chosen);
    if (this.currentModelId(state) !== this.sessionModelId(state, model)) return false;
    return [...this.optionsByConfigId(model.options ?? {})].every(
      ([configId, { value }]) =>
        state.configOptions.find((option) => option.id === configId)?.currentValue === value
    );
  }

  /** Sets a session config option to a value it offers, as a provider's hooks ask for the runtime mode. */
  private async setConfigOption(state: State, configId: string, value: string): Promise<void> {
    const option = state.configOptions.find((candidate) => candidate.id === configId);
    if (!option) throw new Error(`${this.hooks.label} offers no '${configId}' session option.`);
    const offered = (option.options ?? []).flatMap((choice) =>
      'value' in choice ? [choice.value] : choice.options.map((nested) => nested.value)
    );
    if (option.type === 'select' && !offered.includes(value))
      throw new Error(
        `${this.hooks.label} does not offer '${value}' for its '${configId}' option; it offers ${offered.join(', ')}.`
      );
    await this.requestConfigOption(state, configId, value);
  }

  private async requestConfigOption(state: State, configId: string, value: string): Promise<void> {
    const result = await state.client.request<{ configOptions?: AcpConfigOption[] }>(
      'session/set_config_option',
      { sessionId: state.nativeId, configId, value }
    );
    if (result.configOptions) this.applyConfigOptions(state, result.configOptions);
  }

  async respondToRequest(id: string, requestId: string, decision: ApprovalDecision): Promise<void> {
    const state = this.require(id);
    const pending = state.decisions.get(requestId);
    if (!pending)
      throw new ProviderSessionError(this.provider, id, `No pending approval ${requestId}`);
    const response = pending.responses.get(decision);
    if (response === undefined && decision !== 'cancel' && decision !== 'decline')
      throw new ProviderSessionError(this.provider, id, `Decision ${decision} is not offered`);
    state.decisions.delete(requestId);
    if (decision === 'cancel' || decision === 'decline') state.refusedRequest = true;
    pending.settle(response ?? ACP_CANCELLED);
    this.emit(state, { type: 'request.resolved', requestId, decision });
  }

  async respondToUserInput(
    id: string,
    requestId: string,
    answers: UserInputAnswers
  ): Promise<void> {
    const state = this.require(id);
    const pending = state.questions.get(requestId);
    if (!pending)
      throw new ProviderSessionError(this.provider, id, `No pending question ${requestId}`);
    const selected = pending.questions.map((question): AcpSelectedAnswer => {
      const answer = answers[question.id];
      const given = Array.isArray(answer) ? answer : typeof answer === 'string' ? [answer] : [];
      const offered = (value: string) => question.options.some((option) => option.value === value);
      const values = given.filter(offered);
      const typed = given.filter((value) => !offered(value));
      if (
        !given.length ||
        (!question.multiSelect && given.length !== 1) ||
        typed.length > (question.allowCustomAnswer ? 1 : 0)
      )
        throw new ProviderSessionError(
          this.provider,
          id,
          `Invalid answer for ${question.id}: choose one of the offered answers.`
        );
      return { questionId: question.id, values, ...(typed.length ? { custom: typed[0]! } : {}) };
    });
    state.questions.delete(requestId);
    pending.settle(pending.answer(selected));
    this.emit(state, { type: 'user-input.resolved', requestId });
  }

  private context(state: State): AcpSessionContext {
    const active = () => (state.turn && !state.interrupted ? state.turn : null);
    return {
      get turnId() {
        return active();
      },
      runtimeMode: state.runtimeMode,
      mcpServerNames: state.mcpNames,
      askQuestions: async (questions, answer) => {
        const turnId = active();
        if (!turnId) return ACP_CANCELLED;
        const requestId = randomUUID();
        return await new Promise((settle) => {
          state.questions.set(requestId, { questions, answer, settle });
          this.emit(state, { type: 'user-input.requested', turnId, requestId, questions });
        });
      },
      requestDecision: async ({ requestType, title, detail, options, connector }) => {
        const turnId = active();
        if (!turnId) return ACP_CANCELLED;
        const requestId = randomUUID();
        const responses = new Map<ApprovalDecision, unknown>();
        for (const option of options)
          if (option.decision !== 'cancel') responses.set(option.decision, option.response);
        return await new Promise((settle) => {
          state.decisions.set(requestId, { responses, settle });
          this.emit(state, {
            type: 'request.opened',
            turnId,
            requestId,
            requestType,
            title,
            ...(detail === undefined ? {} : { detail }),
            options: options.map(({ decision, label }) => ({ decision, label })),
            ...(connector === undefined ? {} : { connector }),
          });
        });
      },
      completeItem: (item) => {
        if (!state.turn) return;
        this.emit(state, { type: 'item.completed', turnId: state.turn, item });
      },
    };
  }

  private async permission(
    state: State,
    context: AcpSessionContext,
    request: AcpPermissionRequest
  ): Promise<unknown> {
    if (request.sessionId !== state.nativeId || !state.turn || state.interrupted)
      return ACP_CANCELLED;
    const vendor = this.hooks.permission?.(context, request);
    if (vendor) return await vendor;
    const { toolCall } = request;
    // The request's tool call updates one the agent announced and may name
    // nothing but its id: what it leaves out is the announced call's.
    const announced = state.items.get(toolCall.toolCallId);
    const kind =
      this.hooks.toolKind?.(toolCall.title ? toolCall : { ...toolCall, title: announced?.title }) ??
      toolCall.kind ??
      (announced?.type === 'command_execution'
        ? 'execute'
        : announced?.type === 'file_change'
          ? 'edit'
          : undefined);
    const once = request.options.find((option) => option.kind === 'allow_once');
    // The request's own call first, then the call as it was placed, asked
    // again with the request: an agent may name the server only across the two.
    const placed = state.mcpToolCalls.get(toolCall.toolCallId);
    const server =
      this.hooks.mcpServerOf?.(toolCall, state.mcpNames, toolCall) ??
      (placed && this.hooks.mcpServerOf?.(placed, state.mcpNames, toolCall));
    // In auto mode whatever automatic review the agent has ran before it
    // asked (see `sessionMode`), so a request that reaches here goes to a person.
    if (
      once &&
      ((server !== undefined && state.autoApprovedMcpNames.has(server)) ||
        state.runtimeMode === 'full-access' ||
        (state.runtimeMode === 'auto-accept-edits' && kind === 'edit') ||
        (kind === 'read' &&
          server === undefined &&
          readsOnlySkills(
            state.skillsDir,
            namedBy(toolCall, kind, state.toolCallsNamed.get(toolCall.toolCallId))
          )))
    )
      return { outcome: { outcome: 'selected', optionId: once.optionId } };
    const options: Array<{ decision: ApprovalDecision; label: string; response: unknown }> = [];
    const persistent = this.hooks.persistentPermissionKinds ?? [];
    for (const option of request.options) {
      if (persistent.includes(option.kind)) continue;
      const decision =
        option.kind === 'allow_once'
          ? 'accept'
          : option.kind === 'allow_always'
            ? 'acceptForSession'
            : option.kind === 'reject_once'
              ? 'decline'
              : undefined;
      // Permanent policies are intentionally not offered by this session UI.
      if (
        !decision ||
        options.some((offered) => offered.decision === decision) ||
        /future|permanent/i.test(`${option.optionId} ${option.name}`)
      )
        continue;
      options.push({
        decision,
        label: option.name,
        response: { outcome: { outcome: 'selected', optionId: option.optionId } },
      });
    }
    options.push({ decision: 'cancel', label: 'Cancel', response: ACP_CANCELLED });
    const mcp = server !== undefined && state.mcpNames.has(server);
    return await context.requestDecision({
      requestType: mcp
        ? 'mcp_tool_approval'
        : kind === 'execute'
          ? 'command_execution_approval'
          : kind === 'edit'
            ? 'file_change_approval'
            : 'tool_approval',
      title:
        this.hooks.toolTitle?.(toolCall) ??
        toolCall.title ??
        announced?.title ??
        `${this.hooks.label} needs permission`,
      options,
      ...(mcp && !state.autoApprovedMcpNames.has(server) ? { connector: server } : {}),
    });
  }

  private applyConfigOptions(state: State, options: AcpConfigOption[]): void {
    state.configOptions = options;
    if (modelConfigOption(options)) state.models = modelsFromConfig(options);
  }

  private update(state: State, update: AcpSessionUpdate): void {
    if (update.sessionUpdate === 'config_option_update' && update.configOptions) {
      this.applyConfigOptions(state, update.configOptions);
      return;
    }
    if (update.sessionUpdate === 'usage_update') {
      if (typeof update.used === 'number' && update.used >= 0)
        state.contextFill = {
          usedTokens: update.used,
          windowTokens: typeof update.size === 'number' && update.size > 0 ? update.size : null,
        };
      return;
    }
    const compaction = this.hooks.compaction?.progress(update);
    if (compaction) {
      this.compactionProgress(state, compaction);
      return;
    }
    if (!state.turn) return;
    if (
      update.sessionUpdate === 'agent_thought_chunk' &&
      update.content &&
      !Array.isArray(update.content) &&
      update.content.type === 'text'
    ) {
      this.thoughtChunk(state, state.turn, update.messageId, update.content.text ?? '');
      return;
    }
    if (
      update.sessionUpdate === 'agent_message_chunk' &&
      update.content &&
      !Array.isArray(update.content) &&
      update.content.type === 'text'
    ) {
      this.finishThought(state, 'completed');
      if (!state.messageText)
        this.emit(state, {
          type: 'item.started',
          turnId: state.turn,
          item: {
            id: state.messageId,
            type: 'assistant_message',
            status: 'in_progress',
            title: '',
            text: '',
          },
        });
      state.messageText += update.content.text ?? '';
      this.emit(state, {
        type: 'content.delta',
        turnId: state.turn,
        itemId: state.messageId,
        delta: update.content.text ?? '',
      });
      return;
    }
    if (
      (update.sessionUpdate === 'tool_call' || update.sessionUpdate === 'tool_call_update') &&
      update.toolCallId
    )
      this.toolUpdate(state, state.turn, {
        ...update,
        toolCallId: update.toolCallId,
        content: Array.isArray(update.content) ? update.content : [],
      });
  }

  /** A piece of the agent's reasoning: a new item when its message changes, else more of the current one. */
  private thoughtChunk(
    state: State,
    turnId: string,
    agentMessageId: string | undefined,
    text: string
  ): void {
    if (state.thought && state.thought.agentMessageId !== agentMessageId)
      this.finishThought(state, 'completed');
    if (!state.thought) {
      state.thought = { id: randomUUID(), agentMessageId, text: '' };
      this.emit(state, {
        type: 'item.started',
        turnId,
        item: {
          id: state.thought.id,
          type: 'reasoning',
          status: 'in_progress',
          title: 'Reasoning',
          text: '',
        },
      });
    }
    state.thought.text += text;
    this.emit(state, { type: 'item.delta', turnId, itemId: state.thought.id, delta: text });
  }

  private finishThought(state: State, status: 'completed' | 'failed'): void {
    const thought = state.thought;
    if (!state.turn || !thought) return;
    state.thought = null;
    this.emit(state, {
      type: 'item.completed',
      turnId: state.turn,
      item: { id: thought.id, type: 'reasoning', status, title: 'Reasoning', text: thought.text },
    });
  }

  /**
   * Progress of a compaction: the one `compactSession` waits for, or one the
   * agent ran on its own inside a turn, which shows there as an item.
   */
  private compactionProgress(state: State, progress: AcpCompactionProgress): void {
    if (state.compaction) {
      state.compaction.progress = progress;
      return;
    }
    const turnId = state.turn;
    if (!turnId) return;
    const running = [...state.items.values()].find(
      (item) => item.type === 'context_compaction' && item.status === 'in_progress'
    );
    const item: ProviderItem = running ?? {
      id: randomUUID(),
      type: 'context_compaction',
      status: 'in_progress',
      title: 'Context compaction',
    };
    if (progress.status === 'started') {
      if (running) return;
      state.items.set(item.id, item);
      this.emit(state, { type: 'item.started', turnId, item });
      return;
    }
    const done: ProviderItem = {
      ...item,
      status: progress.status,
      ...(progress.status === 'failed' ? { text: progress.message } : {}),
      ...(progress.status === 'completed'
        ? { compaction: { trigger: 'auto', tokensBefore: null, tokensAfter: null } }
        : {}),
    };
    state.items.set(item.id, done);
    this.emit(state, { type: 'item.completed', turnId, item: done });
  }

  private toolUpdate(state: State, turnId: string, update: AcpToolCall): void {
    this.finishThought(state, 'completed');
    const old = state.items.get(update.toolCallId);
    const kind = this.hooks.toolKind?.(update) ?? update.kind;
    const server = this.hooks.mcpServerOf?.(update, state.mcpNames);
    if (server !== undefined) state.mcpToolCalls.set(update.toolCallId, update);
    state.toolCallsNamed.set(
      update.toolCallId,
      namedBy(update, kind, state.toolCallsNamed.get(update.toolCallId))
    );
    const text = (update.content ?? [])
      .map((part) =>
        part.type === 'diff' ? `${part.path}\n${part.newText ?? ''}` : (part.content?.text ?? '')
      )
      .join('\n');
    const output = update.rawOutput;
    const outputFailed =
      output &&
      (Boolean(output.error) ||
        output.rejected === true ||
        output.permissionDenied === true ||
        (typeof output.exitCode === 'number' && output.exitCode !== 0));
    const toolText =
      this.hooks.toolResultText?.(update, text) ??
      [text, output ? JSON.stringify(output, null, 2) : ''].filter(Boolean).join('\n');
    const item: ProviderItem = {
      id: update.toolCallId,
      type:
        (old?.type !== 'tool_call' ? old?.type : undefined) ??
        this.hooks.itemType?.(update) ??
        (server !== undefined || update.toolCallId.startsWith('mcp_')
          ? 'mcp_tool_call'
          : kind === 'execute'
            ? 'command_execution'
            : kind === 'edit'
              ? 'file_change'
              : 'tool_call'),
      // A later update repeating the bare tool name keeps the hook's or read_skill title.
      title:
        this.hooks.toolTitle?.(update) ??
        readSkillToolTitle(update) ??
        (old?.title.startsWith('read_skill: ')
          ? old.title
          : this.hooks.toolTitle && old
            ? old.title
            : (update.title ?? old?.title)) ??
        'Tool',
      status: outputFailed
        ? 'failed'
        : update.status === 'completed'
          ? 'completed'
          : update.status === 'failed'
            ? 'failed'
            : (old?.status ?? 'in_progress'),
      ...(toolText || old?.text ? { text: toolText || old?.text } : {}),
    };
    state.items.set(item.id, item);
    // An item whose real type is learned only from a later update (Qwen names a
    // deferred `tool_call` as `agent` one update after announcing it) starts
    // again under that type, so a subagent is seen starting as a subagent.
    // Consumers key items by id, so the second start replaces the first.
    this.emit(state, {
      type:
        item.status === 'completed' || item.status === 'failed'
          ? 'item.completed'
          : old && old.type === item.type
            ? 'item.updated'
            : 'item.started',
      turnId,
      item,
    });
    this.finishMessage(state, 'completed');
    state.messageId = randomUUID();
  }

  private finishMessage(state: State, status: 'completed' | 'failed'): void {
    if (!state.turn || !state.messageText) return;
    this.emit(state, {
      type: 'item.completed',
      turnId: state.turn,
      item: {
        id: state.messageId,
        type: 'assistant_message',
        title: 'Assistant',
        status,
        text: state.messageText,
      },
    });
    state.messageText = '';
  }

  private complete(
    state: State,
    outcome: 'completed' | 'interrupted' | 'error',
    message?: string
  ): void {
    if (!state.turn) return;
    const turnId = state.turn;
    this.finishThought(state, outcome === 'completed' ? 'completed' : 'failed');
    this.finishMessage(state, outcome === 'completed' ? 'completed' : 'failed');
    for (const item of state.items.values())
      if (item.status === 'in_progress') {
        const dropped = state.steered
          ? `${this.hooks.label} dropped this call when a message was steered into the turn.`
          : undefined;
        if (outcome === 'completed' && !dropped) {
          outcome = 'error';
          message = `${this.hooks.label} ended the turn without confirming a pending tool result.`;
        }
        const note = dropped ?? message;
        this.emit(state, {
          type: 'item.completed',
          turnId,
          item: {
            ...item,
            status: 'failed',
            ...(note ? { text: [item.text, note].filter(Boolean).join('\n') } : {}),
          },
        });
      }
    this.cancelPending(state);
    state.turn = null;
    for (const ended of state.turnEnded.splice(0)) ended();
    const usage = state.usage;
    state.usage = [];
    this.emit(state, {
      type: 'turn.completed',
      turnId,
      outcome,
      ...(message ? { message } : {}),
      usage,
    });
    if (!state.turn)
      this.emit(state, {
        type: 'session.state.changed',
        status: state.stopping ? 'stopped' : outcome === 'error' ? 'error' : 'ready',
      });
    this.drain(state);
  }

  private cancelPending(state: State): void {
    for (const [requestId, pending] of state.questions) {
      pending.settle(ACP_CANCELLED);
      this.emit(state, { type: 'user-input.resolved', requestId });
    }
    state.questions.clear();
    for (const [requestId, pending] of state.decisions) {
      pending.settle(ACP_CANCELLED);
      this.emit(state, { type: 'request.resolved', requestId, decision: 'cancel' });
    }
    state.decisions.clear();
  }

  async stopSession(id: string): Promise<void> {
    const state = this.sessions.get(id);
    if (!state) return;
    state.stopping = true;
    if (state.turn) {
      await this.interruptTurn(id);
      const waitMs = this.hooks.stopWaitsForCancelMs;
      if (waitMs) await this.turnEnds(state, waitMs);
    }
    await state.client.dispose();
    this.exited(id, 'Session stopped');
    await this.tidy(state);
  }
  /** Resolves when `state`'s running turn ends, or after `ms`, whichever is first. */
  private turnEnds(state: State, ms: number): Promise<void> {
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, ms);
      timer.unref();
      state.turnEnded.push(() => {
        clearTimeout(timer);
        resolve();
      });
    });
  }
  async stopAll(): Promise<void> {
    await Promise.all([...this.sessions.keys()].map((id) => this.stopSession(id)));
  }
  private exited(id: string, reason: string): void {
    const state = this.sessions.get(id);
    if (!state) return;
    const stopping = state.stopping;
    state.stopping = true;
    this.complete(state, stopping ? 'interrupted' : 'error', reason);
    this.cancelPending(state);
    for (const input of state.queue.splice(0))
      this.emit(state, {
        type: 'turn.completed',
        turnId: input.turnId,
        outcome: 'error',
        message: reason,
        usage: [],
      });
    this.sessions.delete(id);
    void this.tidy(state);
    this.emit(state, { type: 'session.state.changed', status: 'stopped' });
    this.emit(state, { type: 'session.exited', reason });
  }
  /**
   * Removes what `launch` prepared, once; every caller waits for the same
   * removal. A failure is only logged: the session is already gone.
   */
  private tidy(state: State): Promise<void> {
    state.tidied ??= (async () => {
      try {
        await state.cleanup?.();
      } catch (error) {
        this.logger.warn(`${this.hooks.label} could not remove what it prepared for a session.`, {
          sessionId: state.id,
          error: String(error),
        });
      }
    })();
    return state.tidied;
  }
  private require(id: string): State {
    const state = this.sessions.get(id);
    if (!state || !state.client.isAlive)
      throw new ProviderSessionError(this.provider, id, 'Session is not running');
    return state;
  }
  private emit(state: State, event: Emittable): void {
    const full = {
      ...event,
      eventId: randomUUID(),
      provider: this.provider,
      sessionId: state.id,
      createdAt: new Date().toISOString(),
    } as ProviderRuntimeEvent;
    for (const listener of this.listeners) {
      try {
        listener(full);
      } catch (cause) {
        this.logger.error(`${this.hooks.label} event listener failed`, { error: String(cause) });
      }
    }
  }
}

export function createAcpAdapter(hooks: AcpProviderHooks, options: AcpAdapterOptions): AcpAdapter {
  return new AcpAdapter(hooks, options);
}

/** What one tool call has named so far: its kinds, its locations, and every string in its input. */
interface NamedByToolCall {
  kinds: Set<string | undefined>;
  locations: Set<string>;
  inputStrings: Set<string>;
}

/** `before`, plus what `call` names. Nothing a call named is ever forgotten. */
function namedBy(
  call: AcpToolCall,
  kind: string | undefined,
  before: NamedByToolCall | undefined
): NamedByToolCall {
  const named: NamedByToolCall = {
    kinds: new Set(before?.kinds),
    locations: new Set(before?.locations),
    inputStrings: new Set(before?.inputStrings),
  };
  named.kinds.add(kind);
  for (const location of call.locations ?? [])
    named.locations.add(typeof location?.path === 'string' ? location.path : '');
  const visit = (value: unknown): void => {
    if (typeof value === 'string') named.inputStrings.add(value);
    else if (Array.isArray(value)) value.forEach(visit);
    else if (value && typeof value === 'object') Object.values(value).forEach(visit);
  };
  visit(call.rawInput);
  return named;
}

/**
 * Whether a read the agent asks about touches nothing but files in the
 * session's skills folder, which Switch wrote for it to read. Everything the
 * call has named, in its announcement, its updates and the request, counts:
 * it has only ever been a read (or said no kind), it named at least one
 * location, and every location and every string anywhere in its input is an
 * absolute path whose real location is inside the folder (`pathScope`, which
 * counts a file with more than one hard link as outside). Anything else,
 * whatever the string is, asks. A call on an MCP server is never one of
 * these: a connector's tools ask whatever they read.
 */
function readsOnlySkills(skillsDir: string | null, named: NamedByToolCall): boolean {
  if (skillsDir === null || named.locations.size === 0) return false;
  if ([...named.kinds].some((kind) => kind !== undefined && kind !== 'read')) return false;
  return [...named.locations, ...named.inputStrings].every(
    (path) => isAbsolute(path) && pathScope(path, { cwd: skillsDir, env: {} }).scope === 'workspace'
  );
}

/**
 * What a failed prompt said, for the room: the agent's own words, without the
 * class name `String()` puts in front. ACP agents built on the SDK answer an
 * error thrown in their handler with "Internal error" and the real message in
 * `data.details`, which is then all that is worth saying.
 */
/** `stderr` without the lines `noise` matches. */
export function withoutNoise(stderr: string, noise: RegExp | undefined): string {
  if (!noise) return stderr;
  return stderr
    .split('\n')
    .filter((line) => !noise.test(line))
    .join('\n')
    .trim();
}

export function promptErrorText(error: unknown): string {
  if (!(error instanceof JsonRpcError))
    return error instanceof Error ? error.message : String(error);
  const data = error.data;
  const details =
    typeof data === 'object' && data !== null && 'details' in data && data.details != null
      ? String(data.details).trim()
      : '';
  if (!details) return error.message;
  return error.message === 'Internal error' ? details : `${error.message}: ${details}`;
}
