import { access, readFile } from 'node:fs/promises';
import { join, posix, win32 } from 'node:path';
import { acpInitialize, createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpProviderHooks, AcpSessionContext } from '../acp/hooks';
import type { AcpPermissionRequest, AcpSessionResult, AcpToolCall } from '../acp/protocol';
import { cliVersionAtLeast } from '../cli-flag';
import type { UserInputQuestion } from '../events';
import { readiness, type ProviderReadiness, type SignInCheckInput } from '../readiness';
import { JsonRpcError, noopLogger, StdioJsonRpcClient } from '../transport/stdio-json-rpc';
import { qwenSkillsDefaults, qwenSkillsUsable } from './skills';

// Running `qwen` in a terminal opens its "Connect a Provider" dialog when no
// provider is set up; `/auth` inside it changes one that is. Qwen Code 0.26
// has no sign-in subcommand (`qwen auth` was removed).
const QWEN_LOGIN = 'qwen';

/** The folder under an agent's state root its Qwen sessions keep their saved memory in. */
export const QWEN_MEMORY_DIR = 'provider-memory';

/**
 * Names the Qwen auth type of the login Switch gave (`openai`, `anthropic`
 * or `gemini`), which `launch` passes as `--auth-type`, with the model that
 * auth type's variable names as `--model`. Qwen Code reads those flags before
 * `security.auth.selectedType` and `model.name` in `~/.qwen/settings.json`,
 * and that file before the environment (checked with 0.29.7), so a provider
 * left set up there would otherwise be used instead of the given login.
 */
export const QWEN_AUTH_TYPE_ENV = 'SWITCH_QWEN_AUTH_TYPE';

/** The variable each auth type Switch gives Qwen reads its model from. */
const QWEN_MODEL_ENV: Readonly<Record<string, string>> = {
  openai: 'OPENAI_MODEL',
  anthropic: 'ANTHROPIC_MODEL',
  gemini: 'GEMINI_MODEL',
};

/** `--auth-type` and `--model` for the login `env` gives, if Switch gave one. */
export function qwenLoginArgs(env: Record<string, string>): string[] {
  const authType = env[QWEN_AUTH_TYPE_ENV]?.trim();
  if (!authType) return [];
  const variable = QWEN_MODEL_ENV[authType];
  if (!variable) throw new Error(`Switch gives Qwen Code no ${authType} login.`);
  const model = env[variable]?.trim();
  return ['--auth-type', authType, ...(model ? ['--model', model] : [])];
}
/**
 * What to do about a Qwen Code with no provider it can use: a model provider
 * key of one's own, or a sign-in made in qwen itself, such as a Qwen Plus or
 * Pro subscription ("Qwen Account with Subscription", through Qwen OAuth).
 * Not Qwen OAuth's free tier, which ended on 2026-04-15.
 */
export const QWEN_SIGN_IN =
  'Give Qwen Code a model provider key (OpenAI-compatible or Anthropic), or run qwen on this device and connect a provider with an API key or a Qwen Plus or Pro subscription.';
/**
 * Said in place of Qwen's own advice when it is set up for Qwen OAuth's free
 * tier (`qwen-oauth`), which says to sign in there again.
 */
export const QWEN_OAUTH_ENDED = `Qwen Code is set up for Qwen OAuth's free tier, which ended on 2026-04-15. ${QWEN_SIGN_IN}`;
const QWEN_OAUTH = /qwen[- ]?oauth/i;
const UNVERIFIED = 'Could not verify authentication. Check provider setup and try again.';
/** Qwen's answer to `session/new` when no provider is set up or its credentials fail. */
const AUTH_REQUIRED = /^Authentication required\b/i;
/**
 * Set where Qwen Code may run on a Qwen subscription sign-in kept in its home
 * (a Switch Cloud box, whose image sets it): the box's kept sign-in
 * (`subscription_credentials.json`, from `qwen-sign-in.ts` in plugins).
 */
export const QWEN_KEPT_SUBSCRIPTION_ENV = 'SWITCH_QWEN_KEPT_SUBSCRIPTION';
/** Where Qwen Code keeps its subscription sign-in, under QWEN_HOME (default ~/.qwen). */
const QWEN_SUBSCRIPTION_FILE = 'subscription_credentials.json';
/** The keys a model provider login Switch gives Qwen goes in (`QWEN_SUPPORT`). */
const GIVEN_KEYS = ['OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY'] as const;

/**
 * `--auth-type qwen-subscription` where Qwen runs on the subscription sign-in
 * a box keeps (`QWEN_KEPT_SUBSCRIPTION_ENV` set, its file in Qwen's home) and
 * is given no model provider key; else nothing, and Qwen signs in as its
 * environment and settings say. Qwen reads that sign-in only with the flag
 * (or a setting), and starts a session on it whether or not it holds a
 * token, so the file is looked for first.
 */
export async function qwenAuthTypeArgs(env: Record<string, string>): Promise<string[]> {
  const file = keptSubscriptionFile(env);
  if (!file) return [];
  try {
    await access(file);
  } catch {
    return [];
  }
  return ['--auth-type', 'qwen-subscription'];
}

/** The kept subscription sign-in's file a session in `env` would run on, or null where it would not. */
function keptSubscriptionFile(env: Record<string, string>): string | null {
  if (env[QWEN_KEPT_SUBSCRIPTION_ENV] !== '1') return null;
  if (GIVEN_KEYS.some((name) => env[name]?.trim())) return null;
  const home = env.QWEN_HOME?.trim() || (env.HOME ? join(env.HOME, '.qwen') : null);
  return home ? join(home, QWEN_SUBSCRIPTION_FILE) : null;
}

/** Said of a kept subscription sign-in whose file holds no token: Qwen drops it once refused. */
export const QWEN_SUBSCRIPTION_SIGNED_OUT =
  'The Qwen subscription sign-in kept on this machine holds no token any more. Sign Qwen Code in with the browser again, or give it a model provider key.';

/**
 * Whether the kept subscription sign-in's file holds a token. Qwen starts a
 * session on it either way, and asks Qwen nothing until a prompt, so its
 * check can say no more: a token Qwen has since revoked shows in the first
 * answer, after which Qwen removes the file.
 */
async function keptSubscriptionHasToken(file: string): Promise<boolean> {
  try {
    const saved = JSON.parse(await readFile(file, 'utf8')) as {
      tokens?: { access_token?: unknown; refresh_token?: unknown };
    };
    return (
      typeof saved.tokens?.access_token === 'string' &&
      typeof saved.tokens.refresh_token === 'string'
    );
  } catch {
    return false;
  }
}

/** Qwen's persistent "always allow" options, which write a rule to its settings files. */
const PERSISTENT_OPTION_IDS = new Set(['proceed_always_project', 'proceed_always_user']);

/**
 * Reads what `session/new` answered: a session means a provider is set up and
 * its credentials load. Starting one runs no model call and stores nothing
 * until a prompt is sent.
 */
export function parseQwenSessionNew(answer: AcpSessionResult | Error): ProviderReadiness {
  if (answer instanceof Error) {
    if (!(answer instanceof JsonRpcError) || !AUTH_REQUIRED.test(answer.message))
      return readiness('unknown', UNVERIFIED);
    const reason = answer.message.match(/Authentication failed: (.+)$/i)?.[1]?.trim();
    if (reason && QWEN_OAUTH.test(reason)) return readiness('unauthenticated', QWEN_OAUTH_ENDED);
    return readiness(
      'unauthenticated',
      reason ? `${QWEN_SIGN_IN} Qwen Code said: ${reason}` : QWEN_SIGN_IN
    );
  }
  if (typeof answer?.sessionId !== 'string' || !answer.sessionId)
    return readiness('unknown', UNVERIFIED);
  const { currentModelId, availableModels } = answer.models ?? { availableModels: [] };
  const model = availableModels.find((choice) => choice.modelId === currentModelId)?.name;
  return readiness('authenticated', model ? `Signed in to Qwen Code (${model}).` : 'Signed in.');
}

/**
 * Qwen's `authMethods` are the same whether or not it is signed in, so the
 * check asks for a session instead. That loads the configured provider's
 * credentials without refreshing a Qwen OAuth sign-in (an expired one is
 * reported, not renewed), so it never opens a browser. `authenticate` is
 * never sent: in Qwen it clears the cached credentials first.
 */
async function checkQwenSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  const subscription = (await qwenAuthTypeArgs(input.env)).length > 0;
  const file = subscription ? keptSubscriptionFile(input.env) : null;
  if (file && !(await keptSubscriptionHasToken(file)))
    return readiness('unauthenticated', QWEN_SUBSCRIPTION_SIGNED_OUT);
  const client = new StdioJsonRpcClient({
    ...(await qwenAcp.launch(input)),
    cwd: input.cwd,
    logger: noopLogger,
    onExit: () => {},
  });
  const timer = setTimeout(() => {
    void client.dispose().catch(() => console.warn('Provider readiness process cleanup failed.'));
  }, 20000);
  try {
    await acpInitialize(client, qwenAcp);
    let answer: AcpSessionResult | Error;
    try {
      answer = await client.request<AcpSessionResult>('session/new', {
        cwd: input.cwd,
        mcpServers: [],
      });
    } catch (error) {
      answer = error instanceof Error ? error : new Error(String(error));
    }
    const said = parseQwenSessionNew(answer);
    return subscription && said.status === 'authenticated'
      ? readiness(
          'authenticated',
          'Signed in to Qwen Code with the Qwen subscription kept on this machine; its first answer confirms the plan.'
        )
      : said;
  } finally {
    clearTimeout(timer);
    await client.dispose();
  }
}

/** The MCP server a Qwen tool call belongs to, from its `_meta`. */
function qwenMcpServer(toolCall: AcpToolCall): string | undefined {
  const meta = toolCall._meta as
    | { provenance?: unknown; serverId?: unknown; toolName?: unknown }
    | undefined;
  if (meta?.provenance === 'mcp' && typeof meta.serverId === 'string' && meta.serverId)
    return meta.serverId;
  // A permission request names only the tool, `mcp__<server>__<tool>`, with
  // the server name's characters outside [A-Za-z0-9_-] replaced by `_`. A name
  // that changes that way does not match a registered server, so it asks.
  return typeof meta?.toolName === 'string' ? /^mcp__(.+?)__./.exec(meta.toolName)?.[1] : undefined;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/**
 * What a Qwen tool call shows when it finishes (`toolResultText`), checked
 * with Qwen Code 0.29.7. Its `rawOutput` is a record of its own beside the
 * `content` it shows: a shell command's `shell_result` (its output, exit code
 * and process ids), the whole file `write_file` wrote and its diff stats, or
 * a one-line summary of the content (`glob`'s "Found 1 matching file(s)").
 * So a command shows its output, as other providers' commands do, and every
 * other tool its content, or with none its summary or diff.
 */
export function qwenToolResultText(toolCall: AcpToolCall, content: string): string | undefined {
  const output: unknown = toolCall.rawOutput;
  if (output === undefined || output === null) return undefined;
  if (isRecord(output) && output.type === 'shell_result')
    return [output.output, output.error]
      .filter((part): part is string => typeof part === 'string' && part !== '')
      .join('\n');
  if (content) return content;
  if (typeof output === 'string') return output;
  if (isRecord(output) && typeof output.fileDiff === 'string') return output.fileDiff;
  return undefined;
}

interface QwenQuestion {
  question?: unknown;
  header?: unknown;
  options?: Array<{ label?: unknown; description?: unknown }>;
  multiSelect?: unknown;
}

/** Qwen's `ask_user_question`, which arrives as a permission request with the questions in `_meta`. */
function askUser(
  context: AcpSessionContext,
  { toolCall, options }: AcpPermissionRequest
): Promise<unknown> {
  const submit = options.find((option) => option.kind === 'allow_once');
  const raw = (toolCall._meta as { qwenQuestions?: unknown } | undefined)?.qwenQuestions;
  const asked = Array.isArray(raw) ? (raw as QwenQuestion[]) : [];
  const questions: UserInputQuestion[] = asked.map((q, index) => ({
    id: String(index),
    ...(typeof q.header === 'string' && q.header ? { header: q.header } : {}),
    question: typeof q.question === 'string' ? q.question : 'Choose an option.',
    options: (q.options ?? []).flatMap((option) =>
      typeof option.label === 'string'
        ? [
            {
              label: option.label,
              value: option.label,
              ...(typeof option.description === 'string'
                ? { description: option.description }
                : {}),
            },
          ]
        : []
    ),
    multiSelect: q.multiSelect === true,
    allowCustomAnswer: false,
  }));
  if (!submit || !questions.length || questions.some((q) => !q.options.length))
    return Promise.resolve({ outcome: { outcome: 'cancelled' } });
  // Qwen reads the answers beside the outcome, keyed by question index, each
  // the chosen labels as one string.
  return context.askQuestions(questions, (selected) => ({
    outcome: { outcome: 'selected', optionId: submit.optionId },
    answers: Object.fromEntries(
      selected.map(({ questionId, values }) => [questionId, values.join(', ')])
    ),
  }));
}

/** Qwen Code's `qwen --acp`, whose approval modes are permission levels. */
export const qwenAcp: AcpProviderHooks = {
  provider: 'qwen',
  label: 'Qwen Code',
  defaultBinary: 'qwen',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: true,
  },
  launch: async ({ binaryPath, env, skillsDir }) => {
    const defaults = skillsDir ? await qwenSkillsDefaults(env, skillsDir) : null;
    const loginArgs = qwenLoginArgs(env);
    return {
      command: binaryPath,
      args: ['--acp', ...(loginArgs.length > 0 ? loginArgs : await qwenAuthTypeArgs(env))],
      env: { ...env, ...defaults },
    };
  },
  nativeSkillsDir: true,
  // `skills.directories` from 0.26.1 (documented there), and only where the
  // machine's defaults can be read (`qwenSkillsUsable`).
  nativeSkillsDirUsable: async (env, binaryPath) =>
    (await cliVersionAtLeast(binaryPath, ['--version'], '0.26.1', env)) &&
    (await qwenSkillsUsable(env)),
  loginCommand: QWEN_LOGIN,
  terminalLogin: true,
  // Qwen reads its provider settings from QWEN_HOME (default ~/.qwen), and
  // its built-in providers each read their own key. The OpenAI, Anthropic,
  // Gemini, DashScope and Coding Plan keys are passed through already.
  // Despite its name, Qwen skips its startup update check (and the update
  // it installs) on every start while this is set.
  selfUpdateOffEnv: { QWEN_CODE_SKIP_UPDATE_CHECK_ONCE: 'true' },
  // Qwen Code 0.29 keeps the memory it saves once per machine (its user
  // memory in `<base>/memories`, project memory in `<base>/projects/<cwd
  // key>/memory`, under QWEN_HOME or ~/.qwen), so every Qwen agent on a
  // machine read what the others had saved. QWEN_CODE_MEMORY_BASE_DIR moves
  // both and nothing else: its settings, provider setup and sessions stay
  // where they are.
  // The root may be another machine's (an SSH host's, from Console on
  // Windows), so it is joined in its own style.
  agentEnvironment: (agentStateRoot) => ({
    QWEN_CODE_MEMORY_BASE_DIR: (agentStateRoot.includes('\\') ? win32 : posix).join(
      agentStateRoot,
      QWEN_MEMORY_DIR
    ),
  }),
  inheritEnv: [
    QWEN_KEPT_SUBSCRIPTION_ENV,
    'QWEN_HOME',
    'QWEN_MODEL',
    'GOOGLE_MODEL',
    'QWENCLOUD_API_KEY',
    'QWENCLOUD_TOKEN_PLAN_API_KEY',
    'BAILIAN_TOKEN_PLAN_API_KEY',
    'DEEPSEEK_API_KEY',
    'MINIMAX_API_KEY',
    'MODELSCOPE_API_KEY',
    'REQUESTY_API_KEY',
    'ZAI_API_KEY',
  ],
  checkSignIn: checkQwenSignIn,
  // No `authMethodId`: a session signs in with whatever provider Qwen is set
  // up with, and `authenticate` would replace that setup with an OpenAI key.
  // A new session starts in Qwen's `auto` mode, where its own classifier
  // approves actions without asking (QwenLM/qwen-code#11887), so every
  // runtime mode sets one explicitly. Auto mode keeps that classifier: what
  // it cannot clear still asks.
  sessionMode: (runtimeMode) => {
    switch (runtimeMode) {
      case 'full-access':
        return 'yolo';
      case 'auto-accept-edits':
        return 'auto-edit';
      case 'auto':
        return 'auto';
      case 'approval-required':
        return 'default';
    }
  },
  mcpServerOf: qwenMcpServer,
  toolResultText: qwenToolResultText,
  itemType: (toolCall) =>
    (toolCall._meta as { toolName?: unknown } | undefined)?.toolName === 'agent'
      ? 'subagent'
      : undefined,
  permission: (context, request) => {
    const meta = request.toolCall._meta as { qwenInteractionKind?: unknown } | undefined;
    if (meta?.qwenInteractionKind === 'user_question') return askUser(context, request);
    // Switch offers allow once, allow for this session and reject, never a
    // standing rule. Qwen's command and MCP "Always Allow in project / for
    // user" would write one to its settings, so they are not offered; its
    // "Allow All Edits" lasts for the session and stays.
    request.options = request.options.filter(
      (option) => !PERSISTENT_OPTION_IDS.has(option.optionId)
    );
    return undefined;
  },
};

export function createQwenAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(qwenAcp, options);
}
