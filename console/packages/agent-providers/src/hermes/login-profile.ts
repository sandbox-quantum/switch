import { createHash } from 'node:crypto';
import { chmod, mkdir, readFile, rm } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join } from 'node:path';
import { stringify } from 'yaml';
import { writeFileReplacing } from '../host/replace-file';
import type { ModelProvider } from '../model-key-login';
import { execProvider } from '../provider-process';

/**
 * Hermes on a model provider's key given through Switch (a `model-key`
 * login). Hermes reads its provider and model from `config.yaml` and its keys
 * from `.env` in its home, and loads that `.env` over the environment it was
 * started with, so a key in the environment loses to one in the person's own
 * `.env`. Its turns also run in a gateway daemon that a session starts and
 * that outlives it, one per Hermes home (its profiles included), frozen with
 * the environment of whichever session started it. So each launch writes the
 * login into a Hermes home of the agent's own, `config.yaml` and `.env`, and
 * starts Hermes on it (`prepareHermesProfile`); the daemon reads both again
 * for every session, so a login given or changed while it runs is used at
 * once (checked with Hermes 1.0.0):
 *
 * - On a machine of the person's own, a profile of their Hermes home
 *   (`<Hermes home>/profiles/<name>`), which shares the home's install; the
 *   person's own setup is left as it is.
 * - On a Switch Cloud box, a home of the agent's own (`HERMES_OWN_HOME`), and
 *   so a daemon of its own: Bedrock's runtime endpoint, the gateway, can only
 *   be given to AWS's SDK in the environment, which a daemon shared with
 *   another agent, or started before the login, would not have. A daemon
 *   started on another login's environment is stopped first.
 *
 * The login's environment carries the route (`HERMES_LOGIN_ROUTE`, JSON:
 * Hermes' provider, the model, an endpoint or region, and the variable the
 * key is in) and the key itself; the agent's own profile is named by
 * `HERMES_PROFILE`, which every agent gets (the runtime's
 * `agentEnvironment`), so a launch with the login withdrawn takes the key
 * back out of the profile.
 */
export const HERMES_LOGIN_ROUTE = 'SWITCH_HERMES_LOGIN';
export const HERMES_PROFILE = 'SWITCH_HERMES_PROFILE';
export const HERMES_OWN_HOME = 'SWITCH_HERMES_HOME';

/** The model providers Hermes runs on with a key given through Switch, as offered. */
export const HERMES_MODEL_PROVIDERS = ['anthropic', 'openai', 'amazon-bedrock'] as const;
export type HermesModelProvider = (typeof HERMES_MODEL_PROVIDERS)[number];

export function isHermesModelProvider(provider: ModelProvider): provider is HermesModelProvider {
  return (HERMES_MODEL_PROVIDERS as readonly string[]).includes(provider);
}

/** Hermes' own provider for each, as `model.provider` names it. */
const HERMES_PROVIDERS: Readonly<Record<HermesModelProvider, string>> = {
  anthropic: 'anthropic',
  openai: 'openai-api',
  'amazon-bedrock': 'bedrock',
};

/** The variable each model provider's key is read from. */
export const HERMES_KEYS: Readonly<Record<HermesModelProvider, string>> = {
  anthropic: 'ANTHROPIC_API_KEY',
  openai: 'OPENAI_API_KEY',
  'amazon-bedrock': 'AWS_BEARER_TOKEN_BEDROCK',
};

/** A login's route, as `HERMES_LOGIN_ROUTE` carries it. */
export type HermesRoute = {
  provider: string;
  model: string;
  /** Where Hermes calls the model provider, where it isn't the provider's own host. */
  baseUrl?: string;
  /** Amazon Bedrock's region. */
  region?: string;
  /** The variable holding the key. */
  key: string;
};

const PRINTABLE = /^[\x21-\x7e]+$/;
const KNOWN_KEYS = new Set(Object.values(HERMES_KEYS));
const KNOWN_PROVIDERS = new Set(Object.values(HERMES_PROVIDERS));

/** The route in `HERMES_LOGIN_ROUTE`: null when unset or blank, `invalid` when it is not one Switch writes. */
export function parseHermesRoute(text: string | undefined): HermesRoute | null | 'invalid' {
  if (!text?.trim()) return null;
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return 'invalid';
  }
  if (typeof value !== 'object' || value === null) return 'invalid';
  const { provider, model, baseUrl, region, key } = value as Record<string, unknown>;
  if (typeof provider !== 'string' || !KNOWN_PROVIDERS.has(provider)) return 'invalid';
  if (typeof key !== 'string' || !KNOWN_KEYS.has(key)) return 'invalid';
  if (typeof model !== 'string' || !PRINTABLE.test(model)) return 'invalid';
  if (region !== undefined && (typeof region !== 'string' || !PRINTABLE.test(region)))
    return 'invalid';
  if (baseUrl !== undefined) {
    try {
      if (typeof baseUrl !== 'string' || !/^https?:$/.test(new URL(baseUrl).protocol))
        return 'invalid';
    } catch {
      return 'invalid';
    }
  }
  return {
    provider,
    model,
    key,
    ...(typeof baseUrl === 'string' ? { baseUrl } : {}),
    ...(typeof region === 'string' ? { region } : {}),
  };
}

/**
 * Hermes' environment for a model provider's key: the route, and the key in
 * its own variable, the other providers' keys blank. For Amazon Bedrock also
 * the region, where AWS's SDK reads it, and on a Switch Cloud box the
 * gateway as Bedrock's runtime endpoint, with the instance role never tried.
 */
export function hermesModelEnvironment(login: {
  provider: HermesModelProvider;
  key: string;
  model: string;
  baseUrl?: string | undefined;
  region?: string | undefined;
  /** A Switch Cloud box's provider gateway, for Amazon Bedrock. */
  bedrockEndpoint?: string | undefined;
  /** On a Switch Cloud box, a Hermes home of the agent's own (`HERMES_OWN_HOME`). */
  ownHome?: string | undefined;
}): Record<string, string> {
  const key = HERMES_KEYS[login.provider];
  const route: HermesRoute = {
    provider: HERMES_PROVIDERS[login.provider],
    model: login.model,
    key,
    ...(login.baseUrl ? { baseUrl: login.baseUrl } : {}),
    ...(login.provider === 'amazon-bedrock' ? { region: login.region ?? '' } : {}),
  };
  return {
    ...Object.fromEntries(Object.values(HERMES_KEYS).map((name) => [name, ''])),
    [key]: login.key,
    ...(login.provider === 'amazon-bedrock' ? { AWS_REGION: login.region ?? '' } : {}),
    ...(login.bedrockEndpoint
      ? {
          AWS_ENDPOINT_URL_BEDROCK_RUNTIME: login.bedrockEndpoint,
          AWS_EC2_METADATA_DISABLED: 'true',
        }
      : {}),
    ...(login.ownHome ? { [HERMES_OWN_HOME]: login.ownHome } : {}),
    [HERMES_LOGIN_ROUTE]: JSON.stringify(route),
  };
}

/** The profile an agent's login goes in, named after its own state folder. */
export function hermesProfileName(agentStateRoot: string): string {
  return `switch-${createHash('sha256').update(agentStateRoot).digest('hex').slice(0, 12)}`;
}

/** A profile only Switch writes. */
const SWITCH_PROFILE = /^switch(-[0-9a-f]{12})?$/;

/** The Hermes home profiles live under: the machine's own, or the root of the profile it names. */
function hermesRoot(env: Record<string, string>): string {
  const configured = env.HERMES_HOME?.trim();
  if (!configured) return join(env.HOME?.trim() || homedir(), '.hermes');
  return basename(dirname(configured)) === 'profiles' ? dirname(dirname(configured)) : configured;
}

/**
 * What of a launch's environment a Hermes daemon keeps for good: the route,
 * and the AWS settings its SDK reads only from the environment.
 */
const DAEMON_ENVIRONMENT = [
  'AWS_REGION',
  'AWS_ENDPOINT_URL_BEDROCK_RUNTIME',
  'AWS_EC2_METADATA_DISABLED',
];
/** Where a home of the agent's own records the environment its daemon was last started for. */
const LAUNCH_STAMP = '.switch-launch';

async function readOptional(path: string): Promise<string | null> {
  try {
    return await readFile(path, 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
}

/** One `.env` line: Hermes reads it as dotenv does. */
const dotenvLine = (name: string, value: string) => `${name}=${JSON.stringify(value)}\n`;

/**
 * Hermes' environment for a launch: with a login given, its profile written
 * (`config.yaml` with the provider and model, `.env` with the key and an
 * OpenAI endpoint, both readable by the agent's user alone) and Hermes
 * started on it, without the key in the environment its daemon is frozen
 * with. With none, the person's own Hermes setup, and the key of one
 * withdrawn since taken out of the agent's profile.
 */
export async function prepareHermesProfile(
  env: Record<string, string>,
  binaryPath: string
): Promise<Record<string, string>> {
  const route = parseHermesRoute(env[HERMES_LOGIN_ROUTE]);
  const name = env[HERMES_PROFILE]?.trim() || 'switch';
  if (!SWITCH_PROFILE.test(name)) throw new Error(`${name} is not a Hermes profile Switch writes.`);
  const own = env[HERMES_OWN_HOME]?.trim();
  if (own && !isAbsolute(own)) throw new Error(`${own} is not an absolute path.`);
  const profile = own && route !== null ? own : join(hermesRoot(env), 'profiles', name);
  if (route === 'invalid')
    throw new Error(
      'The model provider login Switch gave Hermes names a route this version of Switch does not read. Give the login again.'
    );
  if (route === null) {
    if (env[HERMES_PROFILE]) await rm(join(profile, '.env'), { force: true });
    return env;
  }
  const value = env[route.key] ?? '';
  if (!value)
    throw new Error(
      `Hermes was given a ${route.provider} route through Switch, but not its key. Give the login again.`
    );
  await mkdir(profile, { recursive: true, mode: 0o700 });
  if (process.platform !== 'win32') await chmod(profile, 0o700);
  await writeFileReplacing(
    join(profile, 'config.yaml'),
    stringify({
      model: {
        provider: route.provider,
        default: route.model,
        ...(route.baseUrl ? { base_url: route.baseUrl } : {}),
      },
      ...(route.region ? { bedrock: { region: route.region } } : {}),
    })
  );
  await writeFileReplacing(
    join(profile, '.env'),
    dotenvLine(route.key, value) +
      (route.provider === 'openai-api' && route.baseUrl
        ? dotenvLine('OPENAI_BASE_URL', route.baseUrl)
        : '')
  );
  const launched: Record<string, string> = { ...env, HERMES_HOME: profile };
  delete launched[route.key];
  if (own) await stopStaleDaemon(profile, launched, binaryPath);
  return launched;
}

/**
 * Stops the daemon of an agent's own Hermes home when it was started for
 * another environment than this launch's (another login, or none), so the
 * session this launch starts brings up one with its own. `hermes gateway
 * stop` stops the home's daemon whether or not one runs.
 */
async function stopStaleDaemon(
  home: string,
  env: Record<string, string>,
  binaryPath: string
): Promise<void> {
  const stamp = JSON.stringify([
    env[HERMES_LOGIN_ROUTE] ?? '',
    ...DAEMON_ENVIRONMENT.map((name) => env[name] ?? ''),
  ]);
  const path = join(home, LAUNCH_STAMP);
  if ((await readOptional(path)) === stamp) return;
  try {
    await execProvider(binaryPath, ['gateway', 'stop'], { cwd: home, env, timeout: 60_000 });
  } catch {
    // No daemon to stop: the next session starts one on this environment.
  }
  await writeFileReplacing(path, stamp);
}
