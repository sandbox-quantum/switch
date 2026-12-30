import type { ModelChoice } from '@switch-console/shared/session-v1';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import { answerFormElicitations, FORM_ELICITATION_CAPABILITIES } from '../acp/elicitation';
import type { AcpAdapterOptions, AcpProviderHooks } from '../acp/hooks';
import type { AcpSessionModes } from '../acp/protocol';
import type { RuntimeMode } from '../adapter';
import { cliHasFlag } from '../cli-flag';
import { execProvider } from '../provider-process';
import {
  lastLine,
  loginWontHelp,
  readiness,
  SIGNED_OUT_ERROR,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';
import {
  ANTIGRAVITY_GATEWAY_MODELS,
  ANTIGRAVITY_GATEWAY_TIERS,
  ANTIGRAVITY_GATEWAY_URL,
  onAntigravityGateway,
} from './gateway';
import {
  AGY_LOGIN,
  ANTIGRAVITY_SIGN_IN,
  LEGACY_ANTIGRAVITY_SIGN_IN,
  antigravityLaunch,
  antigravityLoginCommand,
  antigravityProfile,
  antigravitySignedIn,
  isLegacyAntigravityRuntime,
  launchAntigravity,
  loggedModelCatalogReports,
  signsInWithAdc,
} from './runtime';

/**
 * The modes to try for each runtime mode, best first. `agy acp` offers
 * `default`, `accept-edits`, `auto` and `plan`; the retired `antigravity-acp`
 * offered `auto_edit` and `yolo`. Full access needs no mode of its own: the
 * adapter approves every request a full-access session receives.
 */
const MODE_PREFERENCES: Record<RuntimeMode, readonly string[]> = {
  'full-access': ['yolo', 'default'],
  'auto-accept-edits': ['auto_edit', 'accept-edits', 'default'],
  auto: ['auto', 'auto_edit', 'accept-edits', 'default'],
  'approval-required': ['default'],
};

/**
 * The session mode for `runtimeMode` among those the session advertised, or
 * none when it advertised none: the ids differ between runtimes, so one is
 * only sent when the session named it.
 */
export function antigravitySessionMode(
  runtimeMode: RuntimeMode,
  modes: AcpSessionModes | undefined
): string | undefined {
  const preferences = MODE_PREFERENCES[runtimeMode];
  if (!modes?.availableModes.length) return undefined;
  return (
    preferences.find((id) => modes.availableModes.some((mode) => mode.id === id)) ??
    preferences.at(-1)!
  );
}

/** Whether a running agy answers as signed in, asked without signing it in. */
async function agySignedIn(
  request: <T>(method: string, params: unknown) => Promise<T>
): Promise<boolean> {
  try {
    await request('session/list', {});
    return true;
  } catch (error) {
    if (SIGNED_OUT_ERROR.test(String(error))) return false;
    throw error;
  }
}

/** What to do when agy, signed in through Vertex AI, has no models to run. */
export const ANTIGRAVITY_VERTEX_NO_MODELS =
  'Signed in through Vertex AI, agy 1.5.30 and later ask Google for their model list first. If agy still has none, give the account roles/serviceusage.serviceUsageConsumer on the Vertex project as well as roles/aiplatform.user.';

/** What agy says when Google refused its model list, and Switch's own words for a session that got none. */
const NO_MODELS = /offered no models for this session|fetching BAIC default config/i;

/** Why a model chosen before Antigravity ran on a box's gateway (a `-high` one, say) is gone there. */
export const ANTIGRAVITY_GATEWAY_MODEL_GONE = `On this box Antigravity runs on Vertex AI through Switch's gateway, which offers only ${ANTIGRAVITY_GATEWAY_MODELS.join(', ')}. Choose the model again.`;

/** What a session says when the model it was asked for isn't among those it offers. */
const MODEL_GONE = /Unavailable model|Unknown model ID/i;

/** Why an agent's reasoning effort cannot be applied where Antigravity runs on a box's gateway. */
export const ANTIGRAVITY_GATEWAY_NO_EFFORT =
  "On this box Antigravity runs on Vertex AI through Switch's gateway, where it takes no reasoning effort yet. Clear the agent's effort setting.";

/** Switch's own words for a session that has no reasoning effort to set. */
const NO_EFFORT = /offers no 'effort' option/;

/** The reasoning efforts agy names its models' variants by (`gemini-4-neon-high`). */
const EFFORT_VARIANT = /^(.+)-(low|medium|high|xhigh)$/;

/**
 * How a session selects `model` where agy lists it as a variant of another: a
 * signed-in agy names `gemini-4-neon-high` among its models, yet offers only
 * `gemini-4-neon` to select, at a reasoning effort of its own (checked live
 * with agy 1.5.21 and 1.6.6). Undefined for a model the session offers as it
 * is, and on a box's gateway, where a session has no reasoning effort and
 * such a model is one the gateway does not have.
 */
export function antigravityModelSelection(
  model: string,
  offered: readonly ModelChoice[],
  env: Record<string, string>
): { id: string; options: Record<string, string> } | undefined {
  if (onAntigravityGateway(env) || offered.some((choice) => choice.id === model)) return undefined;
  const [, base, effort] = EFFORT_VARIANT.exec(model) ?? [];
  if (!base || !effort || !offered.some((choice) => choice.id === base)) return undefined;
  return { id: base, options: { effort } };
}

/** What the sign-in check adds when agy runs on its built-in model list. */
const BUILT_IN_MODELS =
  'Google refused the live model list, so agy uses the one built into it; give the account roles/serviceusage.serviceUsageConsumer on the Vertex project for the live list and its admin controls.';

/**
 * Lists agy's models with the Vertex AI login the check found, through the
 * relay a session gets (`antigravityLaunch`). No model is called, but agy asks
 * Google for its model list, which is where a Vertex AI login fails when
 * Google refuses it. On a box's gateway, where agy asks Google for nothing,
 * one small prompt is sent through the gateway instead. Null for any other
 * sign-in, which the check answered.
 */
export async function verifyAntigravitySignIn(
  input: SignInCheckInput
): Promise<ProviderReadiness | null> {
  if (isLegacyAntigravityRuntime(input.binaryPath)) return null;
  if (onAntigravityGateway(input.env)) return tryAntigravityGateway(input.env);
  if (!signsInWithAdc(input.env)) return null;
  let builtIn = false;
  const { cleanup, env } = await launchAntigravity(input, {
    ...loggedModelCatalogReports(input.env),
    refused: () => {
      builtIn = true;
    },
  });
  try {
    const { stdout } = await execProvider(input.binaryPath, ['models'], {
      cwd: input.cwd,
      env,
      timeout: 45000,
      maxBuffer: 1024 * 1024,
    });
    const models = stdout.split('\n').filter((line) => /^\S+\t\S/.test(line));
    return models.length
      ? readiness(
          'authenticated',
          `Signed in to Antigravity through Vertex AI, with ${models.length} ${models.length === 1 ? 'model' : 'models'}.${builtIn ? ` ${BUILT_IN_MODELS}` : ''}`
        )
      : loginWontHelp(
          readiness('unknown', `agy listed no models. ${ANTIGRAVITY_VERTEX_NO_MODELS}`)
        );
  } catch (error) {
    const said =
      lastLine(String((error as { stderr?: unknown }).stderr ?? '')) ||
      (error instanceof Error ? error.message : String(error));
    // agy says "Please sign in to view available models" when Google turns
    // the login's credentials down, before it asks for any model list.
    if (SIGNED_OUT_ERROR.test(said))
      return readiness(
        'unauthenticated',
        `agy could not sign in to Vertex AI with the login's Google credentials (${said}).`
      );
    return loginWontHelp(
      readiness(
        'unknown',
        `agy could not list its models with the Vertex AI login (${said}). ${ANTIGRAVITY_VERTEX_NO_MODELS}`
      )
    );
  } finally {
    try {
      await cleanup?.();
    } catch {
      // The check's answer stands; a relay that failed to close must not replace it.
    }
  }
}

/**
 * One prompt of a single output token to agy's utility model, sent as agy
 * sends its calls on the gateway: what tells whether Vertex AI takes the
 * login (its roles, the project's API), which minting a token does not, or
 * whether the Gemini API takes the key.
 */
async function tryAntigravityGateway(env: Record<string, string>): Promise<ProviderReadiness> {
  const model = ANTIGRAVITY_GATEWAY_TIERS.flashLite;
  const token = env.AGY_LLM_GATEWAY_API_KEY;
  if (!token)
    throw new Error('agy is on the gateway with no AGY_LLM_GATEWAY_API_KEY to call it with.');
  const response = await fetch(
    `${env[ANTIGRAVITY_GATEWAY_URL]}/v1beta/models/${model}:generateContent`,
    {
      method: 'POST',
      headers: {
        authorization: `Bearer ${token}`,
        'content-type': 'application/json',
      },
      body: JSON.stringify({
        contents: [{ role: 'user', parts: [{ text: 'Say OK.' }] }],
        generationConfig: { maxOutputTokens: 1 },
      }),
      signal: AbortSignal.timeout(45000),
    }
  );
  const said = gatewayErrorMessage(await response.text());
  if (response.ok)
    return readiness(
      'authenticated',
      `Signed in to Antigravity on Switch's gateway: ${model} answered.`
    );
  if (response.status === 401 || response.status === 403)
    return readiness(
      'unauthenticated',
      `Antigravity's login was refused on a test prompt (HTTP ${response.status}${said ? `: ${said}` : ''}).`
    );
  return loginWontHelp(
    readiness(
      'unknown',
      `The model provider answered HTTP ${response.status} to a test prompt to ${model}${said ? ` (${said})` : ''}.`
    )
  );
}

/** The message in an error answer, as Vertex AI or the gateway words it: at most 300 characters. */
function gatewayErrorMessage(text: string): string {
  try {
    const body = JSON.parse(text) as unknown;
    const first = Array.isArray(body) ? body[0] : body;
    const message = (first as { error?: { message?: unknown } } | null)?.error?.message;
    return typeof message === 'string' ? message.slice(0, 300) : '';
  } catch {
    return '';
  }
}

/**
 * Antigravity over ACP: Google's `agy acp`, or a legacy `antigravity-acp`
 * install. agy asks its questions as form elicitations; the legacy runtime
 * asked them as permission requests.
 */
export const antigravityAcp: AcpProviderHooks = {
  provider: 'antigravity',
  label: 'Antigravity',
  defaultBinary: 'agy',
  failedReply: antigravityFailedReply,
  capabilities: {
    modelSwitchInSession: true,
    steering: true,
    resume: true,
    approvals: true,
    userInput: true,
  },
  // `agy acp` steers a running turn when sent another prompt (agy 1.5.0's
  // changelog; measured on 1.5.17). No version is checked: 1.5.0 is also the
  // release that added `agy acp` itself, so an agy that serves a session at
  // all is new enough. The retired `antigravity-acp` is not known to steer,
  // so its sessions queue.
  steersRunningTurn: (binaryPath) => !isLegacyAntigravityRuntime(binaryPath),
  // Signed in through Vertex AI, agy names its models in every session (the
  // live list or the one built into it), and names none only when it has no
  // list to run from; on a gateway, it names the list Switch gives it. That
  // is not known to hold for its other sign-ins.
  listsItsModels: (binaryPath, env) =>
    !isLegacyAntigravityRuntime(binaryPath) && (signsInWithAdc(env) || onAntigravityGateway(env)),
  // On a gateway agy runs on the list Switch gives it and asks Google for none,
  // so a Google role is not why it has no models, and a model it was given
  // anywhere else may not be on that list.
  explainFailure: (message, env) => {
    if (onAntigravityGateway(env))
      return MODEL_GONE.test(message)
        ? ANTIGRAVITY_GATEWAY_MODEL_GONE
        : NO_EFFORT.test(message)
          ? ANTIGRAVITY_GATEWAY_NO_EFFORT
          : undefined;
    return NO_MODELS.test(message) ? ANTIGRAVITY_VERTEX_NO_MODELS : undefined;
  },
  // agy's reasoning effort is its `thought_level` session option, which the
  // agent's `effort` setting sets.
  modelSelection: antigravityModelSelection,
  modelOptionAliases: { effort: 'thought_level' },
  modelOptionSettings: ['effort'],
  launch: antigravityLaunch,
  nativeSkillsDir: true,
  nativeSkillsLiveChecked: true,
  skillsDirLayout: ['.agents', 'skills'],
  // Only an `agy acp` whose help names `--add-dir` (an older one would not
  // start); the retired `antigravity-acp` gets the index.
  nativeSkillsDirUsable: async (env, binaryPath) =>
    !isLegacyAntigravityRuntime(binaryPath) &&
    (await cliHasFlag(binaryPath, ['acp', '--help'], '--add-dir', env)),
  loginCommand: AGY_LOGIN,
  loginCommandFor: antigravityLoginCommand,
  // agy 1.5 connects to HTTP MCP servers, headers included, without declaring
  // `mcpCapabilities.http`.
  mcpCapabilities: { http: true },
  // A check must never sign in, nor change how the CLI signs in: `authenticate`
  // with Google's methods opens a browser, and agy keeps the method it is
  // sent, so an API key chosen once would replace the user's Google sign-in.
  // agy signs itself in when it starts, and refuses `session/list` with
  // "Authentication required" when it could not.
  checkSignIn: async ({ binaryPath, env, handshake, request }) => {
    try {
      if (!isLegacyAntigravityRuntime(binaryPath)) {
        await handshake();
        if (await agySignedIn(request))
          return readiness('authenticated', 'Signed in to Antigravity.');
        return env.GEMINI_API_KEY
          ? readiness(
              'authenticated',
              'Antigravity is not signed in itself; sessions sign it in with GEMINI_API_KEY, which is checked when one starts.'
            )
          : readiness('unauthenticated', ANTIGRAVITY_SIGN_IN);
      }
      // Antigravity ACP 1.3 lists every method whether or not one is in use,
      // so an outstanding method is only signed out when the profile holds no
      // token either.
      return !(await handshake()).authMethods?.length ||
        (await antigravitySignedIn(antigravityProfile(env)))
        ? readiness('authenticated', 'Signed in to Antigravity ACP.')
        : readiness('unauthenticated', LEGACY_ANTIGRAVITY_SIGN_IN);
    } catch (error) {
      if (SIGNED_OUT_ERROR.test(String(error)))
        return readiness(
          'unauthenticated',
          isLegacyAntigravityRuntime(binaryPath) ? LEGACY_ANTIGRAVITY_SIGN_IN : ANTIGRAVITY_SIGN_IN
        );
      throw error;
    }
  },
  verifySignIn: verifyAntigravitySignIn,
  // The legacy runtime opens a browser when its profile holds no usable
  // token, which is why only a session start sends it. agy is sent the API key
  // method only when it could not sign itself in: see `checkSignIn`.
  authMethodId: (env, binaryPath) =>
    isLegacyAntigravityRuntime(binaryPath)
      ? 'oauth-personal'
      : env.GEMINI_API_KEY
        ? 'gemini-api-key'
        : undefined,
  alreadySignedIn: async ({ binaryPath, request }) =>
    !isLegacyAntigravityRuntime(binaryPath) && (await agySignedIn(request)),
  promptCapabilities: { image: true, audio: true, embeddedContext: true },
  // agy's own Auto mode is used where offered, falling back to auto-edit on
  // older runtimes.
  sessionMode: antigravitySessionMode,
  nativeSessionIdPrefix: {
    prefix: 'acp:',
    legacyMessage:
      'This conversation belongs to the previous Antigravity CLI runtime. Start a fresh ACP conversation; the existing transcript is preserved.',
  },
  mcpServerOf: (toolCall, servers) => {
    const meta = toolCall._meta as
      | { is_mcp_tool_call?: boolean; mcp?: { server?: unknown } }
      | undefined;
    if (meta?.is_mcp_tool_call === true && typeof meta.mcp?.server === 'string')
      return meta.mcp.server;
    // agy 1.5 sends no `_meta`, only the tool as `mcp_<server>_<tool>`; the
    // longest registered server wins, since server names may hold `_`.
    const name = (toolCall as { name?: unknown }).name;
    if (typeof name !== 'string') return undefined;
    return [...servers]
      .filter((server) => name.startsWith(`mcp_${server}_`))
      .sort((a, b) => b.length - a.length)[0];
  },
  // `agy acp` asks its questions as form elicitations when the client says
  // it can answer them; otherwise it ends the turn on an unanswered question.
  clientCapabilities: FORM_ELICITATION_CAPABILITIES,
  extensions: answerFormElicitations,
  permission: (context, { toolCall, options }) => {
    if (!toolCall.toolCallId.startsWith('interaction_')) return undefined;
    if (!options.length) return Promise.resolve({ outcome: { outcome: 'cancelled' } });
    return context.askQuestions(
      [
        {
          id: toolCall.toolCallId,
          question: toolCall.title ?? 'Choose an option.',
          options: options.map((option) => ({ value: option.optionId, label: option.name })),
          multiSelect: false,
          allowCustomAnswer: false,
        },
      ],
      ([selected]) => ({ outcome: { outcome: 'selected', optionId: selected!.values[0] } })
    );
  },
};

export function createAntigravityAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(antigravityAcp, options);
}

/**
 * The error in a reply agy sent for a failed turn. agy 1.5 does not fail the
 * prompt: it sends the turn's error step as a message chunk worded
 * `"\n⚠ <message>\n"` (its ACP server's sendStepUpdatesForGen) and ends the
 * turn with `end_turn`. Undefined for any other reply.
 */
export function antigravityFailedReply(reply: string): string | undefined {
  return /\n⚠ ([^\n]+)\n$/.exec(reply)?.[1]?.trim() || undefined;
}
