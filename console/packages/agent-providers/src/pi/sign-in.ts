import { execProvider } from '../provider-process';
import {
  commandOutputs,
  loginWontHelp,
  readiness,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';
import { piNodeProblem } from './node-version';

/**
 * The model a Pi session starts on when its agent names none, as Pi names
 * models (`<provider>/<model>`): the one a login given to the machine names
 * (`PI_SUPPORT`). Pi reads no variable for it, so its adapter selects it.
 */
export const PI_LOGIN_MODEL = 'SWITCH_PI_LOGIN_MODEL';

/**
 * Pi's id of the model provider a login given to the machine is for
 * (`amazon-bedrock`, `google-vertex`), which the adapter puts in front of an
 * agent's model named without one, as the sign-in forms take a model.
 */
export const PI_LOGIN_PROVIDER = 'SWITCH_PI_LOGIN_PROVIDER';

/**
 * What Pi reads besides the keys every provider is passed (`AGENT_ENV_VARS`):
 * where it keeps its configuration, sessions and packages, and the
 * credentials and settings of the model providers it supports that no other
 * CLI here reads: those Pi 1.5.0 documents, and the AWS SDK's for the
 * container and web-identity credentials its docs name.
 */
export const PI_INHERIT_ENV = [
  'PI_CODING_AGENT_DIR',
  'PI_CODING_AGENT_SESSION_DIR',
  'PI_PACKAGE_DIR',
  'AI_GATEWAY_API_KEY',
  'ANT_LING_API_KEY',
  'ANTHROPIC_FEDERATION_RULE_ID',
  'ANTHROPIC_IDENTITY_TOKEN_FILE',
  'ANTHROPIC_OAUTH_TOKEN',
  'ANTHROPIC_ORGANIZATION_ID',
  'ANTHROPIC_SERVICE_ACCOUNT_ID',
  'ANTHROPIC_WORKSPACE_ID',
  'AWS_CONTAINER_AUTHORIZATION_TOKEN',
  'AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE',
  'AWS_CONTAINER_CREDENTIALS_FULL_URI',
  'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI',
  'AWS_ROLE_ARN',
  'AWS_ROLE_SESSION_NAME',
  'AWS_WEB_IDENTITY_TOKEN_FILE',
  'AZURE_OPENAI_API_VERSION',
  'AZURE_OPENAI_BASE_URL',
  'AZURE_OPENAI_DEPLOYMENT_NAME_MAP',
  'AZURE_OPENAI_RESOURCE_NAME',
  'BASETEN_API_KEY',
  'CEREBRAS_API_KEY',
  'CLOUDFLARE_ACCOUNT_ID',
  'CLOUDFLARE_API_KEY',
  'CLOUDFLARE_GATEWAY_ID',
  'COPILOT_GITHUB_TOKEN',
  'DEEPSEEK_API_KEY',
  'FIREWORKS_API_KEY',
  'GCLOUD_PROJECT',
  'GOOGLE_CLOUD_API_KEY',
  'GROQ_API_KEY',
  'HF_TOKEN',
  'META_API_KEY',
  'MINIMAX_API_KEY',
  'MINIMAX_CN_API_KEY',
  'NVIDIA_API_KEY',
  'OPENCODE_API_KEY',
  'QWEN_TOKEN_PLAN_API_KEY',
  'QWEN_TOKEN_PLAN_CN_API_KEY',
  'RADIUS_API_KEY',
  'TOGETHER_API_KEY',
  'TYPESAFE_API_KEY',
  'XIAOMI_API_KEY',
  'XIAOMI_TOKEN_PLAN_AMS_API_KEY',
  'XIAOMI_TOKEN_PLAN_CN_API_KEY',
  'XIAOMI_TOKEN_PLAN_SGP_API_KEY',
  'ZAI_API_KEY',
  'ZAI_CODING_CN_API_KEY',
] as const;

/**
 * Never points at Pi's own `/login`: it offers a Claude Pro or Max sign-in,
 * which Anthropic does not allow through Pi. Kept within the 300 characters
 * a device's status carries.
 */
export const PI_SIGN_IN_REQUIRED =
  "Pi has no model it can use on the execution machine. Give it a model provider's API key, or AWS credentials or a Bedrock API key and a region for Amazon Bedrock. Use an API key, not a Claude subscription: Anthropic does not allow one through Pi.";

const NO_MODELS = /No models available/;

/**
 * The model providers `pi --list-models` lists models for, under its
 * `provider  model …` header; null when it printed no such list.
 */
export function piModelProviders(stdout: string): string[] | null {
  const lines = stdout.split('\n').map((line) => line.trim());
  const header = lines.findIndex((line) => /^provider\s+model\b/.test(line));
  if (header < 0) return null;
  return [
    ...new Set(
      lines
        .slice(header + 1)
        .filter(Boolean)
        .map((line) => line.split(/\s+/)[0] ?? '')
    ),
  ];
}

/**
 * Reads `pi --list-models`, which lists the models of every provider Pi has a
 * credential for, under a `provider  model …` header, or says there are none.
 */
export function parsePiModelList(stdout: string, stderr = ''): ProviderReadiness {
  if (NO_MODELS.test(stdout) || NO_MODELS.test(stderr))
    return readiness('unauthenticated', PI_SIGN_IN_REQUIRED);
  const providers = piModelProviders(stdout);
  if (!providers?.length) {
    const said = (stderr || stdout).trim().split('\n').filter(Boolean).at(-1)?.trim() ?? '';
    return readiness(
      'unknown',
      `Pi did not list the models it can use${said ? ` ("${said.slice(0, 200)}")` : ''}.`
    );
  }
  return readiness('authenticated', `Signed in to ${providers.join(', ')}.`);
}

/** One provider's answer from `pi auth check --json` (Pi 0.99 to 1.8). */
export interface PiAuthCheck {
  status: 'ready' | 'not_ready' | 'invalid';
  provider: string;
  /** How a ready provider signs in: `api_key`, `oauth`, … */
  authType?: string;
  /** Why it is not ready: `credentials_not_configured`, `invalid_state`, … */
  reason?: string;
}

/** Reads `pi auth check --json`; null when it is not the answer this check knows. */
export function parsePiAuthCheck(stdout: string): PiAuthCheck | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stdout.trim().split('\n').at(-1) ?? '');
  } catch {
    return null;
  }
  if (typeof parsed !== 'object' || parsed === null) return null;
  const { status, provider, authType, reason } = parsed as Record<string, unknown>;
  if (
    (status !== 'ready' && status !== 'not_ready' && status !== 'invalid') ||
    typeof provider !== 'string'
  )
    return null;
  return {
    status,
    provider,
    ...(typeof authType === 'string' ? { authType } : {}),
    ...(typeof reason === 'string' ? { reason } : {}),
  };
}

const AUTH_TYPES: Record<string, string> = { api_key: 'an API key', oauth: 'an account' };

/**
 * What Pi's own answers for each provider it lists models for say together:
 * signed in when any is ready, naming each and how it signs in. An answer
 * this check does not know is said so rather than read as either.
 */
export function piAuthReadiness(
  answers: { provider: string; check: PiAuthCheck | null }[]
): ProviderReadiness {
  const unknown = answers.find((answer) => answer.check === null);
  if (unknown)
    return readiness(
      'unknown',
      `Pi's auth check did not answer for ${unknown.provider} as this check expects. It may be a version this check does not know.`
    );
  const checks = answers.map((answer) => answer.check!);
  const ready = checks.filter((check) => check.status === 'ready');
  if (ready.length)
    return readiness(
      'authenticated',
      `Signed in to ${ready
        .map(
          (check) =>
            `${check.provider}${check.authType ? ` with ${AUTH_TYPES[check.authType] ?? check.authType}` : ''}`
        )
        .join(', ')}.`
    );
  const invalid = checks.find((check) => check.status === 'invalid');
  if (invalid)
    return readiness(
      'unauthenticated',
      `Pi can't use its saved credentials for ${invalid.provider} (${invalid.reason ?? 'invalid'}): check ~/.pi/agent/auth.json. ${PI_SIGN_IN_REQUIRED}`
    );
  return readiness(
    'unauthenticated',
    `${PI_SIGN_IN_REQUIRED} (Pi: ${checks.map((check) => `${check.provider} ${check.reason ?? check.status}`).join(', ')}.)`
  );
}

async function run(
  input: SignInCheckInput,
  args: string[]
): Promise<{ stdout: string; stderr: string }> {
  try {
    return await execProvider(input.binaryPath, args, {
      cwd: input.cwd,
      env: { ...input.env, PI_OFFLINE: '1' },
      timeout: 20_000,
      maxBuffer: 4 * 1024 * 1024,
    });
  } catch (error) {
    return commandOutputs(error);
  }
}

/** How many providers Pi lists models for that are each asked about. */
const MOST_ASKED = 8;

/**
 * Whether Pi can run a model, asked without signing it in or reaching the
 * network: `--list-models` offline names the providers Pi has a credential
 * for, and `pi auth check --no-refresh` asks Pi about each one's (exit 0
 * ready, 1 not ready, 2 invalid). With none listed, one provider is still
 * asked, since a credentials file Pi cannot read lists nothing either.
 * First, the Node.js Pi would run on: one older than Pi needs crashes it
 * before it answers anything.
 */
export async function checkPiSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  const node = await piNodeProblem(input.binaryPath, input.env);
  if (node) return loginWontHelp(readiness('unknown', node));
  const listed = await run(input, ['--list-models']);
  const models = parsePiModelList(listed.stdout, listed.stderr);
  if (models.status === 'unknown') return models;
  const providers =
    models.status === 'authenticated'
      ? (piModelProviders(listed.stdout) ?? []).slice(0, MOST_ASKED)
      : ['anthropic'];
  const answers = await Promise.all(
    providers.map(async (provider) => ({
      provider,
      check: parsePiAuthCheck(
        (await run(input, ['auth', 'check', '--provider', provider, '--json', '--no-refresh']))
          .stdout
      ),
    }))
  );
  if (models.status !== 'authenticated') {
    const check = answers[0]?.check;
    return check?.status === 'invalid' ? piAuthReadiness(answers) : models;
  }
  return piAuthReadiness(answers);
}
