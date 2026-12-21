import { mkdir, statfs } from 'node:fs/promises';
import { arch, freemem, platform, release, totalmem } from 'node:os';
import { join } from 'node:path';
import {
  boxLoginRefusal,
  execProvider,
  expiryWords,
  findOnPath,
  givenLoginExpiry,
  keepsSignInFiles,
  modelProviderLabel,
  PROVIDER_RUNTIMES,
  type ProviderReadiness,
  providerRuntime,
  providerUnsupportedReason,
  readCliToolStatuses,
  SIGN_IN_ON_CLOUD,
  withSelfUpdateOff,
  worthTrying,
} from '@switch-console/agent-providers';
import { pluginRegistry } from '@switch-console/plugins/agents';
import type { BoxModelLogins } from './box/box-model-logins';
import type { LoginCheck, LoginVerdict } from './box/login-check';
import type { MeminfoReading } from './box/meminfo';
import type { RestState } from './box/rest';
import { NEWER_CONFIG_DETAIL, UNOBSERVABLE_DETAIL } from './config-problems';
import { bypassWithheldDetail, type DefinitionContext } from './device-policy';
import { ReasonedError } from './errors';
import { errorMessage, type Logger } from './log';
import { loginChecker } from './model-logins';
import type { ConfigPart } from './reconcile';
import type { AgentObservation, AgentRuntime, ProbeOptions } from './runtime';
import {
  type AgentAssignment,
  type AgentStatus,
  type Assignment,
  AGENT_SECRETS_FEATURE,
  BOX_CONTROLLER_FEATURES,
  CONTROLLER_FEATURES,
  type Platform,
  RESTART_FEATURE,
  UNSUPERVISED_FEATURE,
  type ProcessState,
  isProvider,
  PROTOCOL_VERSION,
  type Provider,
  type ProviderStatus,
  type ReasonCode,
  type StatusReport,
  type ToolStatus,
  type UpdatedBy,
} from './schemas';
import type { GivenLogin, LoginProblem, SealedLogins } from './sealed-logins';
import type { SkillsProblem } from './skill-delivery';
import type { AgentRow, ControllerStore } from './store';

export const PROVIDER_TTL_MS = 10 * 60 * 1000;
/**
 * How long a check that found no CLI stands: looking again is only PATH
 * lookups, so a CLI installed while the controller runs is found within about
 * a minute rather than at the next ten-minute check.
 */
export const MISSING_PROVIDER_TTL_MS = 60 * 1000;
/**
 * A check this close to its expiry counts as expired, so a sweep that runs a
 * little early (a timer firing on the TTL itself) does not leave it a whole
 * further period.
 */
export const STALE_SLACK_MS = 5_000;
// A first run may unpack the CLI's own runtime (OpenCode's Bun) before printing.
const VERSION_TIMEOUT_MS = 30_000;
const DETAIL_LIMIT = 1000;
/** A launch this recent with nothing alive yet is still starting, not crashed. */
export const LAUNCH_GRACE_MS = 15_000;

export function contractPlatform(): Platform {
  const os = platform();
  return {
    os: os === 'darwin' ? 'macos' : os === 'win32' ? 'windows' : os,
    arch: arch(),
    os_version: release(),
  };
}

/** A provider's CLI, its version, and why none was read when it was not. */
export type LocatedProvider = {
  path: string;
  version: string | null;
  versionProblem: string | null;
};

/**
 * The tools Switch sets up for a session whose agent has a GitHub grant: `ok`
 * when on PATH, `missing` when not. Its helpers do not run on Windows, so
 * there both are `unsupported`, and such an agent uses the machine's own
 * sign-in.
 *
 * Then each vendor command-line tool a session here has set up, from the
 * machine's tool folder (`cliToolsBase`): `ok` once its pinned build is
 * installed, `missing` when the last install failed, `unsupported` where the
 * catalog has no build for this machine. A tool no session has needed yet is
 * not named.
 */
export async function toolStatuses(
  path: string | undefined,
  os: NodeJS.Platform,
  cliBase: string
): Promise<ToolStatus[]> {
  return [...(await gitHubToolStatuses(path, os)), ...(await readCliToolStatuses(cliBase))];
}

async function gitHubToolStatuses(
  path: string | undefined,
  os: NodeJS.Platform
): Promise<ToolStatus[]> {
  const tools = ['git', 'gh'];
  if (os === 'win32') return tools.map((tool) => ({ tool, state: 'unsupported' }));
  return Promise.all(
    tools.map(
      async (tool) =>
        ({ tool, state: (await findOnPath(tool, path)) !== null ? 'ok' : 'missing' }) as const
    )
  );
}

/** Finds a provider's CLI on this machine. */
export interface ProviderLocator {
  locate(provider: Provider): Promise<LocatedProvider | null>;
}

/**
 * Looks each provider's CLI up on `PATH` under the names its plugin declares,
 * as Console's dependency detection does, and asks it for its version. `path`
 * is read on every lookup, so a PATH refreshed since start is the one used.
 */
/**
 * Where an agent's sessions stand, the most awake first, from its live
 * watcher's own report: `waking`, then `active`, then `parked`. Null when the
 * watcher is not live, reports no sessions, or is too old to report them.
 */
export function sessionStateOf(
  observation: AgentObservation
): 'active' | 'waking' | 'parked' | null {
  if (!observation.alive || !observation.health?.current) return null;
  const states = Object.values(observation.health.sessions ?? {});
  if (states.includes('waking')) return 'waking';
  if (states.includes('active')) return 'active';
  if (states.includes('parked')) return 'parked';
  return null;
}

/**
 * How many of an agent's sessions are awake (active or waking). A host too old
 * to say where its sessions stand counts every placement, as before, so it is
 * never taken for idle.
 */
export function awakeSessions(
  health: NonNullable<AgentObservation['health']>,
  placements: number
): number {
  if (!health.sessions) return placements;
  return Object.values(health.sessions).filter((state) => state !== 'parked').length;
}

export class PathProviderLocator implements ProviderLocator {
  /**
   * `probeHome` is the home CLIs run with to print their version: some
   * (OpenCode) write there before printing, and the controller's user may have
   * none it can write in. Kept between probes, so a runtime a CLI unpacks on
   * its first run is unpacked once.
   */
  constructor(
    private readonly path: () => string | undefined,
    private readonly probeHome: string
  ) {}

  async locate(provider: Provider): Promise<LocatedProvider | null> {
    const plugin = pluginRegistry.get(provider);
    if (!plugin) throw new Error(`No provider plugin is registered for '${provider}'.`);
    const dependency = plugin.capabilities.hostDependency;
    if (providerUnsupportedReason(provider, process.platform) !== null) return null;
    for (const name of dependency.binaryNames) {
      const candidate = await findOnPath(name, this.path());
      if (candidate === null) continue;
      if (dependency.skipVersionProbe)
        return { path: candidate, version: null, versionProblem: null };
      return {
        path: candidate,
        ...(await readVersion(
          candidate,
          dependency.versionArgs ?? ['--version'],
          { ...homeEnv(dependency.versionHomeEnv ?? {}), ...dependency.versionEnv },
          this.probeHome
        )),
      };
    }
    return null;
  }
}

/**
 * `relative`'s variables as paths under this process's home, leaving out any
 * its environment sets: they name where a CLI installed into this home keeps
 * its builds, which the probe's own home would hide.
 */
function homeEnv(relative: Readonly<Record<string, string>>): Record<string, string> {
  const home = process.env.HOME;
  if (!home) return {};
  return Object.fromEntries(
    Object.entries(relative)
      .filter(([name]) => !process.env[name])
      .map(([name, path]) => [name, join(home, path)])
  );
}

/** The version a CLI prints, or why none could be read. */
async function readVersion(
  binary: string,
  args: string[],
  versionEnv: Readonly<Record<string, string>>,
  home: string
): Promise<{ version: string | null; versionProblem: string | null }> {
  try {
    await mkdir(home, { recursive: true, mode: 0o700 });
    const { stdout, stderr } = await execProvider(binary, args, {
      timeout: VERSION_TIMEOUT_MS,
      env: {
        ...process.env,
        ...versionEnv,
        HOME: home,
        XDG_CONFIG_HOME: join(home, '.config'),
        XDG_DATA_HOME: join(home, '.local', 'share'),
        XDG_STATE_HOME: join(home, '.local', 'state'),
        XDG_CACHE_HOME: join(home, '.cache'),
      },
    });
    const output = `${stdout}\n${stderr}`;
    const version = output.match(/\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?/)?.[0] ?? null;
    return version
      ? { version, versionProblem: null }
      : { version: null, versionProblem: `printed no version: ${lastLine(output)}` };
  } catch (error) {
    const failed = error as NodeJS.ErrnoException & {
      killed?: boolean;
      code?: number | string;
      stderr?: string;
      stdout?: string;
    };
    const versionProblem = failed.killed
      ? `timed out after ${VERSION_TIMEOUT_MS / 1000} s`
      : typeof failed.code === 'number'
        ? `exited ${failed.code}: ${lastLine(`${failed.stdout ?? ''}\n${failed.stderr ?? ''}`)}`
        : errorMessage(error);
    return { version: null, versionProblem: versionProblem.slice(0, 300) };
  }
}

function lastLine(output: string): string {
  return (
    output
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean)
      .at(-1) ?? '(nothing)'
  );
}

export function providerStatusFrom(
  provider: Provider,
  located: LocatedProvider | null,
  readiness: ProviderReadiness | null,
  checkedAt: string
): ProviderStatus {
  if (!located)
    return {
      provider,
      installed: false,
      version: null,
      auth: 'unknown',
      auth_source: null,
      checked_at: checkedAt,
      reason: 'provider_not_installed',
    };
  const base = {
    provider,
    installed: true,
    version: located.version,
    ...(located.versionProblem ? { version_problem: located.versionProblem } : {}),
    checked_at: checkedAt,
  };
  if (!readiness) return { ...base, auth: 'unknown', auth_source: null, reason: 'internal' };
  const said = readiness.message ? { auth_problem: readiness.message.slice(0, 300) } : {};
  switch (readiness.status) {
    case 'authenticated':
      // Signed in, but not with the login the person may expect (Kiro's
      // stored login over its KIRO_API_KEY): said beside "signed in".
      return {
        ...base,
        auth: 'ok',
        auth_source: 'local',
        ...(readiness.warning ? { auth_problem: readiness.warning.slice(0, 300) } : {}),
      };
    case 'unauthenticated':
    case 'unconfigured':
      return {
        ...base,
        auth: 'missing',
        auth_source: null,
        reason: 'provider_login_missing',
        ...said,
        ...(readiness.loginHelps === false ? { login_helps: false } : {}),
      };
    case 'unconfirmed':
      return { ...base, auth: 'unconfirmed', auth_source: null, ...said };
    case 'unknown':
      return {
        ...base,
        auth: 'unknown',
        auth_source: null,
        ...said,
        ...(readiness.loginHelps === false ? { login_helps: false } : {}),
      };
  }
}

/**
 * A provider as last checked: its status, its CLI, the login Switch gave the
 * machine when that is what agents use, and why a given login is not used.
 */
/** Provider checks made elsewhere, for {@link ProviderStatuses.seed}: each status and where its CLI was found. */
export type ProviderSeed = { status: ProviderStatus; path: string | null }[];

/**
 * What a test prompt (`verifySignIn`) last said of the machine's own login,
 * and what the CLI's own check said when it ran. The verdict stands for as
 * long as the CLI's check goes on saying the same, so a periodic check, which
 * never sends one, does not undo it.
 */
type TestedLogin = { checked: string; verdict: ProviderReadiness };

type ProviderEntry = {
  status: ProviderStatus;
  path: string | null;
  at: number;
  /** The test prompt's verdict on the machine's own login, while it stands. */
  tested: TestedLogin | null;
  login: GivenLogin | null;
  problem:
    | LoginProblem
    | { code: 'provider_login_expired' | 'login_rejected' | 'login_not_checked'; message: string }
    | null;
  /** Which check this is, in the order they started. */
  sequence: number;
  /**
   * The sign-in check of a given login did not run: checked again before the
   * login is next used, but swept no sooner than any other check.
   */
  unchecked: boolean;
};

/** Whether a check has outlived its TTL (shorter for a CLI not found), less the slack. */
function expired(entry: Pick<ProviderEntry, 'status' | 'at'>, now: number): boolean {
  const ttl = entry.status.installed ? PROVIDER_TTL_MS : MISSING_PROVIDER_TTL_MS;
  return now - entry.at >= ttl - STALE_SLACK_MS;
}

/** Whether a check is to be made again before what it found is used. */
function due(entry: ProviderEntry | undefined, now: number): boolean {
  return !entry || entry.unchecked || expired(entry, now);
}

/**
 * Why a given login can't be used on this machine, and what to give instead, in
 * words main's Console shows as they are. Nothing of the login's secret: what
 * it holds is read only to name a model or region the box can't call.
 */
export function unusableLoginMessage(
  login: Pick<GivenLogin, 'provider' | 'kind' | 'credential'>
): string {
  const refusal = boxLoginRefusal(
    PROVIDER_RUNTIMES.find((runtime) => runtime.id === login.provider) ?? null,
    login
  );
  if (refusal) return refusal;
  if (login.provider === 'codex' && login.kind === 'auth-json')
    return 'Switch Cloud uses a Codex sign-in file only when it holds a ChatGPT sign-in (from `codex login`). Sign Codex in with the browser, or add an OpenAI API key.';
  if (login.provider === 'opencode' && login.kind === 'auth-json')
    return 'Switch Cloud uses an OpenCode sign-in file only when it holds a ChatGPT sign-in. Give OpenCode an OpenCode Go API key instead.';
  if ((login.provider === 'pi' || login.provider === 'cline') && login.kind === 'auth-json')
    return `Switch Cloud uses a sign-in for ${login.provider === 'pi' ? 'Pi' : 'Cline'} only when it holds a ChatGPT sign-in. Sign it in with the browser again, or give it a model provider key.`;
  if (login.provider === 'antigravity' && login.kind === 'vertex')
    return 'Antigravity on Switch Cloud runs on Vertex AI only at location global. Give it a Vertex AI login at global, or sign it in with Google.';
  if (login.provider === 'antigravity' && login.kind === 'api-key')
    return "Switch Cloud can't use a Gemini API key for Antigravity here: this server doesn't offer it. Give it a Vertex AI login at global, or sign it in with Google.";
  if (login.provider === 'claude' && login.kind === 'vertex')
    return "Switch Cloud can't use Vertex AI in this login's region. Give it a Claude setup token or API key, or a Vertex AI login in a region with its own endpoint.";
  if (login.kind === 'model-key')
    return `Switch Cloud can't run ${login.provider} on this model provider login: on Switch Cloud it takes only the model providers its Sign in lists, with no endpoint of its own, and Bedrock only in a region the gateway calls. Give it one of those instead.`;
  if (login.provider === 'claude' && login.kind === 'bedrock')
    return "Switch Cloud can't use Amazon Bedrock for Claude Code here: its region isn't one the box's gateway calls, or this server doesn't offer it. Give it a Claude setup token or API key instead.";
  if (login.provider === 'cursor' && login.kind === 'api-key')
    return "This server doesn't offer Cursor API keys on Switch Cloud. Sign Cursor in with the browser instead.";
  return `Switch Cloud can't use this ${login.provider} login. Give it an API key instead.`;
}

/**
 * Fixed words, by who checked the key (`checker`, as `loginChecker` names
 * them; Google for a Vertex AI login): nothing the provider said, and nothing
 * of the key.
 */
export function loginRejected(
  provider: Provider,
  verdict: 'rejected' | 'unsubscribed' | 'no_model',
  checker: string | null = null
): string {
  if (verdict === 'no_model')
    return `The model this login runs on isn't served in this login's region, so ${checker ?? 'the model provider'} couldn't try the key on it. Name a model it serves there.`;
  // An OpenCode Go key, OpenCode's or Pi's: only OpenCode Go says `unsubscribed`.
  if (
    checker === 'OpenCode Go' ||
    (checker === null && (provider === 'opencode' || verdict === 'unsubscribed'))
  )
    return verdict === 'unsubscribed'
      ? 'This key works, but its OpenCode account has no OpenCode Go subscription. Subscribe at opencode.ai, or use a key from an account that has one.'
      : "OpenCode Go didn't accept this key. Check it's copied in full and still active.";
  if (provider === 'codex')
    return "OpenAI didn't accept this key. Check it's copied in full and still active.";
  if (checker && checker !== 'Google')
    return `${checker} didn't accept this key. Check it's copied in full, still active, and can use the model it names.`;
  return "Google didn't accept this key.";
}

/**
 * When a given login stops working by itself, and what to say of it: where
 * the login says (a short-term Bedrock API key), else where its check
 * learned it (`learned`: a GitHub token's expiry, which GitHub names).
 */
export function givenLoginExpiryWords(
  login: Pick<GivenLogin, 'kind' | 'credential'>,
  learned: string | undefined
): { at: number; expired: string; expiring: string } | null {
  const fromKey = givenLoginExpiry(login);
  const at = fromKey ?? (learned ? new Date(learned) : null);
  if (!at || Number.isNaN(at.getTime())) return null;
  const when = expiryWords(at);
  return fromKey
    ? {
        at: at.getTime(),
        expired: `its short-term Bedrock API key stopped working by ${when}. Give it a new key, or a long-term one.`,
        expiring: `This short-term Bedrock API key stops working by ${when}, or sooner with the AWS session it was made from. Give a long-term key so agents keep working after that.`,
      }
    : {
        at: at.getTime(),
        expired: `it expired at ${when}. Give it a new one.`,
        expiring: `This login expires at ${when}.`,
      };
}

/**
 * `status` for a given login its provider turned down before it ever signed in
 * here: not signed in, saying why, rather than expired.
 */
function notAccepted(status: ProviderStatus, message: string): ProviderStatus {
  return {
    ...status,
    auth: 'missing',
    auth_source: 'sealed',
    reason: 'provider_login_missing',
    auth_problem: message.slice(0, 300),
  };
}

/**
 * What a check said of a given login (`said`), as `the <provider> login given
 * to this machine <verb>`. A box model login's is said as is: the status
 * names that login (`The box's … login didn't work`).
 */
function givenLoginWords(
  provider: Provider,
  login: GivenLogin,
  verb: string,
  said: string | undefined
): string {
  if (login.boxModelLogin && said) return said;
  return `The ${provider} login given to this machine ${verb}${said ? `: ${said}` : '.'}`;
}

function loginNotChecked(provider: Provider, checker: string | null): string {
  if (checker === 'OpenCode Go' || (checker === null && provider === 'opencode'))
    return "Couldn't reach OpenCode Go to check this key. It will be checked again.";
  if (provider === 'codex')
    return "Couldn't reach OpenAI to check this key. It will be checked again.";
  return `Couldn't reach ${checker ?? 'Google'} to check this key. It will be checked again.`;
}

/** The least time between two checks of one provider prompted by refused turns. */
export const REFUSAL_RECHECK_GAP_MS = 5 * 60 * 1000;

/** A box model login's key among those refused (`ProviderStatuses.refusedBoxLogins`). */
function boxLoginKey(provider: Provider, revision: string): string {
  return `${provider}\n${revision}`;
}

/** Whether a check's problem says the login was refused: not taken here, rejected, or not signing in. */
function refusedBy(problem: { code: string } | null): boolean {
  return (
    problem?.code === 'login_rejected' ||
    problem?.code === 'provider_login_expired' ||
    problem?.code === 'provider_login_missing'
  );
}

/**
 * The box model login an agent picked (`modelLogin`) was refused: its start
 * fails saying so, rather than running on another login.
 */
export class ChosenBoxLoginRefused extends ReasonedError {
  constructor(message: string) {
    super('provider_login_expired', message);
    this.name = 'ChosenBoxLoginRefused';
  }
}

/**
 * Each provider's installation and login, checked at most every ten minutes
 * (a CLI not found, every minute) unless a recheck is forced. A check that finds something different calls
 * `onChange`, so the next status report carries it.
 *
 * The machine's own login comes first: an agent uses a login Switch gave the
 * machine (`sealed`) only for a provider it has none of its own for, and only
 * once the provider signs in with it.
 */
export class ProviderStatuses {
  private readonly entries = new Map<Provider, ProviderEntry>();
  private refreshing: Promise<void> | null = null;
  /** What the test prompt said of each provider's given login when it was given or rechecked, by revision. */
  private readonly givenTests = new Map<
    Provider,
    { revision: string; verdict: ProviderReadiness }
  >();
  /** Each provider's given-login verdict, by revision (`loginVerdict`). */
  private readonly verdicts = new Map<
    Provider,
    { revision: string; verdict: Exclude<LoginVerdict, 'unreachable'> }
  >();
  /**
   * The verdict on each box model login an agent picked over its provider's
   * (`chosenBoxLogin`), by provider and revision, until a forced check of the
   * provider (`check` with `verify`).
   */
  private readonly chosenVerdicts = new Map<string, LoginVerdict>();
  /** The box model logins whose check refused them for a provider, by provider and revision (`boxLoginKey`). */
  private readonly refusedBoxLogins = new Set<string>();
  /** The revision of each provider's given login once it has signed in here. */
  private readonly accepted = new Map<Provider, string>();
  private givenDisabled = false;
  private checks = 0;
  /** The last refusal each agent reported (`signInRefused`), so each is acted on once. */
  private readonly refusalsSeen = new Map<string, string>();
  /** When each provider was last checked again after a refusal. */
  private readonly refusalRechecks = new Map<Provider, number>();

  constructor(
    private readonly deps: {
      /**
       * The providers this controller offers (`providersFor`, and on a box
       * `offeredOnBox`): the only ones checked or reported. A function where
       * that can change while it runs (a box, as its server says).
       */
      providers: readonly Provider[] | (() => readonly Provider[]);
      /**
       * Box mode: a given login's own check (`checkLogin`), the gateway's
       * `usable`, and a sign-in check that did not run being held rather than
       * read as expired. Off, a given login is checked as before.
       */
      box: boolean;
      locator: ProviderLocator;
      runtime: Pick<AgentRuntime, 'probe'>;
      /**
       * A real test of a provider's own login (one short prompt), for those
       * whose status command only says a login is there, or cannot read it.
       * Null when the provider has none, or nothing to try. Costs a request,
       * so `check` runs it only when asked to (a login given or rechecked),
       * and, for a provider whose runtime says so (`verifyOnStart`: Claude
       * Code), on any check while its login is not known to work.
       */
      verify?: (provider: Provider, binaryPath: string) => Promise<ProviderReadiness | null> | null;
      /** The logins Switch gives this machine; null when it cannot open any. */
      sealed: SealedLogins | null;
      /**
       * Whether this machine can use a given login: with the provider gateway
       * on, only one the gateway can front. Absent: any login can be used.
       */
      usable?: (login: GivenLogin) => boolean;
      /**
       * A given login's own check with its provider, after the CLI signs in
       * with it (a Vertex AI login asks Google for a token). Absent: the CLI's
       * check is the whole check.
       */
      checkLogin?: LoginCheck;
      /**
       * Box mode: the box's model logins, which a provider with no login of
       * its own signs in with (`box-model-logins.ts`). Absent: none.
       */
      boxModelLogins?: Pick<BoxModelLogins, 'resolve' | 'refusal'>;
      probeCwd: string;
      now: () => number;
      log: Logger;
      onChange: () => void;
    }
  ) {}

  /** The providers offered now (`providers`). */
  offered(): readonly Provider[] {
    const { providers } = this.deps;
    return typeof providers === 'function' ? providers() : providers;
  }

  /**
   * Takes provider checks made before this controller started (Switch
   * Console's, as onboarding opens) as its own, so its first report already
   * carries them rather than waiting on checks of its own.
   *
   * Only what no login given to the machine could change: a provider signed
   * in on its own, or not installed. Any other is checked here as usual, and
   * so is one already checked here or checked longer ago than the TTL.
   */
  seed(seeds: ProviderSeed): void {
    let changed = false;
    for (const { status, path } of seeds) {
      if (
        !isProvider(status.provider) ||
        !this.offered().includes(status.provider) ||
        this.entries.has(status.provider)
      )
        continue;
      const own = status.auth === 'ok' && status.auth_source === 'local';
      if (!own && status.installed) continue;
      const at = Date.parse(status.checked_at);
      if (!Number.isFinite(at) || expired({ status, at }, this.deps.now())) continue;
      this.entries.set(status.provider, {
        status,
        path,
        at,
        tested: null,
        login: null,
        problem: null,
        sequence: 0,
        unchecked: false,
      });
      changed = true;
    }
    if (changed) this.deps.onChange();
  }

  /**
   * Records that the provider's own CLI has just signed in (a browser sign-in
   * that ended with Cursor's or Antigravity's login kept where agents read
   * it), as its own login, before any check confirms it: the CLI said so, and
   * its check takes most of a minute on a box. It counts as fresh, so
   * starting an agent on it doesn't wait on a check (`givenLogin` checks a
   * stale entry first); the check the caller starts behind it replaces it
   * with what the provider's own check says, and a later check that knows
   * more always wins over this (`sequence`). Nothing is recorded for a
   * provider never located here.
   */
  signedInByItsCli(provider: Provider): ProviderStatus | null {
    const previous = this.entries.get(provider);
    if (!previous || !previous.status.installed) return null;
    const at = this.deps.now();
    const status: ProviderStatus = {
      ...previous.status,
      auth: 'ok',
      auth_source: 'local',
      checked_at: new Date(at).toISOString(),
    };
    delete status.reason;
    delete status.auth_problem;
    this.entries.set(provider, {
      ...previous,
      status,
      at,
      // A new login: what a test said of the one before is not about it.
      tested: null,
      login: null,
      problem: null,
      sequence: ++this.checks,
      unchecked: false,
    });
    if (fingerprintProvider(previous.status) !== fingerprintProvider(status)) this.deps.onChange();
    return status;
  }

  /** Every check made so far, with where each provider's CLI was found: what `seed` takes. */
  results(): ProviderSeed {
    return this.offered().flatMap((provider) => {
      const entry = this.entries.get(provider);
      return entry ? [{ status: entry.status, path: entry.path }] : [];
    });
  }

  /**
   * Checks one provider now, its own login first, then one given to the
   * machine. With `verify` (a login given or rechecked), a login the provider
   * says it has, or may have, is also tried with a test prompt where it has
   * one. So is the machine's own login on any check while it is not known
   * to work here, for a provider whose runtime asks for that
   * (`verifyOnStart`: Claude Code), unless `verify` is false. Otherwise
   * never, as on a periodic check, and the last test's verdict stands for as
   * long as the CLI's own check says the same.
   */
  async check(provider: Provider, options: { verify?: boolean } = {}): Promise<ProviderStatus> {
    const sequence = ++this.checks;
    // A forced check (a login given or rechecked, a refusal an agent reported)
    // asks again of the box model logins agents picked, too: one refused may
    // have been fixed since, one accepted revoked.
    if (options.verify === true) this.forgetChosenVerdicts(provider);
    const at = this.deps.now();
    const checkedAt = new Date(at).toISOString();
    const unasked = this.testDue(provider) && options.verify !== false;
    const located = await this.deps.locator.locate(provider);
    const own = located ? await this.probe(provider, located.path, null) : null;
    const checked = own ? `${own.status}\n${own.message}` : null;
    let readiness = own;
    let tested: TestedLogin | null = null;
    if (located && own && checked !== null && worthTrying(own.status)) {
      const verdict =
        options.verify === true || unasked ? await this.tryLogin(provider, located.path) : null;
      const held = this.entries.get(provider)?.tested;
      if (verdict) {
        readiness = verdict;
        // A test that could not tell is shown once, not kept.
        if (verdict.status !== 'unknown') tested = { checked, verdict };
      } else if (held && held.checked === checked) {
        readiness = held.verdict;
        tested = held;
      }
    }
    let status = providerStatusFrom(provider, located, readiness, checkedAt);
    let login: GivenLogin | null = null;
    let problem: ProviderEntry['problem'] = null;
    // The sign-in check of a given login did not run: not cached (see below).
    let unchecked = false;
    // The box's model logins could not be fetched: not cached either.
    let boxUnreached = false;
    // A sign-in the box keeps that worked, whose check now can't tell (agy
    // timed out, say), is still what agents use: moving them to a given login
    // would restart them onto it and back once the next check says signed in.
    const keptHeld = this.entries.get(provider);
    const keptStands =
      this.deps.box &&
      located !== null &&
      (readiness === null || readiness.status === 'unknown') &&
      keepsSignInFiles(providerRuntime(provider).box) &&
      keptHeld?.status.auth === 'ok' &&
      keptHeld.status.auth_source === 'local' &&
      keptHeld.login === null;
    if (keptStands) {
      status = { ...keptHeld.status, checked_at: checkedAt };
      unchecked = true;
    } else if (
      located &&
      readiness?.status !== 'authenticated' &&
      this.deps.sealed &&
      !this.givenDisabled
    ) {
      // A box model login its check refused is skipped for the next one that
      // fits, if any; with none, the refusal is what the provider shows.
      if (options.verify === true) this.forgetRefusedBoxLogins(provider);
      const base = status;
      const tried = new Set<string>();
      const unreached = () => {
        boxUnreached = true;
      };
      let given = await this.givenOrBox(provider, unreached);
      for (;;) {
        ({ status, login, problem, unchecked } = await this.applyGiven(
          provider,
          located.path,
          base,
          given,
          options
        ));
        const fromBox = given && 'login' in given && given.login.boxModelLogin ? given.login : null;
        if (!fromBox || !refusedBy(problem)) break;
        this.refusedBoxLogins.add(boxLoginKey(provider, fromBox.revision));
        tried.add(fromBox.revision);
        const next = await this.givenOrBox(provider, unreached);
        if (!next || !('login' in next) || tried.has(next.login.revision)) break;
        given = next;
      }
    }
    // On a box, a provider signs in only with a login Switch gives it (or one
    // the box keeps, which has no `provider_login_missing` problem): with none
    // given it is not signed in, whatever its own check could or couldn't tell.
    // That check can fail to answer (Codex's has a deadline it can run out of
    // while a box starts, and none runs before the agents container's
    // launcher links), which is no reason to say a sign-in could not be
    // checked when there is none to check.
    if (
      this.deps.box &&
      status.auth === 'unknown' &&
      status.auth_source === null &&
      problem?.code === 'provider_login_missing'
    ) {
      this.deps.log.warn('A provider’s own sign-in check did not answer; none was given', {
        provider,
        said: readiness?.message ?? null,
      });
      status = { ...status, auth: 'missing', reason: 'provider_login_missing' };
      delete status.login_helps;
    }
    // On Switch Cloud nobody can run the CLI's login command, which is what
    // its own check advises: the person signs in from Switch Console.
    if (
      this.deps.box &&
      status.auth === 'missing' &&
      status.auth_source !== 'sealed' &&
      status.login_helps !== false
    )
      status = { ...status, auth_problem: SIGN_IN_ON_CLOUD };
    if (status.reason === undefined) delete status.reason;
    if (status.auth_problem === undefined) delete status.auth_problem;
    // Said of the machine's own login, which a given login now stands in for.
    if (status.auth_source === 'sealed') delete status.login_helps;
    const previous = this.entries.get(provider);
    // A check that started before the one already recorded knows less.
    if (previous && previous.sequence > sequence) return previous.status;
    this.entries.set(provider, {
      status,
      path: located?.path ?? null,
      at,
      tested,
      login,
      problem,
      sequence,
      // One that couldn't fetch the box's model logins is checked again
      // before its next use too: the login it keeps may have been removed.
      unchecked: unchecked || boxUnreached,
    });
    if (
      !previous ||
      fingerprintProvider(previous.status) !== fingerprintProvider(status) ||
      previous.login?.revision !== login?.revision
    )
      this.deps.onChange();
    return status;
  }

  /**
   * What a check makes of `given`, the provider's own login or the box's
   * model login it would sign in with, over `base`, what its CLI said of the
   * machine's own login: the status, the login its agents use, the problem
   * shown, and whether the sign-in check did not run.
   */
  private async applyGiven(
    provider: Provider,
    path: string,
    base: ProviderStatus,
    given: { login: GivenLogin } | { problem: LoginProblem } | null,
    options: { verify?: boolean }
  ): Promise<{
    status: ProviderStatus;
    login: GivenLogin | null;
    problem: ProviderEntry['problem'];
    unchecked: boolean;
  }> {
    let status = base;
    let login: GivenLogin | null = null;
    let problem: ProviderEntry['problem'] = null;
    let unchecked = false;
    if (
      this.deps.box &&
      given &&
      'login' in given &&
      this.deps.usable &&
      !this.deps.usable(given.login)
    ) {
      // A login this machine can't use (with the provider gateway on, one it
      // can't front) is refused at once, saying why and what to give instead,
      // rather than as a sign-in check that "did not run".
      const message = unusableLoginMessage(given.login);
      problem = { code: 'provider_login_missing', message };
      status = {
        ...status,
        auth: 'missing',
        auth_source: 'sealed',
        reason: 'provider_login_missing',
        auth_problem: message,
      };
    } else if (given && 'login' in given) {
      // A login given or rechecked is also tried with a real request
      // (Claude's test prompt): the CLI's own check only says it is there.
      let signedIn = await this.probe(provider, path, given.login, {
        verify: options.verify === true,
      });
      const heldTest = this.givenTests.get(provider);
      if (options.verify === true) {
        if (signedIn && signedIn.status !== 'unknown')
          this.givenTests.set(provider, { revision: given.login.revision, verdict: signedIn });
      } else if (
        signedIn?.status === 'authenticated' &&
        heldTest?.revision === given.login.revision &&
        heldTest.verdict.status !== 'authenticated'
      )
        // The test this login failed when it was given or rechecked stands:
        // a periodic check sends none, and the CLI's own check takes a key as given.
        signedIn = heldTest.verdict;
      const tested = this.givenTests.get(provider);
      const expiry = givenLoginExpiryWords(
        given.login,
        signedIn?.expiresAt ??
          (tested?.revision === given.login.revision ? tested.verdict.expiresAt : undefined)
      );
      // One past its expiry is not tried: it would only be refused.
      const lapsed = expiry !== null && expiry.at <= this.deps.now();
      let verdict: LoginVerdict = 'ok';
      if (this.deps.box && signedIn?.status === 'authenticated' && !lapsed) {
        verdict = await this.loginVerdict(provider, given.login, options.verify === true);
        if (verdict === 'unreachable')
          // Nothing is known about the key: handled as a check that didn't run.
          signedIn = { status: 'unknown', message: '', models: [] };
      }
      // Expired only once it has worked here: a login that never signed in
      // was not accepted, which the person who gave it is told as such.
      const workedBefore = this.accepted.get(provider) === given.login.revision;
      if (verdict === 'rejected' || verdict === 'unsubscribed' || verdict === 'no_model') {
        const rejected = loginRejected(provider, verdict, loginChecker(given.login));
        problem = { code: 'login_rejected', message: rejected };
        status = workedBefore
          ? {
              ...status,
              auth: 'expired',
              auth_source: 'sealed',
              reason: 'provider_login_expired',
              auth_problem: rejected,
            }
          : notAccepted(status, rejected);
      } else if (lapsed && signedIn !== null && signedIn.status !== 'unknown') {
        // Past its expiry it reads expired, saying when, whatever its check said.
        problem = {
          code: 'provider_login_expired',
          message: givenLoginWords(provider, given.login, 'has expired', expiry.expired),
        };
        status = {
          ...status,
          auth: 'expired',
          auth_source: 'sealed',
          reason: 'provider_login_expired',
          auth_problem: problem.message.slice(0, 300),
        };
      } else if (signedIn?.status === 'authenticated') {
        login = given.login;
        this.accepted.set(provider, given.login.revision);
        // What the machine's own check said is not about the login agents
        // use now; what the check with that login warns of is (a login kept
        // on the machine that wins over the given key, say).
        const said = [signedIn.warning, expiry?.expiring].filter(Boolean).join(' ');
        status = {
          ...status,
          auth: 'ok',
          auth_source: 'sealed',
          reason: undefined,
          auth_problem: said ? said.slice(0, 300) : undefined,
        };
      } else if (this.deps.box && (signedIn === null || signedIn.status === 'unknown')) {
        // The sign-in check did not run: on a split box, the agents
        // container's launcher isn't linked yet, as just after the box wakes.
        // That says nothing about the login, so it isn't marked expired. A
        // login held from a check that signed in, at this revision, is kept;
        // otherwise none is used yet. Either way the result isn't cached, so
        // the next use checks again (login-after-wake defect, 1 Nov).
        unchecked = true;
        const held = this.entries.get(provider);
        const kept =
          held?.login &&
          held.status.auth === 'ok' &&
          held.status.auth_source === 'sealed' &&
          held.login.revision === given.login.revision
            ? held.login
            : null;
        login = kept;
        // A revision Google already accepted stays in use meanwhile.
        const notChecked = loginNotChecked(provider, loginChecker(given.login));
        if (verdict === 'unreachable' && !kept)
          problem = { code: 'login_not_checked', message: notChecked };
        status = kept
          ? {
              ...status,
              auth: 'ok',
              auth_source: 'sealed',
              reason: undefined,
              auth_problem: undefined,
            }
          : {
              ...status,
              auth: 'unknown',
              auth_source: 'sealed',
              reason: undefined,
              auth_problem:
                verdict === 'unreachable'
                  ? notChecked
                  : `The sign-in check of the ${provider} login given to this machine did not run.`,
            };
      } else if (
        (signedIn?.status === 'unauthenticated' || signedIn?.status === 'unconfigured') &&
        !workedBefore
      ) {
        // Refused before it ever signed in here (a key turned down, or a
        // model the CLI won't run): not accepted, saying why.
        problem = {
          code: 'login_rejected',
          message: givenLoginWords(provider, given.login, 'was not accepted', signedIn.message),
        };
        status = notAccepted(status, problem.message);
      } else {
        problem = {
          code: 'provider_login_expired',
          message: givenLoginWords(provider, given.login, 'does not sign in', signedIn?.message),
        };
        status = {
          ...status,
          auth: 'expired',
          auth_source: 'sealed',
          reason: 'provider_login_expired',
          auth_problem: problem.message.slice(0, 300),
        };
      }
    } else if (given) {
      // With nothing given, a provider whose browser sign-in a box keeps (Cursor, Antigravity) has its own check as the whole answer.
      const keptOnBox =
        this.deps.box &&
        given.problem.code === 'provider_login_missing' &&
        keepsSignInFiles(providerRuntime(provider).box);
      if (!keptOnBox) {
        problem = given.problem;
        // A check that says signing in would not help (Node too old for the
        // CLI, say) says what to fix; that no login was given does not.
        if (status.login_helps !== false || problem.code !== 'provider_login_missing')
          status = { ...status, auth_problem: problem.message.slice(0, 300) };
      }
    } else {
      const held = this.entries.get(provider);
      login = held?.login ?? null;
      problem = held?.problem ?? null;
      if (held?.status.auth_source === 'sealed')
        status = {
          ...status,
          auth: held.status.auth,
          auth_source: 'sealed',
          reason: held.status.reason,
          ...(held.status.auth_problem ? { auth_problem: held.status.auth_problem } : {}),
          ...(held.status.box_model_login ? { box_model_login: held.status.box_model_login } : {}),
        };
    }
    // Signed in (or not) through the box's model login, not one of its own.
    const fromBox = given && 'login' in given ? given.login.boxModelLogin : undefined;
    if (fromBox && status.auth_source === 'sealed') {
      status = { ...status, box_model_login: fromBox };
      // Said as the box's login failing: the provider has no login of its own to fix.
      if (status.auth !== 'ok' && status.auth_problem)
        status = {
          ...status,
          auth_problem:
            `The box's ${modelProviderLabel(fromBox)} login didn't work: ${status.auth_problem}`.slice(
              0,
              300
            ),
        };
    }
    return { status, login, problem, unchecked };
  }
  /**
   * The login Switch gave the machine for `provider`, when that is what its
   * agents use: null when they use the machine's own, or there is none.
   * Checks first when the provider never was, or the check is stale.
   */
  async givenLogin(provider: Provider, modelLogin?: string): Promise<GivenLogin | null> {
    if (due(this.entries.get(provider), this.deps.now())) await this.check(provider);
    const checked = this.entries.get(provider);
    const login = checked?.login ?? null;
    // An agent's own pick among the box's model logins (`modelLogin`), where
    // the provider signs in with one of those: never over its own login.
    // A pick its check refuses is said as that box login failing, never
    // swapped for another.
    const fromBox = login ? login.boxModelLogin : checked?.status.box_model_login;
    if (modelLogin === undefined || !fromBox) return login;
    if (fromBox === modelLogin) {
      // Refused: expired once it worked here, not accepted before it ever did.
      if (
        !login &&
        (checked?.status.auth === 'expired' || checked?.problem?.code === 'login_rejected')
      )
        throw new ChosenBoxLoginRefused(
          checked.status.auth_problem ?? "The box's model login this agent uses didn't work."
        );
      return login;
    }
    const chosen = await this.chosenBoxLogin(provider, modelLogin);
    if (chosen && 'refused' in chosen) throw new ChosenBoxLoginRefused(chosen.refused);
    return chosen?.login ?? login;
  }

  /** What the checks said of the box model logins `provider`'s agents picked, forgotten. */
  private forgetChosenVerdicts(provider: Provider): void {
    const prefix = `${provider}\n`;
    for (const key of [...this.chosenVerdicts.keys()])
      if (key.startsWith(prefix)) this.chosenVerdicts.delete(key);
  }

  /** A recheck tries again the box model logins once refused for `provider`. */
  private forgetRefusedBoxLogins(provider: Provider): void {
    const prefix = boxLoginKey(provider, '');
    for (const key of [...this.refusedBoxLogins])
      if (key.startsWith(prefix)) this.refusedBoxLogins.delete(key);
  }

  /**
   * The provider's login, or else the box's model login it signs in with
   * (`boxModelLogins`); null when Switch could not be asked, keeping what was
   * held, and `{ boxUnreached }` when that was the box's model logins.
   */
  private async givenOrBoxLogin(
    provider: Provider
  ): Promise<{ login: GivenLogin } | { problem: LoginProblem } | { boxUnreached: true } | null> {
    const own = await this.fetchGiven(provider);
    const box = this.deps.boxModelLogins;
    if (!box || !own || !('problem' in own) || own.problem.code !== 'provider_login_missing')
      return own;
    try {
      const resolved = await box.resolve(provider, undefined, (login) =>
        this.refusedBoxLogins.has(boxLoginKey(provider, login.revision))
      );
      for (const problem of resolved?.problems ?? [])
        this.deps.log.error('A box model login cannot be opened', {
          provider,
          error: problem.message,
        });
      return resolved ? { login: resolved.login } : own;
    } catch (error) {
      this.deps.log.warn('Could not fetch the box’s model logins; keeping the login held', {
        provider,
        error: errorMessage(error),
      });
      return { boxUnreached: true };
    }
  }

  /** The check `check` makes of `givenOrBoxLogin`, noting a box it could not ask. */
  private async givenOrBox(
    provider: Provider,
    noteUnreached: () => void
  ): Promise<{ login: GivenLogin } | { problem: LoginProblem } | null> {
    const got = await this.givenOrBoxLogin(provider);
    if (got && 'boxUnreached' in got) {
      noteUnreached();
      return null;
    }
    return got;
  }

  /**
   * The provider's last check stands no longer: its next use, or the next
   * sweep of expired checks (`refreshStale`, every status poll), checks it again.
   */
  markStale(provider: Provider): void {
    const entry = this.entries.get(provider);
    if (entry) entry.at = Math.min(entry.at, this.deps.now() - PROVIDER_TTL_MS);
  }

  /**
   * The box's model login for `modelProvider` as `provider` signs in with it,
   * once the gateway can front it and its own check passes (each revision
   * checked once); why not where the gateway can't front it or its check
   * refuses it; null when the box has none, or it could not be checked.
   */
  private async chosenBoxLogin(
    provider: Provider,
    modelProvider: string
  ): Promise<{ login: GivenLogin } | { refused: string } | null> {
    const box = this.deps.boxModelLogins;
    if (!box) return null;
    let login: GivenLogin | undefined;
    try {
      login = (await box.resolve(provider, modelProvider))?.login;
    } catch {
      return null;
    }
    if (!login || login.boxModelLogin !== modelProvider) return null;
    const failed = (why: string) => ({
      refused: `The box's ${modelProviderLabel(modelProvider)} login didn't work: ${why}`.slice(
        0,
        300
      ),
    });
    if (this.deps.usable && !this.deps.usable(login)) return failed(unusableLoginMessage(login));
    const key = `${provider}\n${login.revision}`;
    let verdict = this.chosenVerdicts.get(key);
    if (verdict === undefined) {
      try {
        verdict = this.deps.checkLogin ? await this.deps.checkLogin(login) : 'ok';
      } catch {
        verdict = 'unreachable';
      }
      if (verdict !== 'unreachable') this.chosenVerdicts.set(key, verdict);
    }
    if (verdict === 'rejected' || verdict === 'unsubscribed' || verdict === 'no_model')
      return failed(loginRejected(provider, verdict, loginChecker(login)));
    return verdict === 'ok' ? { login } : null;
  }

  /**
   * Whether a login given to the machine is waiting on a sign-in check that
   * could not run (`unknown`, from Switch): the controller tries it again.
   */
  hasUnchecked(): boolean {
    for (const entry of this.entries.values())
      if (entry.status.auth === 'unknown' && entry.status.auth_source === 'sealed') return true;
    return false;
  }

  /** Stops using logins given to the machine: Switch could not take this machine's key. */
  disableGiven(): void {
    this.givenDisabled = true;
    for (const entry of this.entries.values()) entry.login = null;
    this.deps.onChange();
  }

  /**
   * Checks a login sent only to be checked, before anyone makes it this
   * machine's login: opened here, refused if this machine couldn't use it,
   * then put to the given login's own check (box mode only). Nothing of it is
   * kept, and only fixed words come back, never what the provider said.
   */
  async checkCandidate(
    provider: Provider,
    sealed: unknown
  ): Promise<{ verdict: LoginVerdict } | { problem: { code: string; message: string } }> {
    const check = this.deps.checkLogin;
    if (!this.deps.box || !check || !this.deps.sealed || this.givenDisabled)
      return {
        problem: {
          code: 'operation_unsupported',
          message: 'This machine checks logins only once they are given to it.',
        },
      };
    const opened = this.deps.sealed.open(provider, sealed, 'unsaved', null);
    if ('problem' in opened)
      return {
        problem: {
          code: 'validation_error',
          message: `The ${provider} login sent to be checked could not be opened.`,
        },
      };
    if (this.deps.usable && !this.deps.usable(opened.login))
      return {
        problem: { code: 'provider_login_missing', message: unusableLoginMessage(opened.login) },
      };
    let verdict: LoginVerdict;
    try {
      verdict = await check(opened.login);
    } catch {
      verdict = 'unreachable';
    }
    // Only the verdict: never the key, nor anything the provider said.
    this.deps.log.info('Checked a login sent only to be checked', { provider, verdict });
    return { verdict };
  }

  /**
   * Checks a box model login sent only to be checked (`model:<model
   * provider>`), before anyone gives it to the box: opened here, refused if
   * the box couldn't use it (`BoxModelLogins.refusal`), then put to the
   * given-login check as a model provider key. Nothing of it is kept.
   */
  async checkModelCandidate(
    id: string,
    sealed: unknown
  ): Promise<{ verdict: LoginVerdict } | { problem: { code: string; message: string } }> {
    const check = this.deps.checkLogin;
    if (!this.deps.box || !check || !this.deps.sealed || this.givenDisabled)
      return {
        problem: {
          code: 'operation_unsupported',
          message: 'This machine checks logins only once they are given to it.',
        },
      };
    const opened = this.deps.sealed.openModelLogin(id, sealed, 'unsaved', null);
    if ('problem' in opened)
      return {
        problem: {
          code: 'validation_error',
          message: `The ${id} login sent to be checked could not be opened.`,
        },
      };
    const refusal = this.deps.boxModelLogins?.refusal(opened.login.key) ?? null;
    if (refusal) return { problem: { code: 'validation_error', message: refusal } };
    let verdict: LoginVerdict;
    try {
      verdict = await check({
        status: 'connected',
        provider: id,
        revision: 'unsaved',
        kind: 'model-key',
        credential: opened.login.credential,
      } as GivenLogin);
    } catch {
      verdict = 'unreachable';
    }
    this.deps.log.info('Checked a box model login sent only to be checked', { id, verdict });
    return { verdict };
  }

  /**
   * An agent's turn failed because `provider` refused its sign-in, at `at` (its
   * watcher's word): what the last check said may no longer hold, so the login
   * is checked again for real (`verify`), and the next report says what it
   * found. Once per refusal an agent reports, and at most every
   * `REFUSAL_RECHECK_GAP_MS` per provider, since each check spends a request.
   */
  signInRefused(agentId: string, provider: Provider, at: string): void {
    if (this.refusalsSeen.get(agentId) === at) return;
    this.refusalsSeen.set(agentId, at);
    const now = this.deps.now();
    const last = this.refusalRechecks.get(provider);
    if (last !== undefined && now - last < REFUSAL_RECHECK_GAP_MS) return;
    this.refusalRechecks.set(provider, now);
    this.deps.log.info('An agent’s provider refused its sign-in; checking the login again', {
      provider,
      agentId,
    });
    void this.check(provider, { verify: true }).catch((error: unknown) =>
      this.deps.log.warn('Could not check a provider’s login again after a refusal', {
        provider,
        error: errorMessage(error),
      })
    );
  }

  /** Why the login given to the machine for `provider` is not used, as last checked. */
  loginProblem(provider: Provider): ProviderEntry['problem'] {
    return this.entries.get(provider)?.problem ?? null;
  }

  /**
   * The given login's own check. A forced check (`verify`, as when a login is
   * given or rechecked) always asks again; otherwise an ok or rejected answer
   * for the same revision stands. Unreachable is never kept.
   */
  private async loginVerdict(
    provider: Provider,
    login: GivenLogin,
    verify: boolean
  ): Promise<LoginVerdict> {
    const check = this.deps.checkLogin;
    if (!check) return 'ok';
    const kept = this.verdicts.get(provider);
    if (!verify && kept && kept.revision === login.revision) return kept.verdict;
    let verdict: LoginVerdict;
    try {
      verdict = await check(login);
    } catch {
      verdict = 'unreachable';
    }
    if (verdict === 'unreachable') this.verdicts.delete(provider);
    else this.verdicts.set(provider, { revision: login.revision, verdict });
    // Only the verdict: never the key, nor anything Google said.
    if (verdict !== 'ok')
      this.deps.log.warn('A login given to this machine did not pass its check', {
        provider,
        verdict,
      });
    return verdict;
  }

  /**
   * Whether a check of `provider` tries its own login with a test prompt
   * unasked: for a provider whose runtime asks for that (`verifyOnStart`:
   * Claude Code), on every check while its login is not known to work here
   * (as a check Console made, `seed`, or the last one, may say), as before
   * the flagged providers' work. So a login that failed its test is tried
   * again on the next periodic check, and one known to work costs nothing.
   */
  private testDue(provider: Provider): boolean {
    if (providerRuntime(provider).verifyOnStart !== true) return false;
    const known = this.entries.get(provider)?.status;
    return !(known?.auth === 'ok' && known.auth_source === 'local');
  }

  /** The test prompt's answer, or null when the provider has none or it could not run. */
  private async tryLogin(provider: Provider, path: string): Promise<ProviderReadiness | null> {
    try {
      return (await this.deps.verify?.(provider, path)) ?? null;
    } catch (error) {
      this.deps.log.warn('Could not try a provider’s login with a test prompt', {
        provider,
        error: errorMessage(error),
      });
      return null;
    }
  }

  private async probe(
    provider: Provider,
    path: string,
    login: GivenLogin | null,
    options: ProbeOptions = {}
  ): Promise<ProviderReadiness | null> {
    try {
      return await this.deps.runtime.probe(provider, path, this.deps.probeCwd, login, options);
    } catch (error) {
      this.deps.log.warn('Could not check a provider’s login', {
        provider,
        given: login !== null,
        error: errorMessage(error),
      });
      return null;
    }
  }

  /** The given login, or why there is none; null when Switch could not be asked, keeping what was held. */
  private async fetchGiven(
    provider: Provider
  ): Promise<{ login: GivenLogin } | { problem: LoginProblem } | null> {
    try {
      const given = await this.deps.sealed!.fetch(provider);
      if ('problem' in given && given.problem.code === 'internal')
        this.deps.log.error('A login given to this machine cannot be opened', {
          provider,
          error: given.problem.message,
        });
      return given;
    } catch (error) {
      this.deps.log.warn('Could not fetch the login given to this machine; keeping the one held', {
        provider,
        error: errorMessage(error),
      });
      return null;
    }
  }

  /** Checks every provider now, whatever its last check, all at once. */
  /** Where each provider's CLI was found at its last check, or `not found`. */
  locations(): Partial<Record<Provider, string>> {
    return Object.fromEntries(
      this.offered().flatMap((provider) => {
        const entry = this.entries.get(provider);
        return entry ? [[provider, entry.path ?? 'not found']] : [];
      })
    );
  }

  async checkAll(options: { verify?: boolean } = {}): Promise<void> {
    await Promise.all(this.offered().map((provider) => this.check(provider, options)));
  }

  /**
   * Checks every provider never checked or whose last check has expired
   * (`expired`), all at once, unless a sweep is already running. Cheap enough
   * to call every few seconds: most sweeps find nothing to check.
   */
  async refreshStale(): Promise<void> {
    this.refreshing ??= Promise.all(
      this.offered()
        .filter((provider) => {
          const entry = this.entries.get(provider);
          return !entry || expired(entry, this.deps.now());
        })
        .map((provider) => this.check(provider))
    )
      .then(() => {})
      .finally(() => {
        this.refreshing = null;
      });
    return this.refreshing;
  }

  /** What is known now; providers not checked yet are left out rather than guessed. */
  snapshot(): ProviderStatus[] {
    return this.offered().flatMap((provider) => {
      const entry = this.entries.get(provider);
      return entry ? [entry.status] : [];
    });
  }

  /** The provider's CLI as last located, checking first when it never was or the check is stale. */
  async binaryPath(provider: Provider): Promise<string | null> {
    const entry = this.entries.get(provider);
    if (!due(entry, this.deps.now()) && entry?.path) return entry.path;
    const located = await this.deps.locator.locate(provider);
    return located?.path ?? null;
  }
}

function fingerprintProvider(status: ProviderStatus): string {
  return JSON.stringify([
    status.installed,
    status.version,
    status.auth,
    status.reason ?? null,
    status.auth_problem ?? null,
    status.login_helps ?? null,
    status.box_model_login ?? null,
  ]);
}

/** An agent host that stopped because its token was refused (by the relay, now). */
export function isCredentialFailure(message: string): boolean {
  return /rejected the agent credentials|credentials belong to a different agent/i.test(message);
}

function truncate(text: string): string {
  return text.length > DETAIL_LIMIT ? `${text.slice(0, DETAIL_LIMIT - 1)}…` : text;
}

type Mapped = {
  process: ProcessState;
  attached: boolean;
  reason?: ReasonCode;
  detail?: string;
  /** When the agent host itself says the state began. */
  since?: string;
};

/**
 * The rest state that stands in for what the agent host reports: a resting
 * agent, or one woken from a rest whose host is not connected yet (bounded by
 * `WAKE_GRACE_MS` in `AgentRest.state`). Never for an agent its owner stopped.
 */
export function restStandsIn(
  rest: RestState | null,
  assignment: AgentAssignment,
  observation: AgentObservation
): (RestState & { kind: 'resting' | 'waking' }) | null {
  if (!rest || assignment.desired_state === 'stopped') return null;
  if (rest.kind === 'resting') return rest;
  if (rest.kind !== 'waking') return null;
  const connected =
    observation.alive &&
    observation.health?.current === true &&
    observation.health.state === 'connected';
  return connected ? null : rest;
}

/** One agent's process state in the contract's terms, from what the controller recorded and sees. */
export function mapAgentProcess(input: {
  assignment: AgentAssignment;
  row: AgentRow | null;
  observation: AgentObservation;
  /** The agent's events flow on the controller stream and its agent host is taking them. */
  relayAttached: boolean;
  nowMs: number;
  /** Resting, or waking from a rest, as `AgentRest` holds it; absent where agents do not rest. */
  rest?: RestState | null;
  /** Switch has the agent attached on a connected controller stream, host or not. */
  streamCarries?: boolean;
}): Mapped {
  const { assignment, row, observation } = input;
  // A failure recorded at this revision wins over resting and waking, so a
  // host that will not start always shows as failed.
  // Running on its last settings because its new ones are too large: running,
  // and why its newest changes haven't reached it.
  // Or left as it is under a config only a newer Switch reads: running, and why.
  const stuck =
    row?.failure?.revision === assignment.revision &&
    (row.failure.reason === 'config_too_large' ||
      row.failure.detail === NEWER_CONFIG_DETAIL ||
      row.failure.detail === UNOBSERVABLE_DETAIL)
      ? { reason: row.failure.reason, detail: truncate(row.failure.detail) }
      : null;
  if (row?.failure && row.failure.revision === assignment.revision && !(stuck && observation.alive))
    return {
      process: 'failed',
      attached: false,
      reason: row.failure.reason,
      detail: truncate(row.failure.detail),
    };
  const desiredStopped = assignment.desired_state === 'stopped';
  if (restStandsIn(input.rest ?? null, assignment, observation))
    // Its host is stopped on purpose (or coming back for a message) and its
    // events are held: running, as Core and Console must read it, never stopped.
    return { process: 'running', attached: input.streamCarries ?? false };
  const health = observation.health?.current ? observation.health : null;
  if (observation.alive) {
    if (desiredStopped || observation.flags?.enabled === false)
      return { process: 'stopping', attached: false };
    if (!health) return { process: 'starting', attached: false, ...stuck };
    switch (health.state) {
      case 'connected':
        if (stuck)
          return {
            process: 'running',
            attached: input.relayAttached,
            since: health.since,
            ...stuck,
          };
        // Running, but a session of its own could not start: why, for its owner.
        if (health.startFailure)
          return {
            process: 'running',
            attached: input.relayAttached,
            since: health.since,
            reason: health.startFailure.kind === 'no_login' ? 'provider_login_missing' : 'internal',
            detail: truncate(health.startFailure.detail),
          };
        return { process: 'running', attached: input.relayAttached, since: health.since };
      case 'connecting':
        return { process: 'starting', attached: false, since: health.since, ...stuck };
      case 'disconnected':
        return {
          process: 'running',
          attached: false,
          since: health.since,
          detail: truncate(
            `Reconnecting to the controller's relay${health.detail ? `: ${health.detail}` : ''}`
          ),
        };
      default:
        return { process: 'stopping', attached: false };
    }
  }
  if (!desiredStopped && (row?.appliedRevision ?? null) === null)
    return { process: 'pending', attached: false };
  if (observation.takenOver)
    return {
      process: 'failed',
      attached: false,
      reason: 'taken_over',
      detail: truncate(
        `Another client took this agent's room connection (${observation.takenOver.reason}); restart the agent to take it back.`
      ),
    };
  if (observation.failure)
    return {
      process: 'failed',
      attached: false,
      reason: isCredentialFailure(observation.failure) ? 'invalid_credential' : 'internal',
      detail: truncate(observation.failure),
    };
  if (desiredStopped) return { process: 'stopped', attached: false };
  if ((row?.appliedRevision ?? -1) < assignment.revision)
    return { process: 'pending', attached: false };
  if (row && input.nowMs - Date.parse(row.changedAt) < LAUNCH_GRACE_MS)
    return { process: 'starting', attached: false };
  return {
    process: 'crashed',
    attached: false,
    reason: 'internal',
    detail: 'The agent host is not running and recorded no failure.',
  };
}

/**
 * Whether no session here is in the middle of a turn, as each assigned
 * agent's host last reported it: what a controller waits for before it
 * restarts into another release. Idle sessions do not hold it back; they are
 * restarted with it and resume their conversations. An agent host too old to
 * report which sessions are busy holds it back while it has any session at
 * all. An agent host not running, or whose report is not its own, has none.
 */
export function noSessionMidTurn(observations: AgentObservation[]): boolean {
  return observations.every((observation) => {
    const health = observation.alive && observation.health?.current ? observation.health : null;
    if (!health) return true;
    if (health.busy) return health.busy.length === 0;
    return Object.keys(health.placements).length === 0;
  });
}

/**
 * Builds status reports: the machine, the providers as last checked, and every
 * assigned agent as its agent host's files describe it. `since` is kept across
 * reports so it marks when an agent entered its current state.
 */
export class StatusCollector {
  private readonly previous = new Map<string, { process: ProcessState; since: string }>();

  constructor(
    private readonly deps: {
      store: ControllerStore;
      runtime: AgentRuntime;
      /** Skills that didn't reach an agent, by name (`SkillDelivery.problemsOf`). */
      skillsProblems?: (agentId: string) => SkillsProblem[];
      /** The largest part of an agent's config too large to write (`ReconcileDeps.configTooLarge`). */
      configTooLarge?: (agentId: string) => ConfigPart | undefined;
      providers: ProviderStatuses;
      /** The tools sessions are set up with (`toolStatuses`). */
      tools: () => Promise<ToolStatus[]>;
      /** Whether the relay has the agent attached; see `mapAgentProcess`. */
      attached: (agentId: string) => boolean;
      /**
       * Box mode: what only a box reports (sessions' state, rest, the valve,
       * the gateway, the agents' disk and `/proc/meminfo`).
       * Off, the report is exactly as before, whatever box parts are given.
       */
      box: boolean;
      /** Resting or waking from a rest; absent where agents do not rest. */
      rest?: (agentId: string) => RestState | null;
      /** Switch has the agent attached on a connected controller stream, host or not. */
      streamCarries?: (agentId: string) => boolean;
      dataDir: string;
      /**
       * Split boxes: the agents' disk, as the launcher measures it
       * (`AgentsDisk`), reported in place of `dataDir`'s, which is then the
       * controller's own small volume. Null is unknown, sent as 0 of 0, which
       * Switch reads as no figure rather than a wrong one.
       */
      disk?: () => Promise<{ free: number; total: number } | null>;
      /** Where agents with no directory of their own work, reported so the server can name it. */
      workspacesDir: string;
      /** What definitions are checked against here, as it stands now: what the device allows. */
      context: () => DefinitionContext;
      /** Which machine, OS account and data folder this is (`readDeviceId`), or null when unknown. */
      deviceId: string | null;
      version: string;
      updatedBy: UpdatedBy;
      /** Whether something starts this controller again once it ends (`RESTART_FEATURE`, else `UNSUPERVISED_FEATURE`). */
      supervised: boolean;
      /** Whether it delivers agent secrets (`AGENT_SECRETS_FEATURE`). */
      deliversSecrets: boolean;
      now: () => number;
      /** Told each agent's awake count from its health, for the box valve's floor. */
      onAgentAwake?: (agentId: string, awake: number) => void;
      /** Told every agent the poll read, so the box valve forgets any other's count. */
      onAgentsSeen?: (agentIds: ReadonlySet<string>) => void;
      /** The box valve's cap on awake sessions, for `sessions_max`; 0 or absent where off. */
      sessionsMax?: () => number;
      /** Isolated hosts on the hub, and how many joined the box valve; null where the valve is off. */
      valveHosts?: () => { joined: number; hosts: number } | null;
      /** The box valve's memory problem, or null when readings are fine or the valve is off. */
      valveMemory?: () => 'unprotected' | 'failing' | null;
      /** The provider gateway's counts; null where it is off. */
      gatewayCounts?: () => GatewayCounts | null;
      /** Split test boxes: operator exec into the agents container is on. */
      operatorExec?: boolean;
      /**
       * Since the controller started: sessions the box valve parked. Null where
       * the valve is off, and then left out of the report.
       */
      boxCounts?: () => BoxCounts;
      /** The box's `/proc/meminfo` figures, or null where there are none; absent off a box. */
      meminfo?: () => Promise<MeminfoReading | null>;
      /** The box's busy share since the last report (`box/cpu.ts`), or null; absent off a box. */
      cpuPercent?: () => Promise<number | null>;
    }
  ) {
    this.startedAt = new Date(deps.now()).toISOString();
  }

  /** When this collector, and so this controller process, started. */
  private readonly startedAt: string;

  /**
   * The disk to report: the agents' on a split box, marked `workspace`, else
   * the data folder's own, marked `unknown`. No reading is 0 of 0, `unknown`.
   */
  private async disk(): Promise<{ free: number; total: number; workspace: boolean }> {
    if (this.deps.box && this.deps.disk) {
      const reading = await this.deps.disk().catch(() => null);
      return reading ? { ...reading, workspace: true } : { free: 0, total: 0, workspace: false };
    }
    const fs = await statfs(this.deps.dataDir);
    return { free: fs.bavail * fs.bsize, total: fs.blocks * fs.bsize, workspace: false };
  }

  async collect(assignment: Assignment | null): Promise<Omit<StatusReport, 'seq'>> {
    const box = this.deps.box;
    const nowMs = this.deps.now();
    const now = new Date(nowMs).toISOString();
    const agents: AgentStatus[] = [];
    let awake = 0;
    const seen = new Set<string>();
    const context = this.deps.context();
    for (const entry of assignment?.agents ?? []) {
      seen.add(entry.agent_id);
      const row = this.deps.store.agent(entry.agent_id);
      const observation = await this.deps.runtime.observe(entry.agent_id);
      const refusedAt = observation.health?.current
        ? observation.health.signInRefusedAt
        : undefined;
      if (refusedAt && isProvider(entry.definition.provider))
        this.deps.providers.signInRefused(entry.agent_id, entry.definition.provider, refusedAt);
      const rest = box ? (this.deps.rest?.(entry.agent_id) ?? null) : null;
      const mapped = mapAgentProcess({
        assignment: entry,
        row,
        observation,
        relayAttached: this.deps.attached(entry.agent_id),
        nowMs,
        ...(box
          ? {
              rest,
              streamCarries: this.deps.streamCarries?.(entry.agent_id) ?? false,
            }
          : {}),
      });
      const standIn = restStandsIn(rest, entry, observation);
      const before = this.previous.get(entry.agent_id);
      const since =
        before && before.process === mapped.process ? before.since : (mapped.since ?? now);
      this.previous.set(entry.agent_id, { process: mapped.process, since });
      const health = observation.alive && observation.health?.current ? observation.health : null;
      // A resting agent keeps the sessions it rested with, all parked, so
      // resting changes nothing Switch reads but the agent host's processes.
      const ids = standIn
        ? [...standIn.sessions]
        : health
          ? Object.keys(health.placements).sort()
          : [];
      const boxFields: Pick<AgentStatus, 'session' | 'waiting_for_room'> = {};
      if (box) {
        boxFields.session = standIn
          ? standIn.kind === 'resting'
            ? 'parked'
            : 'waking'
          : sessionStateOf(observation);
        // Resting holds nothing awake; waking counts, so the box is not stopped mid-wake.
        const agentAwake = standIn
          ? standIn.kind === 'waking'
            ? 1
            : 0
          : health
            ? awakeSessions(health, ids.length)
            : 0;
        awake += agentAwake;
        // The box valve's floor for this agent's count.
        this.deps.onAgentAwake?.(entry.agent_id, agentAwake);
        const waiting = health?.waitingForRoom;
        if (waiting && waiting.count > 0)
          boxFields.waiting_for_room = {
            count: waiting.count,
            oldest_since: waiting.oldestSince,
          };
      } else awake += ids.length;
      const withheld = mapped.process !== 'failed' ? bypassWithheldDetail(entry, context) : null;
      const detail = [mapped.detail, withheld].filter(Boolean).join(' ');
      agents.push({
        agent_id: entry.agent_id,
        applied_revision: row?.appliedRevision ?? null,
        process: mapped.process,
        attached: mapped.attached,
        sessions: { active: ids.length, ids },
        ...boxFields,
        restarts_10m: this.deps.store.restartsSince(entry.agent_id, nowMs - 10 * 60 * 1000),
        // Not observed here; a box's kernel kills take the whole box.
        oom_kills: 0,
        directory: observation.configured?.cwd ?? null,
        since,
        ...(mapped.reason ? { reason: mapped.reason } : {}),
        ...(detail ? { detail: truncate(detail) } : {}),
        ...skillsProblemField([
          ...(this.deps.skillsProblems?.(entry.agent_id) ?? []),
          // An index it can't read, or none at all for a running agent this
          // runtime gives pieces to and that has skills assigned, leaves it
          // without its skills. Read from disk and the assignment, so a
          // controller that restarted says it too.
          ...(observation.skillIndex === 'damaged' ||
          (observation.skillIndex === 'missing' &&
            observation.alive &&
            !observation.outdated &&
            (row?.appliedRevision ?? null) === entry.revision &&
            assignedSkills(entry) &&
            Boolean(this.deps.runtime.skillStore?.(entry.agent_id)))
            ? [{ code: 'unreadable' as const, names: [] }]
            : []),
        ]),
        ...(mapped.reason === 'config_too_large' && this.deps.configTooLarge?.(entry.agent_id)
          ? { config_too_large_part: this.deps.configTooLarge(entry.agent_id) }
          : {}),
      });
    }
    for (const agentId of this.previous.keys())
      if (!seen.has(agentId)) this.previous.delete(agentId);
    if (box) this.deps.onAgentsSeen?.(seen);
    const disk = await this.disk();
    return {
      observed_at: now,
      controller: {
        version: this.deps.version,
        protocol: PROTOCOL_VERSION,
        assignment_revision: assignment?.revision ?? 0,
        updated_by: this.deps.updatedBy,
        started_at: this.startedAt,
        features: [
          ...CONTROLLER_FEATURES,
          ...(box ? BOX_CONTROLLER_FEATURES : []),
          ...(this.deps.deliversSecrets ? [AGENT_SECRETS_FEATURE] : []),
          this.deps.supervised ? RESTART_FEATURE : UNSUPERVISED_FEATURE,
        ],
      },
      machine: {
        platform: contractPlatform(),
        disk_free_bytes: disk.free,
        disk_total_bytes: disk.total,
        mem_free_bytes: freemem(),
        mem_total_bytes: totalmem(),
        // In a box, awake sessions only: a parked session holds no process, so
        // counting it would keep a cloud machine from ever reading as idle.
        sessions_running: awake,
        // The box valve's cap where it is on; 0 where nothing limits sessions.
        sessions_max: box ? (this.deps.sessionsMax?.() ?? 0) : 0,
        workspaces_dir: this.deps.workspacesDir,
        ...(box ? await this.boxMachine(disk.workspace) : {}),
        ...(this.deps.deviceId === null ? {} : { device_id: this.deps.deviceId }),
      },
      providers: this.deps.providers.snapshot(),
      tools: await this.deps.tools(),
      agents,
    };
  }

  /** What only a box adds to the machine report; each part absent where it is off. */
  private async boxMachine(workspaceDisk: boolean): Promise<Partial<StatusReport['machine']>> {
    const meminfo = (await this.deps.meminfo?.()) ?? null;
    const cpu = (await this.deps.cpuPercent?.()) ?? null;
    return {
      disk_scope: workspaceDisk ? 'workspace' : 'unknown',
      ...valveHostsOf(this.deps.valveHosts?.() ?? null),
      ...valveMemoryOf(this.deps.valveMemory?.() ?? null),
      ...gatewayCountsOf(this.deps.gatewayCounts?.() ?? null),
      ...boxCountsOf(this.deps.boxCounts?.() ?? null),
      ...(this.deps.operatorExec ? { operator_exec: true } : {}),
      ...(meminfo ? { mem_anon_bytes: meminfo.anon, mem_cached_bytes: meminfo.cached } : {}),
      ...(cpu === null ? {} : { cpu_used_percent: cpu }),
    };
  }
}

/**
 * What decides whether a report goes out early: everything `statusFingerprint`
 * covers, plus where each agent's sessions stand (`session`: waking, active or
 * parked). Kept apart from `statusFingerprint`, which also decides when the
 * controller reconciles locally, so a session waking or parking sends a report
 * within one status poll without reconciling on every wake. Without it a wake
 * waited for the next periodic report, up to a minute (Switch once
 * showed an agent parked for 47 s after it had woken and answered).
 */
export function reportFingerprint(report: Omit<StatusReport, 'seq'>): string {
  return JSON.stringify([
    statusFingerprint(report),
    report.agents.map((a) => [a.agent_id, a.session ?? null, a.waiting_for_room?.count ?? 0]),
  ]);
}

/** Where each agent's sessions stood in a report, by agent id. */
export type SessionsSent = ReadonlyMap<string, string | null>;

export function sessionsSent(report: Pick<StatusReport, 'agents'>): SessionsSent {
  return new Map(report.agents.map((a) => [a.agent_id, a.session ?? null]));
}

/**
 * One log entry per agent whose sessions moved since the last report Switch
 * took ('active' once reached Switch about 6 s after the reply).
 * Ids, states and times only. `checkedAt` is when this report was collected;
 * `skippedAt`, when set, is a check before it that was passed over because
 * another report was on its way, the one place a change can wait a whole
 * poll after it was seen.
 */
export function sessionChangeEntries(
  before: SessionsSent | null,
  report: Pick<StatusReport, 'agents' | 'seq'>,
  times: { checkedAt: number; sentAt: number; skippedAt: number | null }
): { message: string; fields: Record<string, unknown> }[] {
  if (before === null) return [];
  return report.agents.flatMap((a) => {
    const was = before.get(a.agent_id) ?? null;
    const now = a.session ?? null;
    if (was === now) return [];
    return [
      {
        message: 'Status report carried a session change',
        fields: {
          agent_id: a.agent_id,
          seq: report.seq,
          from: was,
          to: now,
          checked_at: new Date(times.checkedAt).toISOString(),
          sent_at: new Date(times.sentAt).toISOString(),
          reason:
            times.skippedAt === null
              ? 'seen at this check'
              : 'a check was skipped while another report was on its way',
          ...(times.skippedAt === null
            ? {}
            : { skipped_at: new Date(times.skippedAt).toISOString() }),
        },
      },
    ];
  });
}

/**
 * What a report is compared on to decide whether something changed: the
 * states, not the counters and clocks that move on their own.
 */
export function statusFingerprint(report: Omit<StatusReport, 'seq'>): string {
  return JSON.stringify({
    revision: report.controller.assignment_revision,
    providers: report.providers.map((p) => [
      p.provider,
      p.installed,
      p.version,
      p.auth,
      p.reason,
      p.auth_problem,
      p.login_helps,
    ]),
    tools: report.tools.map((t) => [t.tool, t.state, t.reason]),
    agents: report.agents.map((a) => [
      a.agent_id,
      a.applied_revision,
      a.process,
      a.attached,
      a.reason,
      a.detail,
      a.sessions.ids,
      a.directory,
    ]),
    update: report.update
      ? [report.update.target, report.update.state, report.update.problem]
      : null,
  });
}

/**
 * The test prompt of each provider that has one (`verifySignIn`), run in
 * `cwd` with this process's environment: Claude Code's, whose status command
 * only says a login is there, and those of CLIs that take a key as given or
 * keep a login where their check cannot read it.
 */
export function providerLoginTest(
  cwd: string
): (provider: Provider, binaryPath: string) => Promise<ProviderReadiness | null> | null {
  return (provider, binaryPath) => {
    const runtime = providerRuntime(provider);
    return runtime.verifySignIn
      ? runtime.verifySignIn({
          binaryPath,
          cwd,
          env: withSelfUpdateOff(
            provider,
            Object.fromEntries(
              Object.entries(process.env).filter(
                (entry): entry is [string, string] => entry[1] !== undefined
              )
            )
          ),
        })
      : null;
  };
}

/** The box valve's memory problem, for the report: absent when there is none. */
function valveMemoryOf(problem: 'unprotected' | 'failing' | null): {
  valve_memory?: 'unprotected' | 'failing';
} {
  return problem ? { valve_memory: problem } : {};
}

/** The box valve's joined hosts, for the report: absent where the valve is off. */
function valveHostsOf(hosts: { joined: number; hosts: number } | null): {
  valve_hosts_joined?: number;
  valve_hosts?: number;
} {
  return hosts ? { valve_hosts_joined: hosts.joined, valve_hosts: hosts.hosts } : {};
}

/** Since-start counts for the box (Datadog's valve parks); null where the valve is off. */
export type BoxCounts = { valveParks: number | null };

/** The since-start counts, for the report: absent where the valve is off. */
function boxCountsOf(counts: BoxCounts | null): { valve_parks?: number } {
  if (!counts || counts.valveParks === null) return {};
  return { valve_parks: counts.valveParks };
}

/** The provider gateway's counts. */
export type GatewayCounts = {
  agents: number;
  refused: number;
};

/** The provider gateway's counts, for the report: absent where it is off. */
function gatewayCountsOf(counts: GatewayCounts | null): {
  gateway_agents?: number;
  gateway_refused?: number;
} {
  if (!counts) return {};
  return { gateway_agents: counts.agents, gateway_refused: counts.refused };
}

/** What an agent's status says about skills that didn't reach it: absent when nothing. */
/** Whether the agent is assigned any skill, by index or inline. */
function assignedSkills(entry: AgentAssignment): boolean {
  return (entry.definition.skill_index?.skills.length ?? entry.definition.skills?.length ?? 0) > 0;
}

function skillsProblemField(problems: SkillsProblem[]): { skills_problem?: SkillsProblem[] } {
  return problems.length > 0
    ? {
        skills_problem: problems.map((p) => ({
          code: p.code,
          names: p.names.slice(0, 64),
          ...(p.previous ? { previous: true as const } : {}),
        })),
      }
    : {};
}
