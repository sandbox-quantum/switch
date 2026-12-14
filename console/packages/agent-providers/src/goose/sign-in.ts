import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { optionalText } from '../host/provider-home';
import { execProvider } from '../provider-process';
import {
  commandOutput,
  commandOutputs,
  lastLine,
  readiness,
  signInWith,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';

export const GOOSE_LOGIN = 'goose configure';

/**
 * The environment variable holding the key of each Goose provider whose key
 * this check knows: the one Goose looks up, in the environment, then the
 * system keyring, then `secrets.yaml` beside its config. A provider not
 * listed here is neither keyless nor known, so its key is not looked for.
 */
const PROVIDER_KEYS: Record<string, string> = {
  anthropic: 'ANTHROPIC_API_KEY',
  google: 'GOOGLE_API_KEY',
  groq: 'GROQ_API_KEY',
  openai: 'OPENAI_API_KEY',
  openrouter: 'OPENROUTER_API_KEY',
  xai: 'XAI_API_KEY',
};

/** Providers that run a model with no key of their own (a local server). */
const KEYLESS = new Set(['ollama']);

/**
 * Providers that sign in with a cloud's own credentials, and the variables
 * that carry them. Without one of these the credentials may still come from a
 * file or an instance role this check does not read.
 */
const CLOUD_CREDENTIALS: Record<string, { cloud: string; names: readonly string[] }> = {
  aws_bedrock: {
    cloud: 'AWS',
    names: [
      'AWS_ACCESS_KEY_ID',
      'AWS_PROFILE',
      'AWS_BEARER_TOKEN_BEDROCK',
      'AWS_WEB_IDENTITY_TOKEN_FILE',
      'AWS_CONTAINER_CREDENTIALS_FULL_URI',
      'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI',
    ],
  },
};

/** What `goose info -v` resolves, from the environment and Goose's config. */
export interface GooseInfo {
  provider: string;
  model: string;
  /** Goose's config directory, where a key kept out of the keyring is (`secrets.yaml`). */
  configDir: string | null;
  /** Settings `goose info -v` shows, by name (`GOOSE_DISABLE_KEYRING`, `OPENAI_HOST`, …). */
  setting: (name: string) => string | undefined;
}

/**
 * Reads `goose info -v`: the provider and model Goose would use, and where
 * its config is. Nothing it prints is a key. A final answer instead when the
 * binary is not Goose, or no provider and model are set.
 */
export function parseGooseInfo(output: string): GooseInfo | ProviderReadiness {
  // pressly/goose, a database migration tool, installs a binary of the same name.
  if (!/^goose Version:/m.test(output))
    return readiness(
      'unknown',
      'The `goose` on PATH is not the Goose agent CLI. Install Goose from https://goose-docs.ai.'
    );
  const setting = (key: string) =>
    output.match(new RegExp(`^[ \\t]+${key}:[ \\t]*(\\S.*)$`, 'm'))?.[1]?.trim();
  const provider = setting('GOOSE_PROVIDER');
  const model = setting('GOOSE_MODEL');
  if (!provider || !model) return readiness('unauthenticated', signInWith(GOOSE_LOGIN));
  const configDir =
    output.match(/^Config dir:[ \t]+(\S(?:.*?\S)?)(?:[ \t]{2,}\S.*)?[ \t]*$/m)?.[1] ?? null;
  return { provider, model, configDir, setting };
}

/** Whether `secrets.yaml` holds `name` at its top level, with a value. Nothing of the value is kept. */
export function secretsHold(text: string, name: string): boolean {
  return new RegExp(`^${name}:[ \\t]*['"]?[^\\s'"#]`, 'm').test(text);
}

const truthy = (value: string | undefined) => /^(1|true|yes)$/i.test(value?.trim() ?? '');

/**
 * Whether Goose has the key its provider needs, looked for where Goose looks
 * that this check can read: the environment, then `secrets.yaml`. Goose
 * keeps a key in the system keyring unless GOOSE_DISABLE_KEYRING is set, and
 * the keyring is not read here, so a key found in neither place with the
 * keyring on is unconfirmed rather than missing. Nothing is sent: a key
 * found is tried only when a login is given or rechecked (`verifySignIn`).
 */
export function gooseKeyReadiness(
  info: GooseInfo,
  env: Record<string, string>,
  secrets: string | null
): ProviderReadiness {
  const uses = `Uses ${info.provider} (${info.model})`;
  if (KEYLESS.has(info.provider)) return readiness('authenticated', `${uses}, which needs no key.`);
  const cloud = CLOUD_CREDENTIALS[info.provider];
  if (cloud) {
    const found = cloud.names.find((variable) => env[variable]?.trim());
    return found
      ? readiness('authenticated', `${uses}, with the ${cloud.cloud} credentials in ${found}.`)
      : readiness(
          'unconfirmed',
          `${uses}, with no ${cloud.cloud} credentials in its environment; they may come from a file or the machine's role, which this check doesn't read. Recheck tries them with one request.`
        );
  }
  const name = PROVIDER_KEYS[info.provider];
  if (!name)
    return readiness(
      'unconfirmed',
      `${uses}. This check doesn't know where that provider keeps its login, so it can't confirm it. Recheck tries it with one request.`
    );
  if (info.provider === 'openai' && (env.OPENAI_HOST?.trim() || info.setting('OPENAI_HOST')))
    return readiness('authenticated', `${uses}, at the endpoint in OPENAI_HOST.`);
  if (env[name]?.trim())
    return readiness('authenticated', `${uses}, with the ${name} it was given.`);
  if (secrets !== null && secretsHold(secrets, name))
    return readiness('authenticated', `${uses}, with the ${name} in Goose's secrets.yaml.`);
  if (truthy(env.GOOSE_DISABLE_KEYRING) || truthy(info.setting('GOOSE_DISABLE_KEYRING')))
    return readiness(
      'unauthenticated',
      `Goose uses ${info.provider} but has no ${name}: set it in the environment, or run ${GOOSE_LOGIN} on this device.`
    );
  return readiness(
    'unconfirmed',
    `${uses}, with its ${name} in neither the environment nor secrets.yaml, so it is in the system keyring or missing; this check can't read the keyring. Recheck tries it with one request. Or run ${GOOSE_LOGIN} on this device.`
  );
}

/**
 * Goose has no account: it is ready once a provider, a model and that
 * provider's key are set. `initialize` offers the same `goose-provider`
 * method either way, so the handshake cannot tell. `goose info -v` resolves
 * the provider and model without a model call.
 */
export async function checkGooseSignIn({
  binaryPath,
  cwd,
  env,
}: SignInCheckInput): Promise<ProviderReadiness> {
  let output: string;
  try {
    output = (
      await execProvider(binaryPath, ['info', '-v'], {
        cwd,
        env,
        timeout: 15000,
        maxBuffer: 1024 * 1024,
      })
    ).stdout;
  } catch (error) {
    output = commandOutput(error);
  }
  const info = parseGooseInfo(output);
  if ('status' in info) return info;
  const secrets = info.configDir ? await optionalText(join(info.configDir, 'secrets.yaml')) : null;
  return gooseKeyReadiness(info, env, secrets);
}

const GOOSE_TEST_PROMPT = 'Reply with the word OK and nothing else.';
/** What Goose 1.62 says when it stops before a turn for want of its provider's credentials. */
const NO_CREDENTIALS = /Failed to load \w+ credentials|Configuration value not found/i;
const GOOSE_TEST_PROMPT_TIMEOUT_MS = 45_000;

/**
 * Reads what `goose run --output-format json` printed: its banner, then one
 * JSON document with the messages and a `status`. A provider's refusal is an
 * `error` content of kind `authentication`; any other error is not taken for
 * a sign-out.
 */
export function parseGooseRunReply(stdout: string, stderr: string): ProviderReadiness {
  const start = stdout.search(/^\{/m);
  let run: {
    messages?: Array<{ role?: unknown; content?: Array<Record<string, unknown>> }>;
    metadata?: { status?: unknown };
  };
  try {
    run = JSON.parse(start < 0 ? '' : stdout.slice(start)) as typeof run;
  } catch {
    // Goose stops before any turn when it can't load its provider's credentials.
    const stopped = /^\s*error: (?:Error )?(.+)$/m.exec(`${stdout}\n${stderr}`)?.[1]?.trim();
    if (stopped && NO_CREDENTIALS.test(stopped))
      return readiness(
        'unauthenticated',
        `Goose could not start a test prompt: ${stopped.slice(0, 300)}`
      );
    const said = lastLine(stderr) || lastLine(stdout);
    return readiness(
      'unknown',
      `Goose did not answer the test prompt as this check expects${said ? ` ("${said.slice(0, 200)}")` : ''}. It may be a version this check does not know.`
    );
  }
  const errors = (run.messages ?? [])
    .flatMap((message) => message.content ?? [])
    .filter((content) => content.type === 'error');
  const refused = errors.find((content) => content.kind === 'authentication');
  if (refused)
    return readiness(
      'unauthenticated',
      `Goose could not answer a test prompt: ${String(refused.message ?? '')
        .split('\n')[0]
        ?.replace(/^Ran into this error:\s*/, '')}`
    );
  if (run.metadata?.status === 'completed' && errors.length === 0)
    return readiness('authenticated', 'Signed in, and answered a test prompt.');
  const said = String(errors[0]?.message ?? lastLine(stderr))
    .split('\n')[0]
    ?.replace(/^Ran into this error:\s*/, '');
  return readiness(
    'unknown',
    `Goose could not answer a test prompt${said ? ` ("${said.slice(0, 200)}")` : ''}.`
  );
}

/**
 * Sends Goose one short prompt in chat mode (no tools), with no session
 * saved and no extensions of the person's loaded, and reads whether its
 * provider answered. It costs a request, so it is for a login given or
 * rechecked, never a periodic check.
 */
export async function verifyGooseSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  const dir = await mkdtemp(join(tmpdir(), 'goose-test-prompt-'));
  try {
    let stdout: string;
    let stderr: string;
    try {
      ({ stdout, stderr } = await execProvider(
        input.binaryPath,
        [
          'run',
          '--no-session',
          '--no-profile',
          '--max-turns',
          '1',
          '--output-format',
          'json',
          '-t',
          GOOSE_TEST_PROMPT,
        ],
        {
          cwd: dir,
          env: { ...input.env, GOOSE_MODE: 'chat' },
          timeout: GOOSE_TEST_PROMPT_TIMEOUT_MS,
          maxBuffer: 4 * 1024 * 1024,
        }
      ));
    } catch (error) {
      ({ stdout, stderr } = commandOutputs(error));
    }
    return parseGooseRunReply(stdout, stderr);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}
