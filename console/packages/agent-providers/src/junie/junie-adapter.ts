import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { ModelChoice } from '@switch-console/shared/session-v1';
import { checkAcpSignIn, createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpConnection, AcpProviderHooks } from '../acp/hooks';
import {
  modelConfigOption,
  type AcpConfigOption,
  type AcpSessionResult,
  type AcpSessionUpdate,
  type AcpToolCall,
} from '../acp/protocol';
import type { RuntimeMode } from '../adapter';
import { cliHasFlag } from '../cli-flag';
import { execProvider } from '../provider-process';
import {
  commandOutputs,
  lastLine,
  loginWontHelp,
  readiness,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';
import { JsonRpcError } from '../transport/stdio-json-rpc';
import { junieBedrockModels, junieOnGateway, prepareJunieGatewayHome } from './gateway-profile';
import { JUNIE_SERVICE_ACCOUNT_VARIABLES } from './service-account';

/**
 * Junie has no sign-in subcommand: the CLI's own Account screen signs it in,
 * which is also what its ACP `junie-cli` auth method tells a client to run.
 */
export const JUNIE_LOGIN = 'junie';
export const JUNIE_SIGN_IN =
  'Sign in to Junie on this device: run junie and choose Continue with JetBrains account or Use a Junie API key on its Account screen, or set JUNIE_API_KEY, or a JetBrains service account in JUNIE_SERVICE_ACCOUNT_ID and JUNIE_SERVICE_ACCOUNT_SECRET, in the environment the session host runs with.';

/**
 * Junie's headless sign-in with a JetBrains Console service account that has
 * AI access (its docs' "Environment variables"): both variables, and
 * optionally JUNIE_WORKSPACE_ID for a workspace other than the account's
 * default. Junie reads them itself; neither is checked before the first turn.
 */
export function junieServiceAccount(
  env: Record<string, string>
): 'complete' | 'incomplete' | undefined {
  const id = Boolean(env[JUNIE_SERVICE_ACCOUNT_VARIABLES.id]?.trim());
  const secret = Boolean(env[JUNIE_SERVICE_ACCOUNT_VARIABLES.secret]?.trim());
  if (id && secret) return 'complete';
  return id || secret ? 'incomplete' : undefined;
}
/** A signed-in account that JetBrains AI authorises no model for: no Junie licence, trial or key. */
export const JUNIE_NO_MODELS =
  'Junie is signed in but offers no model, so every turn would be refused: the JetBrains account has no Junie licence or trial, and no Junie API key or provider key is configured. On the execution machine run junie and add a Junie API key on its Account screen, start a Junie subscription or trial, or set a JUNIE_<PROVIDER>_API_KEY for your own provider.';

/** The notification Junie publishes for each session, saying which account it runs under. */
export const JUNIE_AUTH_STATUS = '_auth/status_update';

export interface JunieAuthStatus {
  /** `account` (JetBrains account), `api_key`, `gateway` or `none`. */
  kind: string;
  label?: string;
  detail?: string;
  account?: { email?: string; organization?: string };
}

/** A model provider of one's own, which needs no Junie account or licence. */
const OWN_PROVIDER_ENV = [
  'JUNIE_ANTHROPIC_API_KEY',
  'JUNIE_OPENAI_API_KEY',
  'JUNIE_GOOGLE_API_KEY',
  'JUNIE_GROK_API_KEY',
  'JUNIE_META_API_KEY',
  'JUNIE_OPENROUTER_API_KEY',
  'JUNIE_LITELLM_URL',
] as const;

/** The first variable in `env` that gives Junie a model provider of its own. */
export function junieOwnProvider(env: Record<string, string>): string | undefined {
  return OWN_PROVIDER_ENV.find((name) => env[name]?.trim());
}

/**
 * `env` with JUNIE_HOME naming `.junie` in the home the session was given.
 * Junie keeps its state there (its sign-in, its allowlist, its sessions and
 * logs), and without JUNIE_HOME it takes the home the system's user database
 * names, not $HOME: an agent run as a user of its own, or a controller started
 * with a home of its own, would otherwise read and write the machine user's
 * `~/.junie`. Where $HOME is that home (Console on the person's own computer)
 * nothing changes. A JUNIE_HOME already set is kept; on Windows, where Junie's
 * home is the profile, and without a HOME, `env` is returned as it is.
 */
export function withJunieHome(
  env: Record<string, string>,
  platform: NodeJS.Platform
): Record<string, string> {
  if (platform === 'win32' || env.JUNIE_HOME?.trim() || !env.HOME?.trim()) return env;
  return { ...env, JUNIE_HOME: join(env.HOME, '.junie') };
}

const AUTH_STATUS_TIMEOUT_MS = 10_000;
const MODEL_WAIT_MS = 8_000;

/** What an empty session says about the account and the models Junie offers it. */
export interface JunieSessionReport {
  /** The settled auth status, a `none` that never settled, or null when none was published. */
  status: JunieAuthStatus | null;
  /** Whether the session offered a model, in `session/new` or a later config update. */
  modelsOffered: boolean;
}

/** What Console is told from an empty session's report. */
export function junieReadiness(report: JunieSessionReport): ProviderReadiness {
  if (!report.status)
    return readiness(
      'unknown',
      `Junie started but did not report whether it is signed in. If its sessions fail, run ${JUNIE_LOGIN} on this device to sign in.`
    );
  const signIn = readinessFromAuthStatus(report.status);
  // JetBrains AI authorises no model for an account without a Junie licence;
  // Junie still reports the account, and refuses every prompt.
  return signIn.status === 'authenticated' && !report.modelsOffered
    ? loginWontHelp(readiness('unconfigured', JUNIE_NO_MODELS))
    : signIn;
}

/** The sign-in Junie's auth status for a session reports. */
export function readinessFromAuthStatus(status: JunieAuthStatus): ProviderReadiness {
  switch (status.kind) {
    case 'none':
      return readiness('unauthenticated', JUNIE_SIGN_IN);
    case 'account':
      return readiness(
        'authenticated',
        `Signed in to Junie with a JetBrains account${status.account?.email ? ` (${status.account.email})` : ''}.`
      );
    case 'api_key':
      return readiness(
        'authenticated',
        `Signed in to Junie with an API key${status.label ? ` (${status.label})` : ''}.`
      );
    case 'gateway':
      return readiness('authenticated', 'Junie runs through a configured model gateway.');
    default:
      return readiness(
        'unknown',
        `Junie reports a sign-in of kind '${status.kind}' this build does not know. If its sessions fail, run ${JUNIE_LOGIN} on this device to sign in.`
      );
  }
}

interface SessionSignals {
  status?: JunieAuthStatus;
  models: boolean;
}

function offersModel(result: AcpSessionResult | { configOptions?: AcpConfigOption[] }): boolean {
  return (
    modelConfigOption(result.configOptions ?? []) !== undefined ||
    ('models' in result && (result.models?.availableModels?.length ?? 0) > 0)
  );
}

/**
 * Which account an empty session in `cwd` runs under and whether it offers a
 * model, from the `_auth/status_update` and config updates Junie publishes for
 * every session. Nothing is prompted and `authenticate` is never sent, so no
 * browser opens. Junie's first status is `none` ("Not ready") while its
 * account settles, so a `none` is only final when nothing better follows
 * within `statusWaitMs`; a settled account is then given `modelWaitMs` to
 * offer a model.
 */
export async function junieSessionReport(
  connection: AcpConnection,
  cwd: string,
  statusWaitMs = AUTH_STATUS_TIMEOUT_MS,
  modelWaitMs = MODEL_WAIT_MS
): Promise<JunieSessionReport> {
  const sessions = new Map<string, SessionSignals>();
  const signals = (id: string) => {
    const existing = sessions.get(id);
    if (existing) return existing;
    const created: SessionSignals = { models: false };
    sessions.set(id, created);
    return created;
  };
  const probe: { sessionId?: string } = {};
  let settleStatus: ((status: JunieAuthStatus) => void) | undefined;
  let settleModels: (() => void) | undefined;
  connection.onNotification(JUNIE_AUTH_STATUS, (params) => {
    const update = params as { sessionId?: unknown; authStatus?: JunieAuthStatus } | undefined;
    if (typeof update?.sessionId !== 'string' || !update.authStatus?.kind) return;
    signals(update.sessionId).status = update.authStatus;
    if (update.sessionId === probe.sessionId && update.authStatus.kind !== 'none')
      settleStatus?.(update.authStatus);
  });
  connection.onNotification('session/update', (params) => {
    const payload = params as { sessionId?: unknown; update?: AcpSessionUpdate } | undefined;
    if (typeof payload?.sessionId !== 'string' || !payload.update) return;
    if (payload.update.sessionUpdate !== 'config_option_update' || !offersModel(payload.update))
      return;
    signals(payload.sessionId).models = true;
    if (payload.sessionId === probe.sessionId) settleModels?.();
  });
  const session = await connection.request<AcpSessionResult>('session/new', {
    cwd,
    mcpServers: [],
  });
  probe.sessionId = session.sessionId;
  if (!probe.sessionId) return { status: null, modelsOffered: false };
  const own = signals(probe.sessionId);
  if (offersModel(session)) own.models = true;
  const wait = <T>(ms: number, arm: (settle: () => void) => void, value: () => T): Promise<T> =>
    new Promise<T>((resolve) => {
      const timer = setTimeout(() => resolve(value()), ms);
      timer.unref();
      arm(() => {
        clearTimeout(timer);
        resolve(value());
      });
    });
  const status =
    own.status && own.status.kind !== 'none'
      ? own.status
      : await wait(
          statusWaitMs,
          (settle) => {
            settleStatus = () => settle();
          },
          () => own.status ?? null
        );
  if (status && status.kind !== 'none' && !own.models)
    await wait(
      modelWaitMs,
      (settle) => {
        settleModels = settle;
      },
      () => undefined
    );
  return { status, modelsOffered: own.models };
}

const JUNIE_TEST_PROMPT = 'Reply with the word OK and nothing else.';
const JUNIE_TEST_PROMPT_TIMEOUT_MS = 60_000;
/** What Junie says when it refuses a key or has no sign-in it can use. */
const REFUSED =
  /Cannot find authorization|failed to parse token|NO_?LICENSE|\b401\b|Unauthori[sz]ed|invalid (x-)?(api[ -]?)?(key|token)/i;

/**
 * Reads what `junie --output-format json --task …` printed: one JSON object,
 * naming the session it ran in, with `errors` when the task could not run
 * (Junie exits 0 even then). A refused key or missing sign-in is a sign-out;
 * any other error is not.
 */
export function parseJunieTaskReply(
  stdout: string,
  stderr: string,
  key: 'junie' | 'service-account' | 'model-provider'
): ProviderReadiness {
  const start = stdout.search(/^\{/m);
  let result: { sessionId?: unknown; errors?: unknown };
  try {
    result = JSON.parse(start < 0 ? '' : stdout.slice(start)) as typeof result;
  } catch {
    const said = lastLine(stderr) || lastLine(stdout);
    return readiness(
      'unknown',
      `Junie did not answer the test prompt as this check expects${said ? ` ("${said.slice(0, 200)}")` : ''}. It may be a version this check does not know.`
    );
  }
  const errors = Array.isArray(result.errors) ? result.errors.map(String) : [];
  if (errors.length === 0 && typeof result.sessionId === 'string')
    return readiness('authenticated', 'Signed in, and answered a test prompt.');
  const refused = errors.find((error) => REFUSED.test(error));
  if (refused)
    return readiness(
      'unauthenticated',
      key === 'junie'
        ? `Junie didn't accept the API key it was given (${refused.slice(0, 200)}). Give it a valid Junie API key.`
        : key === 'service-account'
          ? `Junie didn't accept the JetBrains service account it was given (${refused.slice(0, 200)}). Check JUNIE_SERVICE_ACCOUNT_ID and JUNIE_SERVICE_ACCOUNT_SECRET, and that the account has AI access.`
          : `Junie's model provider didn't accept the key it was given (${refused.slice(0, 200)}). Give it a valid key for that model provider.`
    );
  if (errors.length === 0)
    return readiness(
      'unknown',
      'Junie did not answer the test prompt as this check expects. It may be a version this check does not know.'
    );
  return readiness(
    'unknown',
    `Junie could not answer a test prompt ("${errors.join('; ').slice(0, 200)}").`
  );
}

/**
 * The model a session runs on when its current model is a model provider's
 * of one's own (`v1:14:byok:anthropic:claude-sonnet-5` is `claude-sonnet-5`),
 * the id `JUNIE_MODEL` takes; undefined for any other.
 */
export function junieByokModel(options: AcpConfigOption[]): string | undefined {
  const current = modelConfigOption(options)?.currentValue;
  return typeof current === 'string' ? /:byok:[^:]+:(.+)$/.exec(current)?.[1] : undefined;
}

/** The model Junie's ACP mode picks for an empty session in `input.cwd`, if a provider's own. */
async function junieSessionModel(input: SignInCheckInput): Promise<string | undefined> {
  let model: string | undefined;
  await checkAcpSignIn(
    {
      ...junieAcp,
      checkSignIn: async ({ cwd, handshake, connection }) => {
        await handshake();
        const session = await connection().request<AcpSessionResult>('session/new', {
          cwd,
          mcpServers: [],
        });
        model = junieByokModel(session.configOptions ?? []);
        return readiness('unknown', 'Junie was asked which model a session would run on.');
      },
    },
    input
  );
  return model;
}

/**
 * Sends Junie one short task with the key in the environment (JUNIE_API_KEY,
 * a JetBrains service account's, or a model provider's own), in an empty folder of its own, and reads
 * whether it answered: Junie takes a key as given until a model call, and
 * `list-models` lists the same catalogue for any key. A JetBrains account
 * needs no prompt: its check already asks Junie which account it runs under
 * and whether it offers a model. It costs a request, so it is for a login
 * given or rechecked, never a periodic check.
 */
export async function verifyJunieSignIn(
  input: SignInCheckInput
): Promise<ProviderReadiness | null> {
  const serviceAccount =
    !input.env.JUNIE_API_KEY?.trim() && junieServiceAccount(input.env) === 'complete';
  const ownProvider =
    !input.env.JUNIE_API_KEY?.trim() && !serviceAccount && junieOwnProvider(input.env);
  if (!input.env.JUNIE_API_KEY?.trim() && !serviceAccount && !ownProvider) return null;
  const dir = await mkdtemp(join(tmpdir(), 'junie-test-prompt-'));
  try {
    // A task, unlike a session, picks no model for a provider key of one's
    // own and answers "Cannot find authorization" (Junie 26.12.1), so with no
    // JUNIE_MODEL it is given the model a session would run on.
    const model =
      ownProvider && !input.env.JUNIE_MODEL?.trim()
        ? await junieSessionModel({ ...input, cwd: dir })
        : undefined;
    let stdout: string;
    let stderr: string;
    try {
      ({ stdout, stderr } = await execProvider(
        input.binaryPath,
        [
          '--skip-update-check',
          '--output-format',
          'json',
          '--project',
          dir,
          '--task',
          JUNIE_TEST_PROMPT,
        ],
        {
          cwd: dir,
          env: withJunieHome(
            {
              ...input.env,
              JUNIE_SKIP_UPDATE_CHECK: '1',
              ...(model ? { JUNIE_MODEL: model } : {}),
            },
            process.platform
          ),
          timeout: JUNIE_TEST_PROMPT_TIMEOUT_MS,
          maxBuffer: 4 * 1024 * 1024,
        }
      ));
    } catch (error) {
      ({ stdout, stderr } = commandOutputs(error));
    }
    return parseJunieTaskReply(
      stdout,
      stderr,
      ownProvider ? 'model-provider' : serviceAccount ? 'service-account' : 'junie'
    );
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

/**
 * Junie marks an MCP tool call with `_meta.is_mcp_tool_call` and titles it,
 * and the permission request for it, `<server>/<tool>` (`echo/switch_echo`);
 * its allowlist writes the same name as `<server>:<tool>`. The server is what
 * precedes the first slash or colon.
 */
export function junieMcpServer(toolCall: AcpToolCall): string | undefined {
  if (toolCall._meta?.is_mcp_tool_call !== true) return undefined;
  return /^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)[/:][A-Za-z0-9_]/.exec(toolCall.title ?? '')?.[1];
}

/**
 * A delegated run arrives as a `think` tool call titled "Subagent <name>"
 * (Junie's legacy subagent pipeline, which carries no marker); a newer one may
 * mark it in `_meta` instead.
 */
export function junieSubagent(toolCall: AcpToolCall): boolean {
  const meta = toolCall._meta as
    | { junie?: { subagent?: unknown }; claudeCode?: { subagent?: unknown } }
    | undefined;
  return (
    meta?.junie?.subagent === true ||
    meta?.claudeCode?.subagent === true ||
    /^subagent\b/i.test(toolCall.title ?? '')
  );
}

/**
 * The brave-mode choice for a runtime mode: Safe (`off`) asks before every
 * sensitive action, Auto (`brave-auto`) runs the commands Junie's safety check
 * clears and asks for the rest, Brave (`on`) runs everything. Matched on the
 * value Junie offers, then on its label.
 */
const BRAVE_MODE: Record<RuntimeMode, { values: readonly string[]; label: RegExp }> = {
  'approval-required': { values: ['off'], label: /^(safe|off)$/i },
  // The adapter allows edits itself, and Junie only asks about edits outside the project.
  'auto-accept-edits': { values: ['off'], label: /^(safe|off)$/i },
  auto: { values: ['brave-auto', 'auto'], label: /^auto$/i },
  'full-access': { values: ['on', 'brave'], label: /^(brave|on)$/i },
};

/** The `brave_mode` value to set for `runtimeMode`, from the choices the session offers. */
export function junieBraveMode(runtimeMode: RuntimeMode, options: AcpConfigOption[]): string {
  const option = options.find((candidate) => candidate.id === 'brave_mode');
  if (!option)
    throw new Error(
      `Junie offers no brave_mode session option, so its permission level for ${runtimeMode} cannot be set.`
    );
  const choices = (option.options ?? []).flatMap((choice) =>
    'value' in choice ? [choice] : choice.options
  );
  const wanted = BRAVE_MODE[runtimeMode];
  const choice =
    choices.find((candidate) => wanted.values.includes(candidate.value)) ??
    choices.find((candidate) => wanted.label.test(candidate.name));
  if (!choice)
    throw new Error(
      `Junie offers no brave mode for ${runtimeMode}; it offers ${choices.map((candidate) => `${candidate.value} (${candidate.name})`).join(', ')}.`
    );
  return choice.value;
}

/** Junie's banner on standard error, naming its pid and log file. */
const JUNIE_BANNER = /^Junie \S+ \([^)]*\) \(pid=\d+\): log file: /;

/**
 * Junie's own id for a model of the Amazon Bedrock login it runs on: it
 * offers the proxy's `eu.anthropic.claude-opus-5-5` as
 * `v1:20:proxy:<proxy>:claude-opus-5-5`. Undefined for any other model.
 */
export function junieSessionModelId(
  model: string,
  offered: readonly ModelChoice[],
  env: Record<string, string>
): string | undefined {
  if (!junieBedrockModels(env)?.includes(model)) return undefined;
  const bare = model.replace(/^(?:[a-z]+\.)?anthropic\./, '');
  return offered.find((choice) => choice.id.includes(':proxy:') && choice.id.endsWith(`:${bare}`))
    ?.id;
}

/**
 * Why Junie refused the agent's model on an Amazon Bedrock login: it runs
 * only the login's model and the faster one beside it, the two its proxy
 * names.
 */
export function explainJunieFailure(
  message: string,
  env: Record<string, string>
): string | undefined {
  const models = junieBedrockModels(env);
  if (!models?.length || !/\bUnavailable model: /.test(message)) return undefined;
  const [model, faster] = models;
  return `On its Amazon Bedrock login Junie runs only the login's model, ${model}${faster ? `, and the faster one beside it, ${faster}` : ''}. Leave the agent's model empty to run on ${faster ? 'them' : 'it'}, or give Junie the Bedrock login again with the model you want.`;
}

/** Junie's `junie --acp=true`, with its brave mode, MCP tool naming and subagent markers. */
export const junieAcp: AcpProviderHooks = {
  provider: 'junie',
  label: 'Junie',
  defaultBinary: 'junie',
  capabilities: {
    modelSwitchInSession: true,
    steering: true,
    resume: true,
    approvals: true,
    userInput: false,
  },
  // Junie (26.9.7 and 26.12.1 advertise `_meta.steering.supported`) refuses a
  // second `session/prompt` while one runs, and takes a message into the
  // running turn through the same request OpenCode has.
  steerMethod: '_session/steering',
  sessionModelId: junieSessionModelId,
  explainFailure: explainJunieFailure,
  stderrNoise: JUNIE_BANNER,
  // The managed launcher would otherwise check for and download an update on
  // every session start.
  // On a Switch Cloud box's gateway, the model profile it runs on is written
  // into its home first (`prepareJunieGatewayHome`).
  launch: async ({ binaryPath, env, skillsDir }) => {
    const prepared = await prepareJunieGatewayHome(env);
    return {
      command: binaryPath,
      // `--skill-location` adds a folder Junie finds skills in, beside its own.
      args: [
        '--acp=true',
        '--skip-update-check',
        ...(skillsDir ? ['--skill-location', skillsDir] : []),
      ],
      env: withJunieHome(prepared.env, process.platform),
      ...(prepared.cleanup ? { cleanup: prepared.cleanup } : {}),
    };
  },
  nativeSkillsDir: true,
  // Only a Junie whose help names `--skill-location`: an older one would not
  // start. Asked as it is launched, so the check itself updates nothing.
  nativeSkillsDirUsable: (env, binaryPath) =>
    cliHasFlag(
      binaryPath,
      ['--skip-update-check', '--help'],
      '--skill-location',
      withJunieHome(env, process.platform)
    ),
  loginCommand: JUNIE_LOGIN,
  terminalLogin: true,
  // The same as `--skip-update-check`: Junie otherwise downloads a newer build
  // and starts it next time.
  selfUpdateOffEnv: { JUNIE_SKIP_UPDATE_CHECK: '1' },
  inheritEnv: [
    'JUNIE_API_KEY',
    // Where the curl install's launcher keeps its builds, when not under $HOME.
    'JUNIE_DATA',
    'JUNIE_HOME',
    'JUNIE_LLM_PROVIDER',
    ...OWN_PROVIDER_ENV,
    'JUNIE_LITELLM_API_KEY',
    // A JetBrains service account's headless sign-in, and the proxies Junie
    // sends its model calls through (config.json's `proxies`, inline).
    'JUNIE_SERVICE_ACCOUNT_ID',
    'JUNIE_SERVICE_ACCOUNT_SECRET',
    'JUNIE_WORKSPACE_ID',
    'JUNIE_PROXY_CONFIG',
  ],
  // A key is taken as given here and tried when a login is given or rechecked.
  verifySignIn: verifyJunieSignIn,
  checkSignIn: async ({ env, cwd, handshake, connection }) => {
    // Junie reads the key itself; a bad one fails the first turn.
    if (env.JUNIE_API_KEY?.trim())
      return readiness('authenticated', 'Signs in with the Junie API key it was given.');
    const serviceAccount = junieServiceAccount(env);
    if (serviceAccount === 'complete')
      return readiness(
        'authenticated',
        'Signs in with the JetBrains service account it was given (JUNIE_SERVICE_ACCOUNT_ID); Recheck tries it with one request.'
      );
    if (serviceAccount === 'incomplete')
      return loginWontHelp(
        readiness(
          'unconfigured',
          'A JetBrains service account needs both JUNIE_SERVICE_ACCOUNT_ID and JUNIE_SERVICE_ACCOUNT_SECRET; only one is set.'
        )
      );
    // The box checks the model provider's key itself, through its gateway.
    if (junieOnGateway(env))
      return readiness(
        'authenticated',
        "Runs on a model provider's key through the provider gateway, on a model profile it writes."
      );
    const agent = await handshake();
    if (!agent.authMethods?.length) return readiness('authenticated', 'Signed in to Junie.');
    // Junie lists its sign-in methods (a JetBrains account in a browser, the
    // terminal's Account screen) whether or not one is in use, so the
    // handshake alone does not say. An empty session does: Junie publishes
    // the account it runs under and the models it offers. `authenticate` is
    // never sent; for the account method it is the browser sign-in itself.
    try {
      const report = await junieSessionReport(connection(), cwd);
      const ownProvider = junieOwnProvider(env);
      // Whether Junie reports an account for a provider key alone is not
      // known, so a key is not taken as signed out for want of one.
      if (ownProvider && (!report.status || report.status.kind === 'none'))
        return readiness(
          'authenticated',
          `Junie runs on its own model provider from ${ownProvider}; Recheck tries the key with one request.`
        );
      return junieReadiness(report);
    } catch (error) {
      if (error instanceof JsonRpcError && error.code === -32000)
        return readiness('unauthenticated', JUNIE_SIGN_IN);
      throw error;
    }
  },
  // Junie's permission level is its brave mode, a session config option; its
  // ACP modes (default, plan, goal) are workflows.
  sessionConfigOptions: (runtimeMode, options) => ({
    brave_mode: junieBraveMode(runtimeMode, options),
  }),
  // "Always allow" adds the action to allowlist.json in Junie's home, which
  // every later run with that home reads (every agent sharing the machine
  // user's home, and Junie in a terminal), so no session ever chooses it.
  persistentPermissionKinds: ['allow_always', 'reject_always'],
  mcpServerOf: junieMcpServer,
  itemType: (toolCall) => (junieSubagent(toolCall) ? 'subagent' : undefined),
};

export function createJunieAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(junieAcp, options);
}
