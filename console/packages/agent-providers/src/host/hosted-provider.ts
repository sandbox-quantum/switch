import { createHash } from 'node:crypto';
import { constants } from 'node:fs';
import { lstat, open, readdir, readFile, rm, rmdir } from 'node:fs/promises';
import { dirname, join, relative, sep } from 'node:path';
import { grokBuildEnabled } from '@switch-console/shared';
import { AGY_LOGIN, isLegacyAntigravityRuntime } from '../antigravity/runtime';
import { shareCodexLogin } from '../codex/home';
import { MUSE_CONFIG_HOME_ENV } from '../muse/sign-in';
import { providerRuntime } from '../providers/registry';
import { claudeBedrockEnvironment, grokBuildKeyVariable } from '../providers/support';
import {
  parseVertexLogin,
  signsInThroughVertex,
  VERTEX_CREDENTIALS_FILE,
  VERTEX_PROVIDERS_ONLY,
  VERTEX_VARIABLES,
  vertexEnvironment,
  vertexSessionCredentials,
} from '../vertex-login';
import { ensureLoginDirectory } from './login-directory';
import { importOpenCodeConsole, OPENCODE_CONSOLE_MARKER } from './opencode-console';
import type { HostedCredential } from './provider-login';
import { replaceFile } from './replace-file';

export type { HostedCredential } from './provider-login';

/**
 * Sets the variables `credential` signs in with in `env`, removing the others
 * a provider could sign in with. For a `vertex` login, `root` is where its
 * Google credential is written (`materializeHostedProvider`).
 */
export function applyHostedProvider(
  env: Record<string, string>,
  credential: HostedCredential,
  root: string
): void {
  for (const key of [
    'ANTHROPIC_API_KEY',
    'CLAUDE_CODE_OAUTH_TOKEN',
    'OPENAI_API_KEY',
    'CURSOR_API_KEY',
    'META_API_KEY',
    // Grok Build's, where the `cursor` provider is Grok Build.
    ...(grokBuildEnabled() ? ['XAI_API_KEY'] : []),
  ])
    delete env[key];
  if (credential.status === 'revoked')
    throw new Error(
      'The provider was disconnected. Reconnect it in Console before resuming this session.'
    );
  // Claude Code's Bedrock mode, inherited from the host or a Bedrock login
  // before this one, would win over any other login (a `bedrock` login sets it
  // again below).
  if (credential.provider === 'claude') {
    delete env.CLAUDE_CODE_USE_BEDROCK;
    delete env.AWS_BEARER_TOKEN_BEDROCK;
  }
  if (signsInThroughVertex(credential.provider))
    for (const key of VERTEX_VARIABLES[credential.provider]) delete env[key];
  if (credential.kind === 'vertex') {
    if (!signsInThroughVertex(credential.provider)) throw new Error(VERTEX_PROVIDERS_ONLY);
    if (credential.provider === 'antigravity') delete env.GEMINI_API_KEY;
    Object.assign(
      env,
      vertexEnvironment(
        credential.provider,
        parseVertexLogin(credential.credential),
        join(root, VERTEX_CREDENTIALS_FILE)
      )
    );
    return;
  }
  if (credential.kind === 'auth-json') return;
  // Claude Code on Amazon Bedrock: its Bedrock mode, with the API key and region.
  if (credential.kind === 'bedrock') {
    if (credential.provider !== 'claude')
      throw new Error('Only Claude Code signs in with an Amazon Bedrock login.');
    Object.assign(env, claudeBedrockEnvironment(credential.credential));
    return;
  }
  // A model provider's key, and maybe its model and endpoint: the variables
  // the provider's CLI reads them from (its runtime's `loginEnvironment`).
  if (credential.kind === 'model-key') {
    const environment = providerRuntime(credential.provider).loginEnvironment;
    if (!environment) throw new Error(`Switch gives ${credential.provider} no model provider key.`);
    Object.assign(env, environment(root, credential));
    return;
  }
  if (!/^[\x21-\x7e]+$/.test(credential.credential))
    throw new Error('Provider credential format is invalid.');
  // An OpenCode Go key goes in OpenCode's own login file (`materializeHostedProvider`).
  if (credential.provider === 'opencode' && credential.kind === 'api-key') return;
  const variable =
    credential.provider === 'claude'
      ? credential.kind === 'api-key'
        ? 'ANTHROPIC_API_KEY'
        : 'CLAUDE_CODE_OAUTH_TOKEN'
      : credential.provider === 'codex'
        ? 'OPENAI_API_KEY'
        : credential.provider === 'cursor'
          ? grokBuildKeyVariable(credential.credential)
          : null;
  if (variable) {
    env[variable] = credential.credential;
    return;
  }
  // Any other provider's key goes where its runtime's `loginEnvironment` says.
  const runtime = providerRuntime(credential.provider);
  const environment = runtime.loginEnvironment;
  if (!environment || credential.kind !== 'api-key' || !runtime.loginKinds.includes('api-key'))
    throw new Error('This provider requires its native authentication file.');
  Object.assign(env, environment(root, credential));
}

async function writeAuthentication(root: string, relative: string, content: string): Promise<void> {
  let directory = root;
  for (const part of ['.', ...relative.split('/').slice(0, -1)]) {
    directory = join(directory, part);
    await ensureLoginDirectory(directory);
  }
  const path = join(root, relative);
  const fingerprint = createHash('sha256').update(content).digest('hex');
  const marker = path + '.switch-credential';
  try {
    if ((await readFile(marker, 'utf8')) === fingerprint && (await lstat(path)).isFile()) return;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error;
  }
  const temporary = path + '.switch-new';
  const file = await open(
    temporary,
    constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC | constants.O_NOFOLLOW,
    0o600
  );
  try {
    await file.writeFile(content);
    await file.sync();
  } finally {
    await file.close();
  }
  await replaceFile(temporary, path);
  const record = await open(
    marker,
    constants.O_WRONLY | constants.O_CREAT | constants.O_TRUNC | constants.O_NOFOLLOW,
    0o600
  );
  try {
    await record.writeFile(fingerprint);
    await record.sync();
  } finally {
    await record.close();
  }
}

const CODEX_HOME = 'provider-home';
const CODEX_LOGIN = 'auth.json';
const CODEX_LOGIN_FILE = `${CODEX_HOME}/${CODEX_LOGIN}`;
const OPENCODE_DATA_HOME = 'provider-data';
const OPENCODE_LOGIN = 'opencode/auth.json';
const ANTIGRAVITY_HOME = 'provider-home';
const ANTIGRAVITY_LOGIN = 'antigravity-acp/acp_token.json';
const MUSE_CONFIG_HOME = 'provider-config';
const MUSE_LOGIN_FILE = 'muse/auth.json';

/**
 * Writes the login files of `credential` under `root`, each one of
 * `HOSTED_LOGIN_FILES`, which `clearHostedProvider` removes.
 */
export async function materializeHostedProvider(
  root: string,
  env: Record<string, string>,
  credential: HostedCredential,
  binaryPath: string
): Promise<void> {
  applyHostedProvider(env, credential, root);
  if (credential.status !== 'connected') return;
  if (credential.kind === 'vertex') {
    // The retired Antigravity ACP runtime signs in only through its own profile.
    if (credential.provider === 'antigravity' && isLegacyAntigravityRuntime(binaryPath))
      throw new Error(
        "Antigravity signs in through Vertex AI only with Google's agy CLI. Install it on this device and select it in provider setup."
      );
    if (!signsInThroughVertex(credential.provider)) throw new Error(VERTEX_PROVIDERS_ONLY);
    await writeAuthentication(
      root,
      VERTEX_CREDENTIALS_FILE,
      JSON.stringify(
        vertexSessionCredentials(credential.provider, parseVertexLogin(credential.credential))
      )
    );
    return;
  }
  if (credential.kind === 'auth-json') {
    try {
      const value = JSON.parse(credential.credential);
      if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error();
    } catch {
      throw new Error('Provider authentication file is not a JSON object.');
    }
  }
  if (credential.provider === 'codex') {
    const sourceHome = join(root, CODEX_HOME);
    env.CODEX_HOME ||= sourceHome;
    const content =
      credential.kind === 'api-key'
        ? JSON.stringify({ OPENAI_API_KEY: credential.credential })
        : credential.credential;
    await writeAuthentication(sourceHome, CODEX_LOGIN, content);
    if (env.CODEX_HOME !== sourceHome) await shareCodexLogin(env.CODEX_HOME, sourceHome);
  } else if (credential.provider === 'opencode') {
    env.XDG_DATA_HOME = join(root, OPENCODE_DATA_HOME);
    // A model provider's key goes in OpenCode's inline sign-in (`loginEnvironment`), never a file.
    if (credential.kind === 'model-key') return;
    if (credential.kind === 'api-key') {
      await writeAuthentication(
        env.XDG_DATA_HOME,
        OPENCODE_LOGIN,
        JSON.stringify({ 'opencode-go': { type: 'api', key: credential.credential } })
      );
    } else if (JSON.parse(credential.credential).format === 'switch-opencode-console-v1') {
      await importOpenCodeConsole(env.XDG_DATA_HOME, env, binaryPath, credential.credential);
    } else {
      await writeAuthentication(env.XDG_DATA_HOME, OPENCODE_LOGIN, credential.credential);
    }
  } else if (credential.provider === 'antigravity' && credential.kind === 'auth-json') {
    // The login Switch holds is the token file of the runtime Switch Console
    // used to install. Google's agy keeps its sign-in in the system keychain
    // and never reads that file, so handing it the token would leave the
    // session signed out, or signed in as whoever the machine already has.
    if (!isLegacyAntigravityRuntime(binaryPath))
      throw new Error(
        `This agent's Antigravity sign-in was made for Antigravity ACP (antigravity-acp), which Google's agy CLI cannot use. Run ${AGY_LOGIN} on this device, or set GEMINI_API_KEY there to a Gemini API key, which Switch signs each session in with, and disconnect the Antigravity login Switch holds for the agent.`
      );
    env.GEMINI_HOME = join(root, ANTIGRAVITY_HOME);
    await writeAuthentication(env.GEMINI_HOME, ANTIGRAVITY_LOGIN, credential.credential);
  } else if (credential.provider === 'muse' && credential.kind === 'auth-json') {
    // Not XDG_CONFIG_HOME, which git's and every other tool's config follows.
    env[MUSE_CONFIG_HOME_ENV] = join(root, MUSE_CONFIG_HOME);
    env.META_API_KEY = '';
    await writeAuthentication(env[MUSE_CONFIG_HOME_ENV], MUSE_LOGIN_FILE, credential.credential);
  }
}

/** The login files `materializeHostedProvider` writes under its root, whichever provider. */
const HOSTED_LOGIN_FILES = [
  CODEX_LOGIN_FILE,
  VERTEX_CREDENTIALS_FILE,
  `${OPENCODE_DATA_HOME}/${OPENCODE_LOGIN}`,
  `${ANTIGRAVITY_HOME}/${ANTIGRAVITY_LOGIN}`,
  `${MUSE_CONFIG_HOME}/${MUSE_LOGIN_FILE}`,
];

/** Directories under the root that hold nothing but a login: removed with it once empty. */
const HOSTED_LOGIN_DIRECTORIES = [
  `${ANTIGRAVITY_HOME}/${dirname(ANTIGRAVITY_LOGIN)}`,
  `${MUSE_CONFIG_HOME}/${dirname(MUSE_LOGIN_FILE)}`,
];

/**
 * Where an OpenCode console login is imported: OpenCode's own database, which
 * also holds the agent's OpenCode sessions. Removed only when Switch imported a
 * login into it, and then whole, as no other user than the agent can open it.
 */
const OPENCODE_CONSOLE_DIRECTORY = 'provider-data/opencode';
const OPENCODE_CONSOLE_FILES = ['opencode.db', 'opencode.db-wal', 'opencode.db-shm'];

/**
 * Removes every login file `materializeHostedProvider` may have written under
 * `root`, with its marker and any half-written copy: for a login Switch no
 * longer gives the agent, or an agent no longer on this machine. Answers the
 * paths removed. Every file is tried; any that could not be removed are named
 * in the error thrown after.
 */
export async function clearHostedProvider(
  root: string,
  sessionsBase: string | null
): Promise<string[]> {
  const candidates: Array<[path: string, base: string]> = [];
  for (const file of HOSTED_LOGIN_FILES)
    candidates.push(
      [join(root, file), root],
      [join(root, `${file}.switch-credential`), root],
      [join(root, `${file}.switch-new`), root]
    );
  const removed: string[] = [];
  const failures: string[] = [];
  // Each Codex session links the login into a home of its own (copies, from
  // earlier builds); only those of a login Switch wrote, as the agent may run
  // on the machine's own. A link is removed, never followed.
  const codexMarker = join(root, `${CODEX_LOGIN_FILE}.switch-credential`);
  if (sessionsBase !== null && (await exists(codexMarker, root)))
    for (const login of await codexSessionLogins(sessionsBase, failures))
      candidates.push([login, sessionsBase]);
  const consoleDirectory = join(root, OPENCODE_CONSOLE_DIRECTORY);
  const consoleMarker = join(consoleDirectory, OPENCODE_CONSOLE_MARKER);
  if (await exists(consoleMarker, root))
    for (const file of OPENCODE_CONSOLE_FILES)
      candidates.push([join(consoleDirectory, file), root]);
  // Markers last: while one is there, a retry knows a login is still behind it.
  const markers = new Set([codexMarker, consoleMarker]);
  const remove = async (path: string, base: string) => {
    try {
      if (!(await exists(path, base))) return;
      await rm(path, { force: true });
      removed.push(path);
    } catch (error) {
      failures.push(`${path}: ${(error as Error).message}`);
    }
  };
  for (const [path, base] of candidates) if (!markers.has(path)) await remove(path, base);
  if (!failures.length) for (const marker of markers) await remove(marker, root);
  if (!failures.length)
    for (const directory of HOSTED_LOGIN_DIRECTORIES) {
      const path = join(root, directory);
      try {
        if (!(await exists(path, root)) || !(await lstat(path)).isDirectory()) continue;
        await rmdir(path);
        removed.push(path);
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code;
        if (code !== 'ENOENT' && code !== 'ENOTEMPTY' && code !== 'EEXIST')
          failures.push(`${path}: ${(error as Error).message}`);
      }
    }
  if (failures.length)
    throw new Error(`Could not remove the provider login files ${failures.join('; ')}`);
  return removed;
}

const SESSIONS_SUFFIX = join('.local', 'state', 'switch', 'sdk-sessions');

/**
 * The login links (copies, from earlier builds) in the Codex homes of the
 * agent's sessions under `sessionsBase` (`sharedSessionRoot`, then
 * `prepareCodexSessionHome`): `<session>/provider-home/<home>/auth.json`,
 * never through a link. A folder that cannot be read is added to `failures`.
 */
async function codexSessionLogins(sessionsBase: string, failures: string[]): Promise<string[]> {
  if (sessionsBase.endsWith(`${sep}${SESSIONS_SUFFIX}`)) {
    let dir = sessionsBase.slice(0, -SESSIONS_SUFFIX.length - 1);
    for (const part of ['.', '.local', 'state', 'switch']) {
      dir = join(dir, part);
      if (!(await realDirectory(dir, failures))) return [];
    }
  }
  const found: string[] = [];
  for (const session of await directories(sessionsBase, failures)) {
    const homes = join(sessionsBase, session, 'provider-home');
    for (const home of await directories(homes, failures))
      found.push(join(homes, home, 'auth.json'));
  }
  return found;
}

async function directories(path: string, failures: string[]): Promise<string[]> {
  if (!(await realDirectory(path, failures))) return [];
  try {
    return (await readdir(path, { withFileTypes: true }))
      .filter((entry) => entry.isDirectory())
      .map((entry) => entry.name);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT')
      failures.push(`${path}: ${(error as Error).message}`);
    return [];
  }
}

async function realDirectory(path: string, failures: string[]): Promise<boolean> {
  try {
    return (await lstat(path)).isDirectory();
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT')
      failures.push(`${path}: ${(error as Error).message}`);
    return false;
  }
}

async function exists(path: string, base: string): Promise<boolean> {
  let directory = base;
  for (const part of ['.', ...relative(base, dirname(path)).split(sep).filter(Boolean)]) {
    directory = join(directory, part);
    try {
      if (!(await lstat(directory)).isDirectory()) return false;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
      throw error;
    }
  }
  try {
    await lstat(path);
    return true;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return false;
    throw error;
  }
}
