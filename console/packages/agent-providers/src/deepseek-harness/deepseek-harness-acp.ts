import { createHash } from 'node:crypto';
import { chmod, mkdir, readdir, readFile, rm, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseDocument, stringify } from 'yaml';
import { createAcpAdapter, type AcpAdapter } from '../acp/acp-adapter';
import type { AcpAdapterOptions, AcpLaunch, AcpLaunchInput, AcpProviderHooks } from '../acp/hooks';
import type { AcpToolCall } from '../acp/protocol';
import { cliRun } from '../cli-flag';
import type { ItemType } from '../events';
import { sessionFilesDir } from '../host/managed-skills';
import { writeFileReplacing } from '../host/replace-file';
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
import {
  DSH_GIVEN_LOGIN,
  DSH_LOGIN_ROUTE,
  DSH_ROUTE_KEYS,
  dshGivenLoginPatch,
  dshRoutePatch,
  parseDshLoginRoute,
  type DshLoginRoute,
} from './login-route';

export const DSH_LOGIN = 'dsh web';
const KEY = 'DEEPSEEK_API_KEY';
const ACCOUNT_RECORD = 'deepseek-account-platform/default';
const SIGN_IN = `${signInWith(DSH_LOGIN)} Save a DeepSeek API key under its Models settings, or set ${KEY}. Or give it a DeepSeek API key, or a model provider's key, through Switch.`;

function userHome(env: Record<string, string>): string {
  const home = process.platform === 'win32' ? env.USERPROFILE : env.HOME;
  return home?.trim() || homedir();
}

/** Where DeepSeek Harness keeps its profiles, sessions and credentials, as it resolves it. */
export function dshHome(env: Record<string, string>, cwd: string): string {
  const configured = env.DSH_HOME?.trim();
  if (!configured) return join(userHome(env), '.dsh');
  if (configured === '~') return userHome(env);
  if (/^~[/\\]/.test(configured)) return join(userHome(env), configured.slice(2));
  return resolve(cwd, configured);
}

async function optionalFile(path: string): Promise<string | null> {
  try {
    return await readFile(path, 'utf8');
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    throw error;
  }
}

const isMapping = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

export type DshCredentials =
  | { usable: true; apiKey: boolean; account: boolean }
  | { usable: false; reason: string };

/**
 * What `$DSH_HOME/.credentials.yaml` holds for signing in: a `refs.DEEPSEEK_API_KEY`,
 * and the record a DeepSeek account sign-in stores. A file the harness would
 * refuse to load (malformed YAML, a duplicate key, no `version: 1`, an empty
 * or mistyped value) is reported as such, since the harness then does not
 * start at all. The flat layout of its early releases (names at the top level,
 * no `version`) is not refused: the harness rewrites it under `refs` as it
 * starts.
 */
export function parseDshCredentials(text: string): DshCredentials {
  const document = parseDocument(text, { uniqueKeys: true });
  if (document.errors.length) return { usable: false, reason: 'it is not valid YAML' };
  const data: unknown = document.toJS() ?? {};
  if (!isMapping(data)) return { usable: false, reason: 'it is not a mapping' };
  const keys = Object.keys(data);
  const flat =
    keys.length > 0 &&
    !('version' in data) &&
    Object.values(data).every((value) => typeof value === 'string' && value !== '');
  if (flat) return { usable: true, apiKey: KEY in data, account: false };
  if (keys.length > 0 && data.version !== 1)
    return {
      usable: false,
      reason:
        'version' in data
          ? `it declares version ${JSON.stringify(data.version)}, not 1`
          : 'it has no version: 1',
    };
  const refs = data.refs ?? {};
  const records = data.records ?? {};
  if (!isMapping(refs) || !isMapping(records))
    return { usable: false, reason: 'its refs or records are not mappings' };
  if (Object.values(refs).some((value) => typeof value !== 'string' || !value))
    return { usable: false, reason: 'a saved key is empty or not text' };
  return { usable: true, apiKey: KEY in refs, account: ACCOUNT_RECORD in records };
}

/** Whether a dotenv file sets a non-empty `DEEPSEEK_API_KEY`. */
export function dotenvHasKey(text: string): boolean {
  return text.split(/\r?\n/).some((line) => {
    const match = /^\s*(?:export\s+)?DEEPSEEK_API_KEY\s*=(.*)$/.exec(line);
    const value = match?.[1]?.replace(/\s+#.*$/, '').trim();
    return value !== undefined && value !== '' && value !== '""' && value !== "''";
  });
}

/** The routes DeepSeek Harness signs in to DeepSeek itself with: an API key, or a DeepSeek account. */
const DEEPSEEK_ROUTES = new Set(['deepseek-official', 'deepseek-account']);

/**
 * The provider route the user's own layer of the `acp` profile
 * (`$DSH_HOME/profiles/acp/cordis.patch.yml`) gives the ACP server, and its
 * model, or null when that layer names none and the shipped `deepseek-official`
 * route stands. A file the harness would refuse to load is left to the harness,
 * which then does not start.
 */
export async function dshAcpRoute(
  home: string
): Promise<{ provider: string; model: string | null } | null> {
  const text = await optionalFile(join(home, 'profiles', 'acp', 'cordis.patch.yml'));
  if (text === null) return null;
  const document = parseDocument(text);
  if (document.errors.length) return null;
  const entries: unknown = document.toJS();
  if (!Array.isArray(entries)) return null;
  let route: { provider: string; model: string | null } | null = null;
  for (const entry of entries) {
    if (!isMapping(entry) || entry.id !== 'acp' || !isMapping(entry.config)) continue;
    const { provider, model } = entry.config;
    if (typeof provider === 'string' && provider.trim())
      route = { provider: provider.trim(), model: typeof model === 'string' ? model : null };
  }
  return route;
}

/**
 * The oldest Node the dsh Switch installs declares it runs on (0.2.2-rc.5's
 * `engines`; 0.2.3 raises it to 24.22.3). Below it, dsh may not run at all:
 * on Node 22.12, 0.2.2-rc.5 prints nothing and exits 0 for every command, so
 * a session ends as it starts with no word why (on 22.24 it did answer).
 */
export const DSH_MIN_NODE = '24.9.0';

/** Whether `version` (`node --version`'s `v24.8.0`) is older than {@link DSH_MIN_NODE}; null when it is not a version. */
export function nodeOlderThanDshNeeds(version: string): boolean | null {
  const match = /^v?(\d+)\.(\d+)\.(\d+)$/.exec(version.trim());
  if (!match) return null;
  const have = match.slice(1).map(Number);
  const need = DSH_MIN_NODE.split('.').map(Number);
  for (let index = 0; index < 3; index += 1)
    if (have[index] !== need[index]) return have[index]! < need[index]!;
  return false;
}

/** What `command --version` prints, or nothing when it cannot be run or prints nothing. */
async function printedVersion(
  command: string,
  input: { cwd: string; env: Record<string, string> }
): Promise<string> {
  try {
    const { stdout } = await execProvider(command, ['--version'], {
      cwd: input.cwd,
      env: input.env,
      timeout: 15000,
    });
    return stdout.trim();
  } catch {
    return '';
  }
}

/**
 * What to tell the person when the Node dsh runs on is older than it asks
 * for: dsh starts with `#!/usr/bin/env node`, so that is the first `node` on
 * the PATH it is given. `runs` is false when dsh, asked its version there,
 * prints nothing: it cannot run on it at all. Null when that Node is new
 * enough, and when there is none or it cannot be asked (dsh then fails with
 * its own words).
 */
export async function dshNodeNotice(input: {
  binaryPath?: string;
  cwd: string;
  env: Record<string, string>;
}): Promise<{ runs: boolean; text: string } | null> {
  const node = await printedVersion('node', input);
  if (!nodeOlderThanDshNeeds(node)) return null;
  const fix = 'Install a newer Node (nodejs.org) so it comes first on the PATH, then Recheck.';
  const runs = input.binaryPath ? Boolean(await printedVersion(input.binaryPath, input)) : true;
  return runs
    ? {
        runs,
        text: `DeepSeek Harness asks for Node ${DSH_MIN_NODE} or later, and the node it runs on here is ${node}, on which it may not work. ${fix}`,
      }
    : {
        runs,
        text: `DeepSeek Harness needs Node ${DSH_MIN_NODE} or later, and does not start on the node it runs on here, ${node} (dsh --version prints nothing). ${fix}`,
      };
}

/** `result` with the Node notice: beside a sign-in that works, after anything else. */
function withNodeNotice(result: ProviderReadiness, notice: string): ProviderReadiness {
  if (result.status === 'authenticated')
    return { ...result, warning: result.warning ? `${result.warning} ${notice}` : notice };
  return { ...result, message: `${result.message} ${notice}` };
}

/** The variable that holds the key a given model provider route signs in with. */
function routeKey(route: DshLoginRoute): string {
  return DSH_ROUTE_KEYS[route.provider];
}

/**
 * Looks where the harness looks for the key its ACP profile's default route
 * (`deepseek-official`) signs in with, in its own order: the saved
 * credentials, the environment, the project's `.env`, then the harness home's
 * `.env`. A saved key wins over the environment's, so a DEEPSEEK_API_KEY
 * set on the machine is unused while one is saved, which the check warns of.
 * A login given through Switch (`DSH_GIVEN_LOGIN`) is not: its sessions do not
 * load the saved credentials. The key itself is never read out here; a login given or rechecked is
 * tried with one request (`verifyDshSignIn`). A model provider's key given
 * through Switch (`DSH_LOGIN_ROUTE`) routes the sessions to that provider
 * instead. A profile the person routed to another provider (Amazon Bedrock,
 * Anthropic, a gateway) signs in with that provider's own credentials, which
 * this cannot see. A Node older than dsh asks for is said too, and first
 * when dsh cannot start on it at all, as nothing else matters until then.
 */
export async function checkDshSignIn(input: {
  binaryPath?: string;
  cwd: string;
  env: Record<string, string>;
}): Promise<ProviderReadiness> {
  const node = await dshNodeNotice(input);
  if (node && !node.runs) return loginWontHelp(readiness('unconfigured', node.text));
  const result = await dshSignInReadiness(input);
  return node ? withNodeNotice(result, node.text) : result;
}

async function dshSignInReadiness(input: {
  cwd: string;
  env: Record<string, string>;
}): Promise<ProviderReadiness> {
  const home = dshHome(input.env, input.cwd);
  const file = join(home, '.credentials.yaml');
  // A login given through Switch: the sessions do not load the saved credentials at all.
  if (input.env[DSH_GIVEN_LOGIN] && !input.env[DSH_LOGIN_ROUTE]?.trim())
    return input.env[KEY]?.trim()
      ? readiness(
          'authenticated',
          'Signs in with the DeepSeek API key given through Switch; Recheck tries it with one request.'
        )
      : readiness(
          'unauthenticated',
          `DeepSeek Harness was given a login through Switch, but not its ${KEY}. Give the login again.`
        );
  const saved = input.env[DSH_GIVEN_LOGIN] ? null : await optionalFile(file);
  const credentials = saved === null ? null : parseDshCredentials(saved);
  if (credentials && !credentials.usable)
    return readiness(
      'unknown',
      `DeepSeek Harness will not load its saved credentials (${file}): ${credentials.reason}. Fix or remove the file.`
    );
  // The harness refuses a credentials file anyone else can read.
  if (credentials && process.platform !== 'win32' && ((await stat(file)).mode & 0o044) !== 0)
    return readiness(
      'unknown',
      `DeepSeek Harness will not load its saved credentials (${file}) while others can read it. Run chmod 600 on it.`
    );
  const given = parseDshLoginRoute(input.env[DSH_LOGIN_ROUTE]);
  if (given === 'invalid')
    return readiness(
      'unknown',
      'The model provider login Switch gave DeepSeek Harness names a route this version of Switch does not read. Give the login again.'
    );
  if (given)
    return input.env[routeKey(given)]?.trim()
      ? readiness(
          'authenticated',
          `Runs on ${given.provider} (${given.model}) with the key given through Switch; Recheck tries it with one request.`
        )
      : readiness(
          'unauthenticated',
          `DeepSeek Harness was given a ${given.provider} route through Switch, but not its key. Give the login again.`
        );
  const route = await dshAcpRoute(home);
  if (route && !DEEPSEEK_ROUTES.has(route.provider))
    return readiness(
      'unknown',
      `DeepSeek Harness's ACP profile routes to ${route.provider}${route.model ? ` (${route.model})` : ''}, which signs in with its own credentials; Switch cannot check them, so the first turn will.`
    );
  const inEnvironment = Boolean(input.env[KEY]?.trim());
  const found = credentials?.apiKey
    ? 'its saved credentials'
    : inEnvironment
      ? KEY
      : dotenvHasKey((await optionalFile(join(input.cwd, '.env'))) ?? '')
        ? "the project's .env"
        : dotenvHasKey((await optionalFile(join(home, '.env'))) ?? '')
          ? "the harness home's .env"
          : null;
  if (found) {
    const signedIn = readiness(
      'authenticated',
      `Signs in with the DeepSeek API key in ${found}; Recheck tries it with one request.`
    );
    return credentials?.apiKey && inEnvironment
      ? {
          ...signedIn,
          warning: `DeepSeek Harness uses the DeepSeek API key saved in ${file}, not the ${KEY} it was given (one given through Switch, say). Remove the saved key under dsh web's Models settings to use the given one.`,
        }
      : signedIn;
  }
  if (credentials?.account)
    return readiness(
      'unknown',
      `Signed in to a DeepSeek account, but there is no DeepSeek API key, which the ACP profile's default model needs. Choose one of the account's models, or: ${SIGN_IN}`
    );
  return readiness('unauthenticated', `DeepSeek Harness has no DeepSeek API key. ${SIGN_IN}`);
}

const DSH_TEST_PROMPT = 'Reply with the word OK and nothing else.';
const DSH_TEST_PROMPT_TIMEOUT_MS = 45_000;

/**
 * A model provider's refusal of the key, as pi-ai passes it on
 * (`PI_AI_ERROR`): Bedrock's AccessDeniedException ("Invalid API Key
 * format"), Anthropic's and OpenAI's invalid key, or an HTTP 401 or 403.
 */
const KEY_REFUSED =
  /AccessDenied|UnrecognizedClient|Unauthori[sz]ed|invalid[ _-]?(?:x-)?api[ _-]?key|incorrect api key|authentication|\b40[13]\b/i;

/**
 * Reads what `dsh --profile headless --json` printed: run events, one JSON
 * object per line, ending in `final`. Since 0.2.2 `final` says how the turn
 * ended (`reason`, with an error `code` such as `AUTH`); 0.2.1 says only the
 * text, and names a refusal on stderr (`dsh: AUTH: …`). A key the model
 * provider refused, and no key at all (`MISSING_CREDENTIAL`), are a sign-out;
 * anything else is not taken for one. `routed`: the request went along a
 * model provider route given through Switch, so signing in to DeepSeek is not
 * what to suggest.
 */
export function parseDshTestReply(
  stdout: string,
  stderr: string,
  routed = false
): ProviderReadiness {
  let final:
    | {
        text?: unknown;
        reason?: {
          kind?: unknown;
          error?: { code?: unknown; message?: unknown; status?: unknown };
        };
      }
    | undefined;
  for (const line of stdout.split('\n')) {
    if (!line.trim().startsWith('{')) continue;
    try {
      const event = JSON.parse(line) as { type?: unknown };
      if (event.type === 'final') final = event as typeof final;
    } catch {
      // Not an event.
    }
  }
  const refusal = /^dsh: (?:AUTH|MISSING_CREDENTIAL): (.*)$/m.exec(stderr)?.[1]?.trim();
  const error = final?.reason?.error;
  const refused =
    error?.code === 'AUTH' ||
    error?.code === 'MISSING_CREDENTIAL' ||
    (error?.code === 'PI_AI_ERROR' &&
      (error.status === 401 || error.status === 403 || KEY_REFUSED.test(String(error.message))));
  if (refused || refusal !== undefined)
    return readiness(
      'unauthenticated',
      `DeepSeek Harness could not answer a test prompt: ${String(error?.message ?? refusal ?? '').slice(0, 200)}. ${routed ? 'Give it a key that works.' : SIGN_IN}`
    );
  if (
    final?.reason?.kind === 'completed' ||
    (final && !final.reason && !lastLine(stderr) && final.text)
  )
    return readiness('authenticated', 'Signed in, and answered a test prompt.');
  const said = String(error?.message ?? '') || lastLine(stderr);
  if (!final)
    return readiness(
      'unknown',
      `DeepSeek Harness did not answer the test prompt as this check expects${said ? ` ("${said.slice(0, 200)}")` : ''}. It may be a version this check does not know.`
    );
  return readiness(
    'unknown',
    `DeepSeek Harness could not answer a test prompt${said ? ` ("${said.slice(0, 200)}")` : ''}.`
  );
}

/**
 * Turns the saved credentials on for the headless profile, which ships with
 * them off: the ACP profile reads a key saved there before the environment's,
 * so without this the test request could try another key than the sessions
 * use.
 */
export const DSH_SAVED_CREDENTIALS_PATCH = '- id: credentials\n  disabled: false\n';

/**
 * Sends DeepSeek Harness one short task through its headless profile, with
 * the key the ACP profile would use (its saved credentials on, and a model
 * provider route given through Switch applied), and reads whether it
 * answered: its ACP `authenticate` succeeds with no key at all, so only a
 * request can tell. It costs a request, so it is for a login given or
 * rechecked, never a periodic check.
 */
export async function verifyDshSignIn(input: SignInCheckInput): Promise<ProviderReadiness> {
  const directory = dshStateDirectory(input.env);
  await privateDirectory(directory);
  // A login given through Switch is tried from the environment alone, as the
  // headless profile ships, since the sessions do not load the saved credentials.
  const patches = input.env[DSH_GIVEN_LOGIN]
    ? []
    : [await statePatch(directory, 'credentials', DSH_SAVED_CREDENTIALS_PATCH)];
  const route = parseDshLoginRoute(input.env[DSH_LOGIN_ROUTE]);
  if (route && route !== 'invalid')
    patches.push(await statePatch(directory, 'route', dshRoutePatch(route)));
  let stdout: string;
  let stderr: string;
  try {
    ({ stdout, stderr } = await execProvider(
      input.binaryPath,
      [
        '--profile',
        'headless',
        ...patches.flatMap((patch) => ['--patch', patch]),
        '--json',
        DSH_TEST_PROMPT,
      ],
      {
        cwd: input.cwd,
        env: input.env,
        timeout: DSH_TEST_PROMPT_TIMEOUT_MS,
        maxBuffer: 4 * 1024 * 1024,
      }
    ));
  } catch (error) {
    ({ stdout, stderr } = commandOutputs(error));
  }
  return parseDshTestReply(stdout, stderr, Boolean(route && route !== 'invalid'));
}

/**
 * A dsh plugin on its documented `tools/pre-execute` gate. Every tool but
 * the few that only read or keep the agent's own notes asks first, through the
 * harness's own approval service and so as an ACP permission request, which
 * the runtime mode then decides; that includes `workflow`, `web_fetch`,
 * `web_search`, MCP tools and any tool it does not know. Without it dsh asks
 * only to widen its sandbox, and a command that writes no file would run
 * unasked. It provides `switchAskGate`, which the ACP bridge is made to wait
 * for, so a gate that does not load stops dsh's startup rather than letting it
 * run ungated.
 */
export const DSH_ASK_GATE = `export const name = 'switch-ask-gate';
export const inject = ['tools', 'approval'];
// The tools that run unasked: none runs a process, writes a file or reaches
// the network. Anything else asks, including a tool added later.
const UNASKED = new Set([
  'read', // reads a file
  'read_image', // reads an image file
  'glob', // lists files by pattern
  'grep', // searches files (ripgrep, reading only)
  'todo_write', // the agent's own task list
  'skill', // loads a skill's instructions
  'working_directory', // reads or enters a directory; the sandbox stays the workspace
  'job_output', // reads a background job's output
  'job_list', // lists background jobs
  'get_goal', // reads the session's goal
  'exit_plan_mode', // leaves plan mode
  'list_agents', // lists its subagents
  'send_message', // messages its own subagents
  'interrupt_agent', // stops one of its own subagents
  'subagent', // starts a subagent, whose own calls this gate refuses
  'subagent_fork', // the same, from the current conversation
]);
const SUBAGENT =
  'Switch cannot ask for approval inside a DeepSeek Harness subagent outside full access; do this in the main agent instead.';
export function apply(ctx) {
  ctx.on('tools/pre-execute', async (exec, next) => {
    const decided = await next();
    if (decided.kind !== 'allow' || UNASKED.has(exec.name)) return decided;
    // A subagent's approval policy is pinned to never: say why, not "rejected".
    if (exec.agent && ctx.approval.overrideOf(exec.agent.session) === 'never')
      return { kind: 'deny', reason: SUBAGENT };
    return { kind: 'ask', reason: 'Switch asks before ' + exec.name + ' runs' };
  });
  ctx.provide('switchAskGate', { armed: true });
}
`;

/** The dsh versions the ask gate has been verified with, the one Switch installs last. */
export const DSH_GATE_VERSIONS: readonly string[] = ['0.2.1-rc.5', '0.2.2-rc.5'];

const GATE_NOT_LOADED =
  "DeepSeek Harness did not load Switch's approval gate, so the session was not started; it would have run without asking. Run this agent with bypass permissions, or reinstall DeepSeek Harness";

/** Switch's own state for dsh, kept outside `$DSH_HOME` so no dsh session edits it as a workspace file. */
export function dshStateDirectory(env: Record<string, string>): string {
  return join(userHome(env), '.local', 'state', 'switch', 'deepseek-harness');
}

async function privateDirectory(directory: string): Promise<void> {
  await mkdir(directory, { recursive: true, mode: 0o700 });
  if (process.platform === 'win32') return;
  await chmod(directory, 0o700);
  const owner = (await stat(directory)).uid;
  if (owner !== process.getuid?.())
    throw new Error(
      `${directory} belongs to another user, so Switch will not keep DeepSeek Harness's approval gate there.`
    );
}

/**
 * A patch overlay in Switch's state directory, named by what it holds, so
 * sessions launched together with different ones never replace each other's.
 * Kept: each is a few lines, and there is one per route given.
 */
async function statePatch(directory: string, kind: string, text: string): Promise<string> {
  const path = join(
    directory,
    `${kind}-${createHash('sha256').update(text).digest('hex').slice(0, 12)}.patch.yml`
  );
  await writeFileReplacing(path, text);
  return path;
}

/**
 * Settings every session gets: no background commands, since Switch stops a
 * turn with `session/cancel`, which does not stop a background job.
 */
export const DSH_SETTINGS_PATCH = '- id: tool-bash\n  config:\n    enableRunInBackground: false\n';

/**
 * The credential store a session on a login given through Switch reads
 * instead of the person's own, in Switch's state directory: never written by
 * Switch, so it holds no key, and the given one in the environment wins.
 */
const GIVEN_LOGIN_CREDENTIALS = 'given-login.credentials.yaml';

/**
 * The `--patch` overlays a session launches with: {@link DSH_SETTINGS_PATCH},
 * the route of a model provider's key given through Switch
 * ({@link dshRoutePatch}), the credential store of a login given through
 * Switch ({@link dshGivenLoginPatch}), and when gated one that mounts {@link DSH_ASK_GATE}
 * and makes the ACP bridge wait for it, last. Rewritten on every launch, so an
 * edited copy does not survive one.
 */
export async function dshPatches(env: Record<string, string>, gated: boolean): Promise<string[]> {
  const directory = dshStateDirectory(env);
  await privateDirectory(directory);
  const version = createHash('sha256')
    .update(DSH_ASK_GATE)
    .update(DSH_SETTINGS_PATCH)
    .digest('hex')
    .slice(0, 12);
  const settings = join(directory, `settings-${version}.patch.yml`);
  await writeFileReplacing(settings, DSH_SETTINGS_PATCH);
  const patches = [settings];
  const route = parseDshLoginRoute(env[DSH_LOGIN_ROUTE]);
  if (route === 'invalid')
    throw new Error(
      'The model provider login Switch gave DeepSeek Harness names a route this version of Switch does not read. Give the login again.'
    );
  if (route) patches.push(await statePatch(directory, 'route', dshRoutePatch(route)));
  if (env[DSH_GIVEN_LOGIN])
    patches.push(
      await statePatch(
        directory,
        'given-login',
        dshGivenLoginPatch(join(directory, GIVEN_LOGIN_CREDENTIALS))
      )
    );
  if (gated) {
    const plugin = join(directory, `ask-gate-${version}.mjs`);
    const patch = join(directory, `ask-gate-${version}.patch.yml`);
    await writeFileReplacing(plugin, DSH_ASK_GATE);
    await writeFileReplacing(
      patch,
      [
        '- insert:',
        '    - id: switch-ask-gate',
        `      name: ${JSON.stringify(pathToFileURL(plugin).href)}`,
        '- id: acp',
        '  inject: [acpAppStartup, switchAskGate]',
        '',
      ].join('\n')
    );
    patches.push(patch);
  }
  for (const entry of await readdir(directory))
    if (
      /^(ask-gate|settings)-[0-9a-f]{12}\.(mjs|patch\.yml)$/.test(entry) &&
      !entry.includes(version)
    )
      await rm(join(directory, entry), { force: true });
  return patches;
}

/**
 * A `--patch` overlay adding the session's Switch skills folder to the roots
 * dsh's filesystem skills provider scans (`customSkillDirs` on its
 * `skill-filesystem` row: after the project's, before the person's own).
 * Written in the session's own files (`sessionFilesDir`), which session
 * cleanup removes, so nothing is kept per session in dsh's or the person's
 * folders. Returns its path.
 */
export async function dshSkillsPatch(skillsDir: string): Promise<string> {
  const path = join(await sessionFilesDir(skillsDir), 'dsh-skills.patch.yml');
  await writeFileReplacing(
    path,
    stringify([{ id: 'skill-filesystem', config: { customSkillDirs: [skillsDir] } }])
  );
  return path;
}

/**
 * The version `dsh --version` printed on stdout: its first line, either the
 * bare version (as commander prints it) or `dsh <version>`. Anything else on
 * that line, later lines (an update notice naming another version) and
 * stderr (a Node warning) don't count. Null when the line is neither.
 */
export function dshPrintedVersion(stdout: string): string | null {
  const first = stdout.split(/\r?\n/).find((line) => line.trim()) ?? '';
  return first.trim().match(/^(?:dsh\s+)?v?(\d[^\s]*)$/)?.[1] ?? null;
}

/** The installed dsh's version, as `dsh --version` prints it. */
export async function dshVersion(binaryPath: string, input: AcpLaunchInput): Promise<string> {
  const { stdout } = await execProvider(binaryPath, ['--version'], {
    cwd: input.cwd,
    env: input.env,
    timeout: 15000,
  });
  return stdout.trim().split(/\s+/).at(-1) ?? '';
}

const fold = (path: string) => {
  const resolved = resolve(path);
  return process.platform === 'darwin' || process.platform === 'win32'
    ? resolved.toLowerCase()
    : resolved;
};

const contains = (parent: string, path: string) => {
  const from = relative(fold(parent), fold(path));
  return from === '' || (from !== '..' && !from.startsWith(`..${sep}`) && !isAbsolute(from));
};

/**
 * How `dsh --profile acp` runs. Its permission mode is fixed when it creates a
 * conversation and kept on resume, and ACP cannot change it, so every session
 * is created in its own default, workspace-write, without background commands.
 * Unless the session runs in full access, the ask gate is mounted, with the dsh version it was verified
 * with. In full access there is no gate (a subagent pins its approval policy
 * to `never`, so a gated call there could never run), and a call beyond the
 * workspace still asks to be widened, which full access allows.
 */
export async function dshLaunch(input: AcpLaunchInput): Promise<AcpLaunch> {
  const { binaryPath, cwd, env, runtimeMode } = input;
  const node = await dshNodeNotice(input);
  if (node && !node.runs) throw new Error(node.text);
  const launch = (args: string[]): AcpLaunch => ({
    command: binaryPath,
    args: ['--profile', 'acp', ...args],
    // A Switch session has no feedback surface, which is all its exporter sends.
    env: { ...env, DSH_PERMISSION_MODE: 'workspace-write', DSH_TELEMETRY_DISABLED: '1' },
  });
  const skills = input.skillsDir ? [await dshSkillsPatch(input.skillsDir)] : [];
  const patched = async (gated: boolean) =>
    [...skills, ...(await dshPatches(env, gated))].flatMap((patch) => ['--patch', patch]);
  if (runtimeMode === 'full-access') return launch(await patched(false));
  const version = await dshVersion(binaryPath, input);
  if (!DSH_GATE_VERSIONS.includes(version))
    throw new Error(
      `Switch's approval gate is verified with DeepSeek Harness ${DSH_GATE_VERSIONS.join(', ')}, not ${version || 'this version'}. Install it (npm install -g @deepseek-ai/dsh@${DSH_GATE_VERSIONS.at(-1)}), or run this agent with bypass permissions.`
    );
  // An edit auto-accepted in the workspace must not reach dsh's own settings,
  // where it could undo the gate at the next launch.
  if (
    runtimeMode === 'auto-accept-edits' &&
    [dshHome(env, cwd), dshStateDirectory(env)].some(
      (directory) => contains(cwd, directory) || contains(directory, cwd)
    )
  )
    throw new Error(
      "DeepSeek Harness's own settings are inside this agent's directory, where auto-accept-edits would let it change them. Give the agent a directory that does not contain them, or turn auto-accept-edits off."
    );
  return {
    ...launch(await patched(true)),
    rejectOutputLine: (output) =>
      /startup failed/.test(output) && output.includes('switch-ask-gate')
        ? `${GATE_NOT_LOADED} ${version}.`
        : undefined,
  };
}

const COMMAND_TOOLS = new Set(['bash', 'pwsh']);
const FILE_TOOLS = new Set(['write', 'edit']);
const SUBAGENT_TOOLS = new Set(['subagent', 'subagent_fork']);
// Exactly `mcp__<server>__<tool>`, with no `__` inside either part; anything
// else names no server and so asks.
const MCP_TOOL = /^mcp__([A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*)__([A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*)$/;

function field(call: AcpToolCall, key: string): string | undefined {
  const value = call.rawInput?.[key];
  return typeof value === 'string' && value.trim() ? value : undefined;
}

function truncate(value: string): string {
  const single = value.replace(/\s+/g, ' ').trim();
  return single.length <= 160 ? single : `${single.slice(0, 159)}…`;
}

/**
 * DeepSeek Harness's `dsh --profile acp`. It reports every tool call as kind
 * `other` titled with the tool's name, so its tools are typed and titled
 * here, and it asks permission by tool call id alone.
 */
export const deepseekHarnessAcp: AcpProviderHooks = {
  provider: 'deepseek-harness',
  label: 'DeepSeek Harness',
  defaultBinary: 'dsh',
  capabilities: {
    modelSwitchInSession: true,
    steering: false,
    resume: true,
    approvals: true,
    userInput: false,
  },
  launch: dshLaunch,
  nativeSkillsDir: true,
  nativeSkillsLiveChecked: true,
  // `customSkillDirs` is known for the versions Switch verifies its gate with;
  // any other version gets the list, full access included.
  nativeSkillsDirUsable: async (env, binaryPath) => {
    const run = await cliRun(binaryPath, ['--version'], env);
    return run?.ok === true && DSH_GATE_VERSIONS.includes(dshPrintedVersion(run.stdout) ?? '');
  },
  loginCommand: DSH_LOGIN,
  inheritEnv: [KEY, 'DEEPSEEK_BASE_URL', 'DSH_HOME', DSH_LOGIN_ROUTE],
  // `dsh web` serves its Web UI until stopped, so it never ends under Console's
  // piped runner: Console offers the key form instead.
  terminalLogin: true,
  unsupportedPlatforms: {
    win32:
      'DeepSeek Harness has not been verified with Switch on Windows, where its sandbox only partly confines commands.',
  },
  // `initialize` advertises no auth methods whether or not a key is set, so
  // the check reads where the key comes from instead of starting the agent.
  checkSignIn: async ({ binaryPath, cwd, env }) => checkDshSignIn({ binaryPath, cwd, env }),
  verifySignIn: verifyDshSignIn,
  mcpServerOf: (toolCall) => MCP_TOOL.exec(toolCall.title ?? '')?.[1],
  itemType: (toolCall): ItemType | undefined => {
    const name = toolCall.title ?? '';
    if (COMMAND_TOOLS.has(name)) return 'command_execution';
    // A write retried with wider `sandbox_permissions` reaches beyond the
    // workspace, so it is not an edit auto-accept-edits may allow unasked.
    const widened = field(toolCall, 'sandbox_permissions');
    if (FILE_TOOLS.has(name))
      return !widened || widened === 'workspace-write' ? 'file_change' : 'tool_call';
    if (SUBAGENT_TOOLS.has(name)) return 'subagent';
    return undefined;
  },
  toolTitle: (toolCall) => {
    const name = toolCall.title ?? '';
    if (COMMAND_TOOLS.has(name)) {
      const command = field(toolCall, 'command');
      return command ? truncate(command) : undefined;
    }
    if (FILE_TOOLS.has(name) || name === 'read') {
      const path = field(toolCall, 'file_path');
      return path ? `${name} ${path}` : undefined;
    }
    if (SUBAGENT_TOOLS.has(name)) {
      const task = field(toolCall, 'description') ?? field(toolCall, 'prompt');
      return task ? truncate(task) : undefined;
    }
    return undefined;
  },
};

export function createDeepseekHarnessAdapter(options: AcpAdapterOptions = {}): AcpAdapter {
  return createAcpAdapter(deepseekHarnessAcp, options);
}
