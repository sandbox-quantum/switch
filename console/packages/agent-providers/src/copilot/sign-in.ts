import { rm } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { parse, type ParseError } from 'jsonc-parser/lib/esm/main.js';
import { parse as parseYaml } from 'yaml';
import { optionalText } from '../host/provider-home';
import { execProvider } from '../provider-process';
import {
  commandOutputs,
  lastLine,
  loginWontHelp,
  readiness,
  signInWith,
  type ProviderReadiness,
  type SignInCheckInput,
} from '../readiness';

export const COPILOT_LOGIN = 'copilot login';

const SIGN_IN_ELSEWHERE = `${signInWith(COPILOT_LOGIN)} Or sign in with the GitHub CLI (gh auth login), give it a token in COPILOT_GITHUB_TOKEN, or a model provider of your own in COPILOT_PROVIDER_BASE_URL and COPILOT_MODEL, or in its providers.json.`;

/** The token Switch's key form asks for, said to whoever gave one Copilot refused. */
const VALID_TOKEN =
  'Give it a fine-grained GitHub personal access token with the Copilot Requests permission.';
const TOKEN_REFUSED = `GitHub Copilot didn't accept the token it was given. ${VALID_TOKEN}`;
const CLASSIC_TOKEN = `GitHub Copilot doesn't take a classic personal access token (ghp_…). ${VALID_TOKEN}`;

interface CopilotAccount {
  host?: unknown;
  login?: unknown;
}

/** Copilot CLI's configuration directory: `COPILOT_HOME`, else `~/.copilot`. */
function copilotHome(env: Record<string, string>): string {
  return env.COPILOT_HOME || join(env.HOME || homedir(), '.copilot');
}

/**
 * The token `config.json` holds for the account named `<host>:<login>`, or
 * null where it holds none (the token is in the system keychain, or was not
 * saved at all).
 */
export function savedCopilotToken(config: Record<string, unknown>, account: string): string | null {
  const entry = (camel: string, snake: string): unknown => {
    const map = config[camel] ?? config[snake];
    return map && typeof map === 'object' ? (map as Record<string, unknown>)[account] : undefined;
  };
  const current = entry('authTokens', 'auth_tokens');
  const older = entry('copilotTokens', 'copilot_tokens');
  const token =
    current && typeof current === 'object' ? (current as { token?: unknown }).token : older;
  return typeof token === 'string' && token.trim() ? token.trim() : null;
}

/**
 * Reads the login `copilot login` recorded in Copilot CLI's `config.json`:
 * the last account signed in, while it is still among the accounts signed
 * in. The file starts with `//` comments, and Copilot reads its keys in
 * either case (`lastLoggedInUser` or `last_logged_in_user`). The token is
 * kept in the system credential store (service `copilot-cli`, account
 * `<host>:<login>`), or in this file under the same name where
 * `storeTokenPlaintext` is set in `settings.json` or the person agreed to it:
 * `authTokens["<host>:<login>"].token` (1.0.124), or `copilotTokens` in
 * older releases. A token in the credential store cannot be read here, so
 * that login is unconfirmed: likely there, but only a request with it can tell.
 */
export function parseCopilotConfig(text: string | null, path: string): ProviderReadiness {
  if (text === null) return readiness('unauthenticated', SIGN_IN_ELSEWHERE);
  const errors: ParseError[] = [];
  const config: unknown = parse(text, errors, { allowTrailingComma: true });
  if (errors.length || !config || typeof config !== 'object' || Array.isArray(config))
    return readiness('unknown', `Could not read the Copilot CLI sign-in: ${path} is not JSON.`);
  const field = (camel: string, snake: string): unknown =>
    (config as Record<string, unknown>)[camel] ?? (config as Record<string, unknown>)[snake];
  const last = field('lastLoggedInUser', 'last_logged_in_user') as CopilotAccount | undefined;
  const signedIn = field('loggedInUsers', 'logged_in_users');
  if (
    typeof last?.host !== 'string' ||
    typeof last.login !== 'string' ||
    !last.login ||
    !Array.isArray(signedIn) ||
    !signedIn.some(
      (user: CopilotAccount | null) => user?.host === last.host && user?.login === last.login
    )
  )
    return readiness('unauthenticated', SIGN_IN_ELSEWHERE);
  const token = savedCopilotToken(config as Record<string, unknown>, `${last.host}:${last.login}`);
  if (token) return readiness('authenticated', `Signed in to ${last.host} as ${last.login}.`);
  return readiness(
    'unconfirmed',
    `Copilot CLI is signed in to ${last.host} as ${last.login}, with its token in the system keychain, which this check can't read. Recheck tries it with one request. If its sessions fail, run ${COPILOT_LOGIN} on this device.`
  );
}

/** The GitHub host Copilot signs in to: COPILOT_GH_HOST, else GH_HOST, else github.com, as a bare host. */
export function copilotGitHubHost(env: Record<string, string>): string {
  const named = env.COPILOT_GH_HOST?.trim() || env.GH_HOST?.trim() || 'github.com';
  return named
    .replace(/^https?:\/\//i, '')
    .replace(/\/.*$/, '')
    .toLowerCase();
}

/**
 * The GitHub CLI's configuration folder, where its `hosts.yml` lists the
 * accounts signed in: GH_CONFIG_DIR, else `$XDG_CONFIG_HOME/gh`, else
 * `%AppData%\GitHub CLI` on Windows and `~/.config/gh` elsewhere. Copilot CLI
 * 1.0.124 looks for the same file before it asks `gh auth token` for a token.
 */
function ghConfigDir(env: Record<string, string>, platform: NodeJS.Platform): string {
  if (env.GH_CONFIG_DIR?.trim()) return env.GH_CONFIG_DIR;
  if (env.XDG_CONFIG_HOME?.trim()) return join(env.XDG_CONFIG_HOME, 'gh');
  if (platform === 'win32' && env.APPDATA?.trim()) return join(env.APPDATA, 'GitHub CLI');
  return join(env.HOME || homedir(), '.config', 'gh');
}

/**
 * What the GitHub CLI's `hosts.yml` says of `host`: the account signed in
 * there, and whether its token is in the file (`gh auth login
 * --insecure-storage`) rather than the system keychain. Null when it names no
 * account there. Only the file is read: nothing asks `gh`, which would read
 * the keychain.
 */
export function ghSignIn(
  text: string | null,
  host: string
): { user: string; tokenInFile: boolean } | null {
  if (text === null) return null;
  let hosts: unknown;
  try {
    hosts = parseYaml(text);
  } catch {
    return null;
  }
  if (!hosts || typeof hosts !== 'object' || Array.isArray(hosts)) return null;
  const entry = Object.entries(hosts as Record<string, unknown>).find(
    ([name]) => name.toLowerCase() === host
  )?.[1] as { user?: unknown; users?: unknown; oauth_token?: unknown } | undefined;
  if (!entry || typeof entry !== 'object') return null;
  const users =
    entry.users && typeof entry.users === 'object' && !Array.isArray(entry.users)
      ? (entry.users as Record<string, { oauth_token?: unknown } | null>)
      : {};
  const user =
    typeof entry.user === 'string' && entry.user.trim() ? entry.user.trim() : Object.keys(users)[0];
  if (!user) return null;
  const token = (value: unknown) => typeof value === 'string' && value.trim() !== '';
  return { user, tokenInFile: token(entry.oauth_token) || token(users[user]?.oauth_token) };
}

/**
 * The models Copilot's providers file (`COPILOT_PROVIDERS_CONFIG`, else
 * `providers.json` in its home) sets up, as Copilot names them:
 * `<provider>/<model id>`. It runs on one with no GitHub sign-in, once one
 * is chosen (`chosenCopilotModel`). A JSON object with a `providers` list and
 * a `models` list whose entries name a listed provider. Null when the file is
 * not there, and why not where it can't be used.
 */
export function parseCopilotProviders(
  text: string | null
): { models: string[] } | { problem: string } | null {
  if (text === null) return null;
  let file: unknown;
  try {
    file = JSON.parse(text);
  } catch {
    return { problem: 'it is not valid JSON' };
  }
  if (!file || typeof file !== 'object' || Array.isArray(file))
    return { problem: 'it is not a JSON object' };
  const list = (name: string) => {
    const value = (file as Record<string, unknown>)[name];
    return Array.isArray(value)
      ? value.filter((each): each is Record<string, unknown> => each && typeof each === 'object')
      : [];
  };
  const providers = new Set(
    list('providers').flatMap((each) => (typeof each.name === 'string' ? [each.name] : []))
  );
  const models = list('models').flatMap((each) =>
    typeof each.id === 'string' && typeof each.provider === 'string' && providers.has(each.provider)
      ? [`${each.provider}/${each.id}`]
      : []
  );
  if (models.length === 0) return { problem: 'it names no provider with a model' };
  return { models };
}

/**
 * The model Copilot starts on with nothing else naming one: COPILOT_MODEL,
 * else the `model` its settings.json saved (`/model`). Null for neither. A
 * session Switch starts on a model of the agent's own is put on that one.
 */
async function chosenCopilotModel(env: Record<string, string>): Promise<string | null> {
  if (env.COPILOT_MODEL?.trim()) return env.COPILOT_MODEL.trim();
  const text = await optionalText(join(copilotHome(env), 'settings.json'));
  if (text === null) return null;
  const settings: unknown = parse(text, [], { allowTrailingComma: true });
  const model = (settings as { model?: unknown } | null)?.model;
  return typeof model === 'string' && model.trim() ? model.trim() : null;
}

/**
 * What Copilot does with its providers file at `path`: runs on it when a
 * model it sets up is chosen. Otherwise, with no GitHub sign-in to fall back
 * on, it exits ("No supported model available", 1.0.124), unless the agent
 * has one of them as its own model, which a machine's check can't know: so
 * that reads unconfirmed, saying what to choose.
 */
async function onProvidersFile(
  env: Record<string, string>,
  path: string,
  models: string[]
): Promise<ProviderReadiness> {
  const chosen = await chosenCopilotModel(env);
  if (chosen && models.includes(chosen))
    return readiness(
      'authenticated',
      `Runs on ${chosen} from the model providers in ${path}, with no GitHub sign-in.`
    );
  return readiness(
    'unconfirmed',
    `${path} sets up ${models.join(', ')}, which Copilot runs on with no GitHub sign-in only once one is chosen: give the agent one of them as its model, set COPILOT_MODEL, or choose it with /model in Copilot.`
  );
}

/** Copilot's offline switch, read as Copilot reads a yes. */
function offline(env: Record<string, string>): boolean {
  return /^(1|true|yes|on|y)$/i.test(env.COPILOT_OFFLINE?.trim() ?? '');
}

/**
 * Whether Copilot CLI can make model calls with what a session is given, in
 * the order it decides (1.0.124):
 *
 * - a providers file COPILOT_PROVIDERS_CONFIG names, which wins over the
 *   variables below;
 * - offline, the GHES model provider in COPILOT_PROVIDER_GHES_HOST and
 *   COPILOT_PROVIDER_GHES_TOKEN;
 * - a custom model provider in COPILOT_PROVIDER_BASE_URL;
 * - COPILOT_GITHUB_TOKEN;
 * - the login `copilot login` saved;
 * - the models saved in its own `providers.json`, which it runs on with no
 *   GitHub sign-in once one of them is chosen (COPILOT_MODEL, or `model` in
 *   its settings.json; checked live with 1.0.124, which otherwise exits
 *   "No supported model available");
 * - a GitHub CLI sign-in (`gh auth login`) to the same host, whose token it
 *   asks `gh` for.
 *
 * Copilot also takes GH_TOKEN and GITHUB_TOKEN, but a session is not given
 * them (see `inheritEnv`), so they count for nothing here. Nothing is
 * started, so nothing signs in and no session is added to Copilot's own list,
 * and only files are read: a token in the system keychain is never read.
 */
export async function checkCopilotSignIn({ env }: SignInCheckInput): Promise<ProviderReadiness> {
  const named = env.COPILOT_PROVIDERS_CONFIG?.trim();
  if (named) {
    const providers = parseCopilotProviders(await optionalText(named));
    if (providers && 'models' in providers) {
      const onFile = await onProvidersFile(env, named, providers.models);
      // With no model chosen it still signs in to GitHub where it can.
      if (onFile.status === 'authenticated') return onFile;
    } else
      // Copilot refuses to start on a providers file it was pointed at and can't read.
      return loginWontHelp(
        readiness(
          'unconfigured',
          `COPILOT_PROVIDERS_CONFIG names ${named}, which Copilot can't use: ${providers ? providers.problem : 'there is no such file'}.`
        )
      );
  }
  if (
    offline(env) &&
    env.COPILOT_PROVIDER_GHES_HOST?.trim() &&
    env.COPILOT_PROVIDER_GHES_TOKEN?.trim()
  )
    return readiness(
      'authenticated',
      `Runs offline on the model provider GitHub Enterprise Server ${env.COPILOT_PROVIDER_GHES_HOST.trim()} sets up for it.`
    );
  if (env.COPILOT_PROVIDER_BASE_URL?.trim())
    // Without a model Copilot exits as it starts: "BYOK providers require an explicit model."
    return env.COPILOT_MODEL?.trim() || env.COPILOT_PROVIDER_MODEL_ID?.trim()
      ? readiness(
          'authenticated',
          'Runs on the custom model provider in COPILOT_PROVIDER_BASE_URL, with no GitHub sign-in.'
        )
      : loginWontHelp(
          readiness(
            'unconfigured',
            'COPILOT_PROVIDER_BASE_URL names a custom model provider, which also needs a model: set COPILOT_MODEL.'
          )
        );
  if (env.COPILOT_GITHUB_TOKEN?.trim())
    return readiness('authenticated', 'Signs in with the COPILOT_GITHUB_TOKEN it was given.');
  const path = join(copilotHome(env), 'config.json');
  const saved = parseCopilotConfig(await optionalText(path), path);
  if (saved.status === 'authenticated' || saved.status === 'unknown') return saved;
  const providersPath = named || join(copilotHome(env), 'providers.json');
  const providers = parseCopilotProviders(await optionalText(providersPath));
  const onFile =
    providers && 'models' in providers
      ? await onProvidersFile(env, providersPath, providers.models)
      : null;
  if (onFile?.status === 'authenticated') return onFile;
  if (saved.status === 'unconfirmed') return saved;
  const host = copilotGitHubHost(env);
  const gh = ghSignIn(
    await optionalText(join(ghConfigDir(env, process.platform), 'hosts.yml')),
    host
  );
  if (gh?.tokenInFile)
    return readiness('authenticated', `Signed in to ${host} as ${gh.user} through the GitHub CLI.`);
  if (gh)
    return readiness(
      'unconfirmed',
      `The GitHub CLI is signed in to ${host} as ${gh.user}, with its token in the system keychain, which this check can't read; Copilot CLI asks gh for it. Recheck tries it with one request. If its sessions fail, run ${COPILOT_LOGIN} on this device.`
    );
  // A providers file with no model chosen, and nothing else to sign in with.
  return onFile ?? saved;
}

/** What the test prompt asks for: one word, so it costs as little as a request can. */
export const COPILOT_TEST_PROMPT = 'Reply with the word OK and nothing else.';
const COPILOT_TEST_PROMPT_TIMEOUT_MS = 45_000;
const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** The session Copilot's `--output-format json` says the prompt ran in, from its `result` line. */
function resultLine(stdout: string): { sessionId?: unknown; exitCode?: unknown } | undefined {
  for (const line of stdout.split('\n').reverse()) {
    if (!line.trim().startsWith('{')) continue;
    try {
      const parsed = JSON.parse(line) as { type?: unknown };
      if (parsed.type === 'result') return parsed as { sessionId?: unknown; exitCode?: unknown };
    } catch {
      // A line that is not JSON is not the result.
    }
  }
  return undefined;
}

/**
 * Reads what `copilot -p … --output-format json` printed: JSON lines on
 * stdout ending in a `result` with the exit code, and on stderr why it could
 * not run. A provider's refusal comes as a `session.error` of type
 * `authentication`; GitHub's comes on stderr ("No authentication
 * information found", or a 401 "Bad credentials" for a token it rejects).
 * Anything else is not taken for a sign-out: the login may well work.
 *
 * Copilot uses a COPILOT_GITHUB_TOKEN only when it is shaped like a token it
 * takes (`github_pat_`, `gho_`, `ghu_`, as GitHub's docs list them): it refuses a classic one
 * (`ghp_`), and ignores anything else, so a made-up token reads as no sign-in
 * at all rather than a 401. A token given through Switch (`givenToken`) is
 * told as not accepted, with what a valid one is; the advice for a person's
 * own terminal is for a login of the machine's own.
 */
export function parseCopilotTestReply(
  stdout: string,
  stderr: string,
  givenToken: boolean
): ProviderReadiness {
  const result = resultLine(stdout);
  if (result?.exitCode === 0)
    return readiness('authenticated', 'Signed in, and answered a test prompt.');
  for (const line of stdout.split('\n')) {
    if (!line.includes('"session.error"')) continue;
    try {
      const { data } = JSON.parse(line) as { data?: { errorType?: unknown; message?: unknown } };
      if (data?.errorType === 'authentication')
        return readiness(
          'unauthenticated',
          `Copilot CLI could not answer a test prompt: ${String(data.message ?? 'its model provider refused the key').split('\n')[0]}`
        );
    } catch {
      // Read as text below.
    }
  }
  const said = stderr
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
  const reason = said.find((line) => /^Error:/.test(line))?.replace(/^Error:\s*/, '') ?? '';
  const detail = said.find((line) => /\b401\b|Bad credentials/i.test(line)) ?? '';
  if (givenToken && /Classic Personal Access Token/i.test(reason))
    return readiness('unauthenticated', CLASSIC_TOKEN);
  if (/No authentication information found/i.test(reason))
    return readiness('unauthenticated', givenToken ? TOKEN_REFUSED : SIGN_IN_ELSEWHERE);
  if (detail)
    return readiness(
      'unauthenticated',
      givenToken
        ? TOKEN_REFUSED
        : `GitHub rejected Copilot CLI's token (${detail.slice(0, 200)}). ${SIGN_IN_ELSEWHERE}`
    );
  if (result === undefined && !reason)
    return readiness(
      'unknown',
      `Copilot CLI did not answer the test prompt as this check expects${lastLine(stderr) ? ` ("${lastLine(stderr).slice(0, 200)}")` : ''}. It may be a version this check does not know.`
    );
  return readiness(
    'unknown',
    `Copilot CLI could not answer a test prompt${reason ? ` ("${reason.slice(0, 200)}")` : ''}.`
  );
}

/**
 * Sends Copilot CLI one short prompt, as an agent session would, with no
 * tools, no custom instructions, no built-in MCP servers and no update, and
 * reads whether it answered. It may cost a request (a premium request on a
 * Copilot plan), so it is for a login given or rechecked, never a periodic
 * check. Copilot keeps every prompt as a session; this one's is removed.
 */
export async function verifyCopilotSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  let stdout: string;
  let stderr: string;
  try {
    ({ stdout, stderr } = await execProvider(
      input.binaryPath,
      [
        '-p',
        COPILOT_TEST_PROMPT,
        '--output-format',
        'json',
        '--available-tools',
        '--no-custom-instructions',
        '--disable-builtin-mcps',
        '--no-auto-update',
        '--no-ask-user',
        '--log-level',
        'none',
      ],
      {
        cwd: input.cwd,
        env: { ...input.env, COPILOT_AUTO_UPDATE: 'false' },
        timeout: COPILOT_TEST_PROMPT_TIMEOUT_MS,
        maxBuffer: 4 * 1024 * 1024,
      }
    ));
  } catch (error) {
    ({ stdout, stderr } = commandOutputs(error));
  }
  const sessionId = resultLine(stdout)?.sessionId;
  if (typeof sessionId === 'string' && SESSION_ID.test(sessionId))
    await rm(join(copilotHome(input.env), 'session-state', sessionId), {
      recursive: true,
      force: true,
    }).catch(() => {
      // Only tidying: the prompt's answer stands, and a leftover session is harmless.
    });
  return parseCopilotTestReply(
    stdout,
    stderr,
    !input.env.COPILOT_PROVIDER_BASE_URL?.trim() && Boolean(input.env.COPILOT_GITHUB_TOKEN?.trim())
  );
}
