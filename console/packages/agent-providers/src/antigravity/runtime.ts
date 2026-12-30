import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { basename, dirname, join, isAbsolute } from 'node:path';
import type { AcpLaunch, AcpLaunchInput } from '../acp/hooks';
import {
  BAIC_MANAGEMENT_URL,
  BAIC_MANAGEMENT_URL_VARIABLE,
  BAIC_URL_VARIABLES,
  nodeFollowsProxySettings,
  reachesGoogleThroughProxy,
  startModelCatalogRelay,
} from './model-catalog-relay';

/** The command that signs Google's Antigravity CLI in for its ACP server. */
export const AGY_LOGIN = 'agy acp --login';

export const ANTIGRAVITY_SIGN_IN = `Sign in to Antigravity on the execution host with ${AGY_LOGIN}, or set GEMINI_API_KEY to a Gemini API key, which Switch signs each session in with.`;

/** How a retired Switch wrapper install is signed in: it keeps a profile of its own. */
/** The command that signs a retired Switch wrapper install in, into its own profile. */
export const LEGACY_ANTIGRAVITY_LOGIN = 'antigravity-acp --login';

export const LEGACY_ANTIGRAVITY_SIGN_IN = `Sign in to Antigravity ACP on the execution host with ${LEGACY_ANTIGRAVITY_LOGIN}, or install Google’s agy CLI and sign in with ${AGY_LOGIN}.`;

/**
 * Whether `binaryPath` is the ACP runtime Switch Console used to install
 * (`antigravity-acp`, the launcher around Google's `agy_acp_server.par`)
 * rather than Google's own `agy` CLI. Those installs keep working, in their
 * own profile, until the machine has `agy`.
 */
export function isLegacyAntigravityRuntime(binaryPath: string): boolean {
  const name = basename(binaryPath.replaceAll('\\', '/')).toLowerCase();
  return name.startsWith('antigravity-acp') || name.startsWith('agy_acp_server');
}

/** The command that signs in the Antigravity runtime at `binaryPath`. */
export function antigravityLoginCommand(binaryPath: string): string {
  return isLegacyAntigravityRuntime(binaryPath) ? LEGACY_ANTIGRAVITY_LOGIN : AGY_LOGIN;
}

/**
 * Whether `binaryPath` is the Antigravity IDE's command-line launcher, which
 * opens the editor (and would take `acp` for a folder to open) rather than
 * serving ACP.
 */
function isAntigravityIdeLauncher(binaryPath: string): boolean {
  const name = basename(binaryPath.replaceAll('\\', '/')).toLowerCase();
  return /^antigravity(\.(exe|cmd|bat))?$/.test(name);
}

/** The Gemini home a legacy Antigravity ACP server runs with: its sign-in and settings live under it. */
export function antigravityProfile(env: Record<string, string>): string {
  return (
    env.GEMINI_HOME || join(env.HOME || homedir(), '.local', 'state', 'switch', 'antigravity-acp')
  );
}

/**
 * Whether a legacy profile holds a consumer sign-in: the token file `--login`
 * writes, with a refresh token in it. Antigravity ACP 1.3 lists every sign-in
 * method in `initialize` whether or not one is in use, so the handshake no
 * longer says; the token itself is checked when a session signs in with it.
 */
export async function antigravitySignedIn(profile: string): Promise<boolean> {
  let text: string;
  try {
    text = await readFile(join(profile, 'antigravity-acp', 'acp_token.json'), 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
    throw error;
  }
  try {
    const token = JSON.parse(text) as Record<string, unknown> | null;
    return typeof token?.refresh_token === 'string' && token.refresh_token.length > 0;
  } catch {
    return false;
  }
}

/**
 * Whether agy signs in with Google application-default credentials, as a
 * Vertex AI login has it do: `AGY_ADC_AUTH`, read as Go reads a boolean.
 */
export function signsInWithAdc(env: Record<string, string>): boolean {
  return /^(1|t|T|true|TRUE|True)$/.test(env.AGY_ADC_AUTH ?? '');
}

/** What a Vertex AI session's model catalog relay reports as it runs. */
export interface ModelCatalogReports {
  /** Google refused agy's live model catalog, so agy uses the one built into it. */
  refused(): void;
  /** The relay itself failed after it started. */
  failed(error: Error): void;
  /** agy runs without the relay, for `reason`. */
  skipped(reason: string): void;
}

/** Model catalog reports written to the host's log. */
export function loggedModelCatalogReports(env: Record<string, string>): ModelCatalogReports {
  const project = env.GOOGLE_CLOUD_PROJECT;
  return {
    refused: () =>
      console.warn(
        `Google refused Antigravity's model catalog request${project ? ` for Vertex AI project ${project}` : ''}: the account may not use the project (serviceusage.services.use, which roles/serviceusage.serviceUsageConsumer grants). Antigravity uses the model list built into agy.`
      ),
    failed: (error) => console.error(`Antigravity's model catalog relay failed: ${error.message}`),
    skipped: (reason) =>
      console.warn(
        `Antigravity runs without Switch's model catalog relay: ${reason}. If Google refuses agy's model list${project ? ` for Vertex AI project ${project}` : ''}, agy has no models until the account gets roles/serviceusage.serviceUsageConsumer there.`
      ),
  };
}

/**
 * How Antigravity runs. Google's `agy` serves ACP as `agy acp`, with the
 * user's own profile and sign-in; signed in through Vertex AI, its model
 * catalog calls go through a relay (`startModelCatalogRelay`) that lives as
 * long as the process and reports to the host's log. A legacy
 * `antigravity-acp` runs in its own profile directory, set up for OAuth on
 * first use, and is killed when it prints a sign-in link instead of answering.
 */
export function antigravityLaunch(input: AcpLaunchInput): Promise<AcpLaunch> {
  return launchAntigravity(input, loggedModelCatalogReports(input.env));
}

/**
 * `agy acp`'s arguments for an agent's terminal sandbox setting, `"true"` or
 * `"false"`: `--sandbox` or `--sandbox=false` (agy 1.5.21 and 1.6.6 start
 * with either), and nothing when it is unset, which leaves agy's own settings
 * to decide.
 */
function sandboxArgs(sandbox: string | undefined): string[] {
  if (sandbox === undefined) return [];
  if (sandbox === 'true') return ['--sandbox'];
  if (sandbox === 'false') return ['--sandbox=false'];
  throw new Error(`Antigravity's terminal sandbox setting is '${sandbox}', not true or false.`);
}

/** `antigravityLaunch`, with the model catalog relay reporting to `reports`. */
export async function launchAntigravity(
  input: AcpLaunchInput,
  reports: ModelCatalogReports
): Promise<AcpLaunch> {
  if (isAntigravityIdeLauncher(input.binaryPath))
    throw new Error(
      'The selected executable is the Antigravity IDE launcher, which does not serve ACP. Install Google’s agy CLI and select it in provider setup.'
    );
  if (!isLegacyAntigravityRuntime(input.binaryPath)) {
    const env = { ...input.env, BROWSER: 'false' };
    // agy lists the skills in `<dir>/.agents/skills` of a folder added to
    // its workspace (`skillsDirLayout`; checked live with agy 1.5.29).
    const args = [
      'acp',
      ...(input.skillsDir ? ['--add-dir', dirname(dirname(input.skillsDir))] : []),
      ...sandboxArgs(input.settings?.sandbox),
    ];
    if (!signsInWithAdc(input.env) || BAIC_URL_VARIABLES.some((name) => input.env[name]))
      return { command: input.binaryPath, args, env };
    if (reachesGoogleThroughProxy(input.env) && !nodeFollowsProxySettings()) {
      reports.skipped(
        `agy reaches Google through a proxy (HTTPS_PROXY), and Node ${process.versions.node} cannot send the relay's calls through one; Node 22.21, 24.5 or later can`
      );
      return { command: input.binaryPath, args, env };
    }
    const relay = await startModelCatalogRelay({
      upstream: BAIC_MANAGEMENT_URL,
      env: input.env,
      onRefused: reports.refused,
      onError: reports.failed,
    });
    return {
      command: input.binaryPath,
      args,
      env: { ...env, [BAIC_MANAGEMENT_URL_VARIABLE]: relay.url },
      cleanup: relay.close,
    };
  }
  if (input.settings?.sandbox)
    throw new Error(
      'The agent sets Antigravity’s terminal sandbox, which only Google’s agy CLI takes. Install agy, or clear the setting.'
    );
  const profile = antigravityProfile(input.env);
  // Antigravity ACP up to 1.1 reads its settings at the profile's root; 1.3
  // reads them beside its token, in `antigravity-acp/`. Without the auth type
  // recorded, a signed-in profile answers `initialize` as signed out.
  for (const directory of [profile, join(profile, 'antigravity-acp')]) {
    await mkdir(directory, { recursive: true, mode: 0o700 });
    await writeFile(
      join(directory, 'settings.json'),
      JSON.stringify({ auth: { type: 'oauth-personal' } }),
      { mode: 0o600, flag: 'wx' }
    ).catch((error: NodeJS.ErrnoException) => {
      if (error.code !== 'EEXIST') throw error;
    });
  }
  const raw = basename(input.binaryPath).startsWith('agy_acp_server');
  return {
    command: input.binaryPath,
    args: raw && process.platform === 'linux' ? ['--uid='] : [],
    env: {
      ...input.env,
      GEMINI_HOME: profile,
      AGY_ACP_FORCE_FILE_STORAGE: '1',
      PYTHONUNBUFFERED: '1',
      BROWSER: 'false',
      ...(raw && isAbsolute(input.binaryPath)
        ? { ANTIGRAVITY_HARNESS_PATH: join(dirname(input.binaryPath), 'localharness_external') }
        : {}),
    },
    rejectOutputLine: (line) =>
      line.includes('Open the following link to authenticate the ACP server:')
        ? LEGACY_ANTIGRAVITY_SIGN_IN
        : undefined,
  };
}
