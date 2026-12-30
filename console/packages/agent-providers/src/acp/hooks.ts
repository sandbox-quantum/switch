import type { ModelChoice } from '@switch-console/shared/session-v1';
import type { McpServerSpec, ProviderCapabilities, RuntimeMode } from '../adapter';
import type {
  ApprovalDecision,
  ItemType,
  ProviderItem,
  RequestType,
  UserInputQuestion,
} from '../events';
import type { ProviderReadiness, SignInCheckInput } from '../readiness';
import type { JsonRpcError, ProviderLogger, StdioJsonRpcClient } from '../transport/stdio-json-rpc';
import type {
  AcpAgentCapabilities,
  AcpConfigOption,
  AcpInitializeResult,
  AcpPermissionRequest,
  AcpPromptCapabilities,
  AcpSessionModes,
  AcpSessionUpdate,
  AcpToolCall,
} from './protocol';

/** The process an ACP provider runs as. */
export interface AcpLaunch {
  command: string;
  args: string[];
  /** Complete environment for the process; not merged with anything. */
  env: Record<string, string>;
  /**
   * Looks at each line the process prints and returns a message to kill it
   * with, for output that means it can never answer (an interactive sign-in
   * prompt, say).
   */
  rejectOutputLine?: (line: string) => string | undefined;
  /** Removes what `launch` prepared for this process, once the process is gone. */
  cleanup?: () => Promise<void>;
}

export interface AcpLaunchInput {
  binaryPath: string;
  cwd: string;
  env: Record<string, string>;
  /**
   * The session's runtime mode, for an agent whose permission policy is set
   * when it starts rather than through `session/set_mode`. Absent when the
   * launch is for a sign-in check.
   */
  runtimeMode?: RuntimeMode;
  /**
   * The session's MCP servers; none for a sign-in check. Only a provider with
   * `mcpServersAtLaunch` uses them here: every other agent is given them in
   * `session/new`.
   */
  mcpServers?: Record<string, McpServerSpec>;
  /**
   * The session's Switch skills folder (`ProviderSessionStartInput.skillsDir`,
   * still a real path), for an agent with `nativeSkillsDir` to load. None for
   * a sign-in check.
   */
  skillsDir?: string;
  /**
   * The agent's advanced settings its provider applies as the session starts
   * (`ProviderSessionStartInput.settings`). None for a sign-in check.
   */
  settings?: Record<string, string>;
}

/**
 * One answered question: the option values chosen, already checked against
 * what was offered, and the text typed where the question takes it.
 */
export interface AcpSelectedAnswer {
  questionId: string;
  values: string[];
  custom?: string;
}

/**
 * What a provider's vendor extensions can do inside a running session. Every
 * call is a no-op answer (`cancelled`) when no turn is running or the turn was
 * interrupted, so an extension never has to check that itself.
 */
export interface AcpSessionContext {
  /** The running turn, or null when there is none or it was interrupted. */
  readonly turnId: string | null;
  /** The session's runtime mode. */
  readonly runtimeMode: RuntimeMode;
  /** Names of the MCP servers this session registered. */
  readonly mcpServerNames: ReadonlySet<string>;
  /**
   * Ask the user questions. Resolves with what `answer` returns for the
   * user's choices, or ACP's `cancelled` outcome when the turn ends first.
   */
  askQuestions(
    questions: UserInputQuestion[],
    answer: (selected: AcpSelectedAnswer[]) => unknown
  ): Promise<unknown>;
  /**
   * Ask the user for a decision. Resolves with the `response` of the option
   * chosen. `cancel` (and `decline`, when not offered) resolve with ACP's
   * `cancelled` outcome.
   */
  requestDecision(input: {
    requestType: RequestType;
    title: string;
    detail?: string;
    options: Array<{ decision: ApprovalDecision; label: string; response: unknown }>;
    /** The connector server whose tool this asks to run, if it is one. */
    connector?: string;
  }): Promise<unknown>;
  /** Add a finished item to the running turn's transcript. */
  completeItem(item: ProviderItem): void;
}

export interface AcpExtensionRegistrar {
  request(method: string, handler: (params: unknown) => Promise<unknown> | unknown): void;
  notification(method: string, handler: (params: unknown) => void): void;
}

/**
 * Everything that makes one ACP-speaking CLI different from another. The
 * generic adapter covers the protocol and picks behaviour from the agent's
 * advertised capabilities; these hooks cover the rest.
 */
export interface AcpProviderHooks {
  /** Provider id, as Switch stores it. */
  provider: string;
  /** How messages name the CLI: "Cursor CLI", "Antigravity". */
  label: string;
  /** Executable used when the caller names none. */
  defaultBinary: string;
  capabilities: ProviderCapabilities;
  /**
   * With `capabilities.steering`, whether the executable at `binaryPath`
   * steers: takes a `session/prompt` sent while another runs into the running
   * turn, rather than refusing or queueing it. ACP leaves a second prompt
   * undefined, so a provider claims steering only where its CLI documents it.
   * Omitted, every executable of a steering provider steers. A session that
   * cannot steer refuses each steer, and the host queues the message.
   *
   * The turn ends with the answer to its latest prompt, so a provider that
   * steers must answer each earlier prompt no later than the latest one (agy
   * answers it `end_turn` as soon as the later prompt arrives). One that
   * answered the steered prompt first would end the turn while an earlier
   * prompt was still running.
   */
  steersRunningTurn?(binaryPath: string): boolean;
  /**
   * Whether every session of the executable at `binaryPath`, run with `env`,
   * says which models it offers, so one that offers none cannot run the model
   * it was started with: the session then fails saying so, and
   * `explainFailure` can say why, instead of asking the agent for a model it
   * does not know.
   */
  listsItsModels?(binaryPath: string, env: Record<string, string>): boolean;
  /**
   * The model the launch's environment names (Cline's `CLINE_MODEL`, from a
   * model provider login), for an agent that starts on it only when it lists
   * it and otherwise on a default of its own. Where the session starts on
   * another model and lists none by this id, it is selected over ACP, which
   * the agent takes as given. A model chosen for the session comes first.
   */
  launchModel?(env: Record<string, string>): string | undefined;
  /**
   * The session's own id for `model`, a model chosen for the agent, where the
   * agent offers it under another id (Junie offers a Bedrock login's
   * `eu.anthropic.claude-opus-5-5` as `v1:20:proxy:<proxy>:claude-opus-5-5`).
   * Undefined keeps `model` as it is.
   */
  sessionModelId?(
    model: string,
    offered: readonly ModelChoice[],
    env: Record<string, string>
  ): string | undefined;
  /**
   * Lines of the agent's standard error that say nothing about why it failed
   * (Junie's banner, naming its pid and log file), left out of the message a
   * failed session start ends with.
   */
  stderrNoise?: RegExp;
  /** The command, arguments and environment to run the agent with. May prepare the host first. */
  launch(input: AcpLaunchInput): Promise<AcpLaunch> | AcpLaunch;
  /**
   * `launch` points the agent at the session's skills folder
   * (`AcpLaunchInput.skillsDir`), which it loads as skills of its own: the
   * context then lists none (`ProviderRuntime.nativeSkillsDir`).
   */
  nativeSkillsDir?: boolean;
  /**
   * Native delivery has been seen working live through Switch for this CLI.
   * Until it has, the context lists the skills as well
   * (`buildFallbackSkillsContext`), so a CLI that ignores the folder still
   * shows them.
   */
  nativeSkillsLiveChecked?: boolean;
  /**
   * Whether this session can have `nativeSkillsDir` after all, for a provider
   * whose way in can be unusable on a machine: an older CLI without the
   * option (`cliHasFlag`), Qwen Code's system defaults unreadable, a folder
   * path the CLI would misread. When it says no, the context lists the
   * skills instead, and `launch` is not given `skillsDir`.
   */
  nativeSkillsDirUsable?(
    env: Record<string, string>,
    binaryPath: string,
    skillsDir: string
  ): Promise<boolean>;
  /**
   * Folders under the session skills folder that the skills go in, for an
   * agent that finds them only at a fixed place inside a folder it is given
   * (Antigravity: `<folder>/.agents/skills`). `skillsDir` is then the
   * innermost one.
   */
  skillsDirLayout?: readonly string[];
  /**
   * The agent ignores the MCP servers a client sends in `session/new` and
   * reads its own configuration instead, so `launch` writes the session's
   * servers there. `session/new` is then sent an empty list, and the
   * MCP-over-HTTP check is skipped: the agent's own MCP client connects.
   */
  mcpServersAtLaunch?: boolean;
  /**
   * The agent's `outputTokens` leaves out its `thoughtTokens`, so a turn's
   * output is the two added. Otherwise `outputTokens` is taken to include them.
   */
  thoughtTokensSeparate?: boolean;
  /**
   * The selection `model` amounts to in the session, where the agent offers
   * it another way: agy lists `gemini-4-neon-high` but selects it as the model
   * `gemini-4-neon` at the reasoning effort `high`. The options it returns are
   * keyed as a selection's own are, which win over them. Undefined keeps
   * `model` as it is.
   */
  modelSelection?(
    model: string,
    offered: readonly ModelChoice[],
    env: Record<string, string>
  ): { id: string; options: Record<string, string> } | undefined;
  /**
   * Model option keys the session's config options go by another id for, each
   * mapped to that id: a key saved by an earlier release of the CLI, or the
   * name Switch has for a setting (agy's reasoning effort is its
   * `thought_level` option).
   */
  modelOptionAliases?: Record<string, string>;
  /**
   * The advanced settings (`ProviderSessionStartInput.settings`) that are
   * model options: each is applied as the session starts, as an option of
   * whichever model it runs, unless the model chosen for it names that option
   * itself.
   */
  modelOptionSettings?: readonly string[];
  /** The command a person runs on the execution machine to sign the CLI in. */
  loginCommand: string;
  /**
   * The sign-in command for the executable at `binaryPath`, where it is not
   * `loginCommand` for every one (an older runtime of the same provider, say).
   */
  loginCommandFor?(binaryPath: string): string;
  /**
   * A sign-in that works with no terminal: it prints a page and a one-time
   * code to type there, waits, and exits once the person signed in (a device
   * flow). Console runs it in place of `loginCommand`, whose terminal app
   * cannot run without one, and shows the page and the code
   * (`provider-login.ts`). Omit it where `loginCommand` already does that.
   */
  deviceLoginCommand?: string;
  /** `deviceLoginCommand` for the executable at `binaryPath`, where it depends on which one it is. */
  deviceLoginCommandFor?(binaryPath: string): string | undefined;
  /**
   * `loginCommand` is a terminal app (a wizard, an account screen) that
   * cannot run without a terminal, so Console does not run it: it offers
   * the provider's device flow, or a key it gives this computer, and says
   * to run the command in a terminal.
   */
  terminalLogin?: boolean;
  /**
   * Environment variables the CLI reads (an API key, an endpoint) that a
   * session host should pass through from the machine's environment. The
   * common vendor keys are already passed through for every provider.
   */
  inheritEnv?: readonly string[];
  /**
   * What turns the CLI's own updating off, set on every session the host
   * starts (the runtime's `selfUpdateOffEnv`). Omit for a CLI that never
   * updates itself.
   */
  selfUpdateOffEnv?: Readonly<Record<string, string>>;
  /**
   * Where the CLI keeps what one agent must not share with another on the
   * same machine (Qwen Code's saved memory), as variables naming folders
   * under the agent's own state root (the runtime's `agentEnvironment`).
   */
  agentEnvironment?(agentStateRoot: string): Record<string, string>;
  /** The platforms the agent cannot run on, each with the reason a person is told. */
  unsupportedPlatforms?: Partial<Record<NodeJS.Platform, string>>;
  /**
   * Whether the CLI is signed in, answered without signing it in: a check
   * must never be what changes its answer. `handshake` runs the agent and
   * returns its `initialize` answer. Without this hook the check runs the
   * handshake and reports the sign-in as unknown. `request` asks the same
   * process something more after the handshake.
   */
  checkSignIn?(input: AcpSignInInput): Promise<ProviderReadiness>;
  /**
   * One small real request with the login `checkSignIn` found, for a CLI
   * whose check cannot tell whether it works (`ProviderRuntime.verifySignIn`).
   * Run only when a login is given or rechecked.
   */
  verifySignIn?(input: SignInCheckInput): Promise<ProviderReadiness | null>;
  /**
   * `authenticate` method sent after `initialize` when a session starts with
   * this environment, which may open a browser; undefined sends none (the
   * session environment already signs it in, say). Omit for an agent that
   * never needs a sign-in call. `binaryPath` is the executable the session runs;
   * `offered` is the method ids its `initialize` answer lists.
   */
  authMethodId?(
    env: Record<string, string>,
    binaryPath: string,
    offered?: readonly string[]
  ): string | undefined;
  /**
   * Whether the agent is signed in already, asked after `initialize` and
   * before `authenticate` is sent for `authMethodId`; true sends none. For an
   * agent that keeps the method it is sent, where `authenticate` would move a
   * signed-in CLI onto another method for good. Absent always sends it.
   */
  alreadySignedIn?(input: AcpSignedInQuery): Promise<boolean>;
  /**
   * Prompt content the agent accepts whether or not it advertises it. What it
   * advertises in `initialize` is always honoured as well.
   */
  promptCapabilities?: AcpPromptCapabilities;
  /**
   * MCP transports the agent accepts whether or not it advertises them. What
   * it advertises in `initialize` is always honoured as well.
   */
  mcpCapabilities?: AcpAgentCapabilities['mcpCapabilities'];
  /**
   * The ACP mode to put a new session in for Switch's runtime mode, given the
   * modes the session advertised. Omit, or return undefined, to leave the
   * agent's default.
   */
  sessionMode?(runtimeMode: RuntimeMode, modes: AcpSessionModes | undefined): string | undefined;
  /**
   * Session config options to set for Switch's runtime mode, for an agent
   * whose permission level is a config option rather than a mode (Junie's
   * brave mode). Given the options the new session offers; each value must be
   * one its option offers, or the session does not start.
   */
  sessionConfigOptions?(
    runtimeMode: RuntimeMode,
    options: AcpConfigOption[]
  ): Record<string, string>;
  /**
   * Permission option kinds that outlive the session on this agent (Junie's
   * `allow_always` writes its allowlist for every later run). Never offered.
   */
  persistentPermissionKinds?: readonly string[];
  /**
   * The vendor request that adds a message to the running turn rather than
   * queueing it behind (OpenCode's `_session/steering`), sent with the
   * session id and the message's prompt content. The agent answers
   * `{ outcome: 'injected' }` when the turn took it and
   * `{ outcome: 'promptRequired' }` when no turn was running, in which case
   * the message is sent as a turn of its own. Omit for an agent that has no
   * such request: with `capabilities.steering` it is steered with another
   * `session/prompt` (see {@link AcpProviderHooks.steersRunningTurn}), and
   * without, it cannot be steered.
   */
  steerMethod?: string;
  /**
   * How the agent compacts its conversation, for one that can: the prompt
   * that asks it to (OpenCode's `/compact`), and how a session update reports
   * a compaction's progress. A compaction the agent runs on its own inside a
   * turn is reported the same way and shows in that turn. Omit for an agent
   * Switch cannot compact.
   */
  compaction?: {
    prompt: string;
    progress(update: AcpSessionUpdate): AcpCompactionProgress | undefined;
  };
  /**
   * Native session ids are stored with this prefix, telling them apart from
   * ids an earlier, non-ACP runtime of the same provider stored. A resume id
   * without it starts a fresh conversation with `legacyMessage`.
   */
  nativeSessionIdPrefix?: { prefix: string; legacyMessage: string };
  /**
   * Whether the agent's answer to resuming a conversation says it has no such
   * conversation, so a fresh one can be offered instead of failing the start.
   */
  conversationMissing?(error: JsonRpcError): boolean;
  /**
   * What a person can do about a failure the agent reported, where its own
   * words name a cause Switch knows (an organization's policy, say): added
   * on a line of its own to the message a failed turn or session start ends
   * with, which the room shows. `env` is the environment the session's agent
   * runs with. Undefined leaves the message as it is.
   */
  explainFailure?(message: string, env: Record<string, string>): string | undefined;
  /**
   * The failure a turn's closing reply reports, for an agent that answers a
   * failed prompt with the error written into its reply and a normal end of
   * turn (Cursor). The turn then fails with what this returns, so the room is
   * told why. Undefined is an ordinary reply.
   */
  failedReply?(reply: string): string | undefined;
  /**
   * How long stopping a session waits, after cancelling its running turn, for
   * the turn to end before the process is stopped. For an agent whose turns
   * run in a daemon that outlives the process (Hermes' gateway), where the
   * cancel is lost, and the turn runs on, if the process stops first.
   */
  stopWaitsForCancelMs?: number;
  /**
   * The MCP server a tool call belongs to, when the agent says so. `servers`
   * names the session's registered servers. A permission request is asked
   * about with its own call first, then with the latest announcement or
   * update of that call this answered for, and the request's call is
   * `request` both times: an agent may name the server only across the two.
   */
  mcpServerOf?(
    toolCall: AcpToolCall,
    servers: ReadonlySet<string>,
    request?: AcpToolCall
  ): string | undefined;
  /** Vendor item typing, consulted before the protocol's own `kind`. */
  itemType?(toolCall: AcpToolCall): ItemType | undefined;
  /**
   * A title for a tool call whose own title is only the tool's name (DeepSeek
   * Harness): the command it runs, the file it writes. Undefined keeps the
   * agent's title.
   */
  toolTitle?(toolCall: AcpToolCall): string | undefined;
  /**
   * What a tool call's update shows, given the text of its `content`, for an
   * agent whose `rawOutput` is a record of its own rather than words to show
   * (Qwen's shell result, or the whole file it wrote). Undefined shows the
   * content followed by the raw output as JSON.
   */
  toolResultText?(toolCall: AcpToolCall, content: string): string | undefined;
  /**
   * The ACP `kind` of a tool call, for an agent that doesn't label its tools
   * (Cline marks every one `other`). Consulted before the call's own `kind`;
   * it decides which approval a call needs and the card it shows as.
   */
  toolKind?(toolCall: AcpToolCall): string | undefined;
  /**
   * A permission request the vendor uses for something else (a question, say).
   * Return undefined to let the adapter treat it as a permission request.
   */
  permission?(
    context: AcpSessionContext,
    request: AcpPermissionRequest
  ): Promise<unknown> | undefined;
  /**
   * Client capabilities announced in `initialize` beyond the protocol's own,
   * for requests the provider's `extensions` answer (`elicitation`, say).
   */
  clientCapabilities?: Record<string, unknown>;
  /** Register vendor-specific requests and notifications for a session. */
  extensions?(context: AcpSessionContext, on: AcpExtensionRegistrar): void;
}

export type AcpCompactionProgress =
  | { status: 'started' }
  | { status: 'completed' }
  | { status: 'failed'; message: string };

export interface AcpSignedInQuery {
  binaryPath: string;
  env: Record<string, string>;
  /** A request to the agent the session started. */
  request<T>(method: string, params: unknown): Promise<T>;
}

/** The agent's connection, for a sign-in check that must ask it more than `initialize`. */
export type AcpConnection = Pick<StdioJsonRpcClient, 'request' | 'onNotification'>;

export interface AcpSignInInput extends SignInCheckInput {
  handshake(): Promise<AcpInitializeResult>;
  /** A request to the process `handshake` started; fails when it has not run. */
  request<T>(method: string, params: unknown): Promise<T>;
  /** The connection `handshake` opened; throws before it has. */
  connection(): AcpConnection;
}

export interface AcpAdapterOptions {
  binaryPath?: string;
  logger?: ProviderLogger;
}
