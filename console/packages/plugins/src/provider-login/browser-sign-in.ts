import { type ChildProcess, spawn } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { basename, join, win32 } from 'node:path';
import { grokBuildEnabled } from '@switch-console/shared';
import {
  asksForCode,
  callsBackHere,
  deviceCodeIn,
  labelledCodeIn,
  linesOf,
  linksIn,
  musePaymentRequired,
  setupTokenIn,
  signInSnag,
  terminalText,
} from './output';
import { QWEN_SUBSCRIPTION_FILE, startQwenSignIn } from './qwen-sign-in';

/** The providers whose CLI can sign in through a browser on a machine nobody sits at. */
export const BROWSER_SIGN_IN_PROVIDERS = [
  'claude',
  'codex',
  'cursor',
  'antigravity',
  'opencode',
  'kiro',
  'copilot',
  'muse',
  'qwen',
  'pi',
  'cline',
] as const;
export type BrowserSignInProvider = (typeof BROWSER_SIGN_IN_PROVIDERS)[number];

export function isBrowserSignInProvider(provider: string): provider is BrowserSignInProvider {
  return (BROWSER_SIGN_IN_PROVIDERS as readonly string[]).includes(provider);
}

/**
 * The CLI whose own sign-in a provider's browser sign-in runs: its own, but
 * for Pi and Cline, whose ChatGPT sign-in has no flow without a browser on
 * the machine. Theirs is Codex's (`codex login --device-auth`), whose
 * ChatGPT sign-in their own ChatGPT providers take, as they sign in with
 * Codex's OAuth client: a Switch Cloud box carries Codex, and its provider
 * gateway fronts the sign-in for them.
 */
export function browserSignInCli(provider: BrowserSignInProvider): BrowserSignInProvider {
  return provider === 'pi' || provider === 'cline' ? 'codex' : provider;
}

/**
 * Whether the CLI at `binaryPath` is Grok Build's `grok` (Cursor's successor) by its name,
 * signed in as Grok Build: only with the server's `grok_build` flag on (`grokBuildEnabled`).
 */
function isGrokBuild(binaryPath: string): boolean {
  return grokBuildEnabled() && /^grok(\.exe)?$/i.test(win32.basename(binaryPath));
}

/**
 * Which account a Kiro sign-in is with, as `kiro-cli login` 3.10.0 offers
 * them by device flow: an AWS Builder ID, Google or GitHub (Kiro's social
 * sign-in), or the person's organization's IAM Identity Center, at its start
 * URL and region.
 */
export type KiroSignIn =
  | { via: 'builder-id' }
  | { via: 'google' }
  | { via: 'github' }
  | { via: 'identity-center'; startUrl: string; region: string };

/** An AWS region's name, as Identity Center's region is given. */
const AWS_REGION = /^[a-z]{2}(-[a-z]+)+-\d{1,2}$/;

/**
 * The arguments `kiro-cli login` (3.10.0) runs with for `choice`, always by
 * device flow, since nobody's browser is on the machine: `--license free` for
 * a Builder ID, `--social google|github`, or `--license pro` with
 * `--identity-provider <start URL>` and `--region` for Identity Center, the
 * pair it needs to sign in without a terminal. Without a choice, as before:
 * its default, a Builder ID. Throws for a start URL or region it would refuse.
 */
export function kiroLoginArgs(choice: KiroSignIn | undefined): string[] {
  const device = ['--use-device-flow'];
  if (!choice) return ['login', ...device];
  switch (choice.via) {
    case 'builder-id':
      return ['login', '--license', 'free', ...device];
    case 'google':
    case 'github':
      return ['login', '--social', choice.via, ...device];
    case 'identity-center': {
      let url: URL;
      try {
        url = new URL(choice.startUrl.trim());
      } catch {
        throw new Error('The Identity Center start URL is not a web address.');
      }
      if (url.protocol !== 'https:')
        throw new Error('The Identity Center start URL must start with https://.');
      const region = choice.region.trim();
      if (!AWS_REGION.test(region))
        throw new Error(`${region || 'An empty region'} is not an AWS region's name.`);
      return [
        'login',
        '--license',
        'pro',
        '--identity-provider',
        url.toString(),
        '--region',
        region,
        ...device,
      ];
    }
  }
}

/** Where the sign-in stands: the page to open, a code to type there, and whether one is pasted back. */
export type SignInPage = { url: string; userCode: string | null; needsCode: boolean };

/** A login a sign-in ended with, as a login given to a machine holds one. */
export type SignedInLogin = { kind: 'setup-token' | 'auth-json' | 'api-key'; credential: string };

/**
 * Where Cursor's and Antigravity's CLIs keep their login on Linux without a
 * keyring and with no XDG folder set, relative to their home: Cursor's
 * `auth.json` under `~/.config/cursor`, and agy's token file under `~/.gemini`
 * (with the scope it signed in for). The first of each is the login itself.
 */
export const KEPT_LOGIN_FILES = {
  cursor: ['.config/cursor/auth.json', '.cursor/cli-config.json'],
  antigravity: [
    '.gemini/antigravity-cli/antigravity-oauth-token',
    '.config/antigravity/credential-user-scope',
  ],
  muse: ['.config/muse/auth.json'],
  qwen: [QWEN_SUBSCRIPTION_FILE],
} as const satisfies Record<string, readonly string[]>;
export type KeptLoginProvider = keyof typeof KEPT_LOGIN_FILES;

/**
 * Login files that are also the CLI's own settings, of which only one key is
 * the login's: Cursor's `~/.cursor/cli-config.json`, whose `authInfo` holds
 * the account and the team chosen at sign-in (`activeTeamId`, which Cursor's
 * CLI sends as `x-cursor-team-id` with every request). A sign-in passes on
 * that key alone, and keeping or forgetting the login changes only that key,
 * so the agents' other settings in the file stay as they were.
 */
export const KEPT_LOGIN_SETTINGS: Readonly<Record<string, string>> = {
  '.cursor/cli-config.json': 'authInfo',
};

/**
 * How a sign-in ended: with a login to give the machine, or (Cursor,
 * Antigravity) with the CLI keeping it on the machine itself, where its own
 * sign-in keeps one and where its agents read it, as if signed in there; or,
 * asked for with `keepLoginFiles`, with the files that login is (by their
 * path in `KEPT_LOGIN_FILES`), for the caller to put where its agents read them.
 */
export type SignedIn =
  | SignedInLogin
  | { kind: 'kept-on-machine' }
  | { kind: 'login-files'; files: Record<string, string> };

export type BrowserSignIn = {
  /** The sign-in as the CLI last showed it; null until it printed its page. */
  page: () => SignInPage | null;
  /** Types the code the page showed into the CLI waiting for it. */
  enterCode: (code: string) => void;
  /** Ends the sign-in and everything it started; `done` rejects with `reason`. */
  cancel: (reason: string) => void;
  done: Promise<SignedIn>;
};

/** Variables a CLI could sign in with instead, so only the sign-in under way applies. */
const CLEARED = [
  'ANTHROPIC_API_KEY',
  'ANTHROPIC_AUTH_TOKEN',
  'ANTHROPIC_BASE_URL',
  'CLAUDE_CODE_OAUTH_TOKEN',
  'CLAUDE_CODE_USE_BEDROCK',
  'CLAUDE_CODE_USE_VERTEX',
  'CLAUDE_CONFIG_DIR',
  'CODEX_HOME',
  'COPILOT_GITHUB_TOKEN',
  'COPILOT_HOME',
  'COPILOT_PROVIDER_BASE_URL',
  'CURSOR_API_KEY',
  'CURSOR_AUTH_TOKEN',
  'GH_TOKEN',
  'GITHUB_TOKEN',
  // `kiro-cli login` refuses to start while one is set.
  'KIRO_API_KEY',
  'META_API_KEY',
  'OPENAI_API_KEY',
  'OPENAI_BASE_URL',
  'OPENCODE_AUTH_CONTENT',
  'OPENCODE_CONFIG',
  'OPENCODE_CONFIG_CONTENT',
  'OPENCODE_CONFIG_DIR',
];
/** Grok Build's key, cleared too where the `cursor` provider is Grok Build (`grokBuildEnabled`). */
const CLEARED_FOR_GROK_BUILD = ['XAI_API_KEY'];
/** OpenCode's sign-in with a ChatGPT account by device code, the one it runs without a browser here. */
const OPENCODE_METHOD = 'ChatGPT Pro/Plus (headless)';
/** How long a CLI is given to end once told to, before it is killed: OpenCode ignores SIGTERM. */
const KILL_GRACE_MS = 3_000;
/** Wide enough that Claude Code's TUI never wraps the token or the link. */
const COLUMNS = 1000;
/** How long the CLI is given to exit once it has printed the login. */
const EXIT_GRACE_MS = 5_000;
/** What a code typed in may be: printable, one line. */
const CODE = /^[\x21-\x7e]{1,2048}$/;
/** Most of a CLI's output kept, for the lines a failure shows. */
const OUTPUT_LIMIT = 64 * 1024;

/**
 * The token Copilot CLI kept in the `config.json` it wrote, with plain-text
 * storage on, for the account it last signed in: `authTokens["<host>:<login>"]
 * .token` (1.0.124), or `copilotTokens["<host>:<login>"]` in older releases.
 * Null where it kept none. The file starts with `//` comments. As
 * agent-providers' `savedCopilotToken`, which reads it for the sign-in check.
 */
export function copilotTokenIn(text: string): string | null {
  let config: unknown;
  try {
    config = JSON.parse(
      text
        .split('\n')
        .filter((line) => !line.trim().startsWith('//'))
        .join('\n')
    );
  } catch {
    return null;
  }
  if (!config || typeof config !== 'object' || Array.isArray(config)) return null;
  const fields = config as Record<string, unknown>;
  const last = (fields.lastLoggedInUser ?? fields.last_logged_in_user) as
    | { host?: unknown; login?: unknown }
    | undefined;
  if (typeof last?.host !== 'string' || typeof last.login !== 'string' || !last.login) return null;
  const account = `${last.host}:${last.login}`;
  const entry = (camel: string, snake: string): unknown => {
    const map = fields[camel] ?? fields[snake];
    return map && typeof map === 'object' ? (map as Record<string, unknown>)[account] : undefined;
  };
  const current = entry('authTokens', 'auth_tokens');
  const token =
    current && typeof current === 'object'
      ? (current as { token?: unknown }).token
      : entry('copilotTokens', 'copilot_tokens');
  return typeof token === 'string' && token.trim() ? token.trim() : null;
}

/** The value under `key` in a JSON object `text`, or undefined where it holds none or is no object. */
export function settingsKey(text: string, key: string): unknown {
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)[key]
      : undefined;
  } catch {
    return undefined;
  }
}

function quoted(value: string): string {
  return `'${value.replaceAll("'", "'\\''")}'`;
}

/**
 * `claude setup-token` draws a TUI and does nothing without a terminal, so it
 * runs under `script`, which gives it one: util-linux's on Linux, the BSD one
 * on macOS. The BSD one refuses the socket Node hands it as stdin, so there
 * stdin reaches it through `cat`, and the group is ended once `script` is,
 * or `cat` would wait on stdin for ever. The shell's own notice of that is
 * dropped; `script`'s errors are kept.
 */
function underTerminal(file: string, args: string[]): { file: string; args: string[] } {
  if (process.platform === 'linux') {
    const command = [file, ...args].map(quoted).join(' ');
    const inner = `stty cols ${COLUMNS} rows 50 2>/dev/null; exec ${command}`;
    return { file: 'script', args: ['-q', '-e', '-f', '-c', inner, '/dev/null'] };
  }
  if (process.platform === 'darwin')
    return {
      file: '/bin/sh',
      args: [
        '-c',
        `exec 3>&2 2>/dev/null; cat | { script -q /dev/null /bin/sh -c 'stty cols ${COLUMNS} rows 50 2>/dev/null; exec "$@"' _ "$@" 2>&3; kill 0; }`,
        '_',
        file,
        ...args,
      ],
    };
  throw new Error(`Signing in through a browser is not supported on ${process.platform}.`);
}

/**
 * Runs the provider's own sign-in on this machine for someone signing in from
 * a browser elsewhere, and resolves with how it ended.
 *
 * - Claude Code: `claude setup-token` prints an authorize link, waits for the
 *   code its page shows to be pasted back, then prints a long-lived token. It
 *   runs with a config folder of its own, so nothing on the machine changes.
 * - Codex: `codex login --device-auth` prints a page and a one-time code to
 *   type there, and writes `auth.json` once the person signs in. It runs with
 *   a `CODEX_HOME` of its own, whose `auth.json` is read and then removed.
 * - Pi and Cline: Codex's sign-in (`browserSignInCli`), run with the Codex
 *   CLI as `binaryPath`, ending in a ChatGPT sign-in the same as Codex's.
 * - OpenCode: `opencode auth login` with ChatGPT's device-code method, the
 *   same page and code as Codex, writes its `auth.json` under an
 *   `XDG_DATA_HOME` of its own, read and then removed.
 * - Cursor: `agent login` prints a page and polls until the person signs in
 *   there, then keeps the login on the machine (the system keychain on macOS,
 *   `~/.config/cursor/auth.json` elsewhere). Its agents read it from there;
 *   Cursor reads no login a machine is given other than an API key. Grok
 *   Build, which Cursor became, does the same with `grok login --device-code`:
 *   an xAI page with the code in its address, and the login kept in
 *   `~/.grok/auth.json`. Under Cursor's name (`agent login`) it falls back to
 *   that page where it can't open a browser.
 * - Antigravity: `agy acp --login` prints a Google page, waits for the code
 *   (or the address) the page ends on to be pasted back, and keeps the login
 *   on the machine (the system keychain, or a file in `~/.gemini` without
 *   one), the only place Google's agy reads a Google sign-in from.
 * - Kiro: `kiro-cli login --use-device-flow` prints a page and a one-time
 *   code to type there, and keeps the login on the machine (its own
 *   database), where its agents read it. The page is the account chosen
 *   (`kiro`): an AWS Builder ID by default, Google or GitHub, or the
 *   organization's Identity Center.
 * - Copilot: `copilot login --device-code` prints GitHub's page and a code to
 *   type there. It runs with a `COPILOT_HOME` of its own whose
 *   `settings.json` sets `storeTokenPlaintext`, so it keeps the token in that
 *   home's `config.json` rather than a keychain: a machine nobody sits at has
 *   none it can use, and without one, and without that setting, it signs in
 *   and keeps nothing. The token is read and the home removed; it is given to
 *   the machine as Copilot's token (`api-key`, `COPILOT_GITHUB_TOKEN`). GitHub
 *   now and then refuses its first request for a code, so a refusal is tried
 *   once more.
 *
 * - Qwen Code, on a Switch Cloud box only (`keepLoginFiles`): its
 *   subscription sign-in through `qwen serve`'s sign-in routes
 *   (`qwen-sign-in.ts`), which show chat.qwen.ai's page with the code in its
 *   address, and end with `subscription_credentials.json` in a home of its
 *   own. On a machine of the person's own Qwen keeps that login where only a
 *   session set up for it reads it, so the sign-in is made in Qwen there.
 *
 * With `keepLoginFiles`, Cursor and Antigravity sign in with a home of their
 * own and their file store (never a keyring), and it ends with the files
 * they wrote (`KEPT_LOGIN_FILES`): for Cursor, beside `auth.json`, the
 * account and team it chose, from its `cli-config.json`.
 *
 * Fails with the CLI's last lines when it ends without a login, and kills it
 * on `timeoutMs`, on `signal` and on `cancel`. The login is never logged.
 */
export function startBrowserSignIn(input: {
  provider: BrowserSignInProvider;
  binaryPath: string;
  timeoutMs: number;
  signal: AbortSignal;
  onPage: (page: SignInPage) => void;
  /**
   * Cursor and Antigravity: sign in with a home of their own and end with the
   * login files they wrote there (`login-files`), leaving this machine's own
   * home alone. For a machine whose agents read their login from another home
   * than this process's (a Switch Cloud box).
   */
  keepLoginFiles?: boolean;
  /** Variables the CLI runs with on top of this process's, e.g. a proxy of its own. */
  env?: Record<string, string>;
  /** Kiro: which account to sign in with (`kiroLoginArgs`); its default, a Builder ID, without. */
  kiro?: KiroSignIn;
}): BrowserSignIn {
  if (input.provider === 'qwen') return qwenSignIn();
  let page: SignInPage | null = null;
  let child: ChildProcess | null = null;
  let entered: string | null = null;
  /** What the CLI printed since the code was typed in; null until then. */
  let sinceCode: string | null = null;
  let stop: (reason: string) => void = () => {};
  let cancelled: string | null = null;
  const done = run();
  // The caller may not be listening yet when it fails early.
  done.catch(() => {});

  /** Qwen's subscription sign-in, through its daemon rather than a CLI to read (`qwen-sign-in.ts`). */
  function qwenSignIn(): BrowserSignIn {
    if (!input.keepLoginFiles) {
      const refused = Promise.reject(
        new Error(
          "Qwen Code's subscription sign-in is kept through Switch only on a Switch Cloud box. On this machine, run qwen and choose Qwen Account with Subscription under /auth."
        )
      );
      refused.catch(() => {});
      return {
        page: () => null,
        enterCode: () => {
          throw new Error('The sign-in has already ended.');
        },
        cancel: () => {},
        done: refused,
      };
    }
    const env: NodeJS.ProcessEnv = { ...process.env };
    for (const name of CLEARED) delete env[name];
    Object.assign(env, input.env);
    const qwen = startQwenSignIn({
      binaryPath: input.binaryPath,
      env,
      timeoutMs: input.timeoutMs,
      signal: input.signal,
      onPage: input.onPage,
    });
    return {
      page: qwen.page,
      enterCode: () => {
        throw new Error("Qwen's sign-in takes no code here: the person signs in on its page.");
      },
      cancel: qwen.cancel,
      done: qwen.done.then(({ files }) => ({ kind: 'login-files' as const, files })),
    };
  }

  async function run(): Promise<SignedIn> {
    const home = await mkdtemp(join(tmpdir(), `switch-${input.provider}-sign-in-`));
    try {
      if (input.provider === 'copilot')
        await writeFile(
          join(home, 'settings.json'),
          `${JSON.stringify({ storeTokenPlaintext: true })}\n`,
          { mode: 0o600 }
        );
      return await signIn(home);
    } finally {
      await rm(home, { recursive: true, force: true });
    }
  }

  function signIn(home: string): Promise<SignedIn> {
    const env: NodeJS.ProcessEnv = { ...process.env, TERM: 'xterm-256color' };
    for (const name of [...CLEARED, ...(grokBuildEnabled() ? CLEARED_FOR_GROK_BUILD : [])])
      delete env[name];
    Object.assign(env, input.env);
    const provider = input.provider;
    /** The login files to read once it signed in, for a CLI that keeps its login in its home. */
    const keptFiles =
      input.keepLoginFiles &&
      (provider === 'cursor' || provider === 'antigravity' || provider === 'muse')
        ? KEPT_LOGIN_FILES[provider]
        : null;
    // Laid out as in the agents' home, which sets no XDG folder.
    if (keptFiles) {
      env.HOME = home;
      delete env.XDG_CONFIG_HOME;
    }
    const claude = provider === 'claude';
    /** Where its login file is written, for the providers whose CLI writes one to read. */
    let loginFile: string | null = null;
    let file = input.binaryPath;
    let args: string[];
    let what: string;
    if (claude) {
      env.CLAUDE_CONFIG_DIR = join(home, '.claude');
      env.SHELL = '/bin/sh';
      ({ file, args } = underTerminal(input.binaryPath, ['setup-token']));
      what = 'claude setup-token';
    } else if (browserSignInCli(provider) === 'codex') {
      env.CODEX_HOME = home;
      args = ['login', '--device-auth', '-c', 'cli_auth_credentials_store="file"'];
      what = 'codex login --device-auth';
      loginFile = join(home, 'auth.json');
    } else if (provider === 'opencode') {
      for (const [name, folder] of [
        ['XDG_DATA_HOME', 'data'],
        ['XDG_CONFIG_HOME', 'config'],
        ['XDG_STATE_HOME', 'state'],
        ['XDG_CACHE_HOME', 'cache'],
      ] as const)
        env[name] = join(home, folder);
      args = ['auth', 'login', '--pure', '--provider', 'openai', '--method', OPENCODE_METHOD];
      what = 'opencode auth login';
      loginFile = join(home, 'data', 'opencode', 'auth.json');
    } else if (provider === 'cursor' && isGrokBuild(input.binaryPath)) {
      // Where its agents read its login on a box is not set up yet.
      if (keptFiles)
        return Promise.reject(
          new Error(
            "Grok Build's sign-in can't be kept for the agents on this machine yet. Give it an xAI API key instead."
          )
        );
      args = ['login', '--device-code'];
      what = 'grok login';
    } else if (provider === 'kiro') {
      try {
        args = kiroLoginArgs(input.kiro);
      } catch (error) {
        return Promise.reject(error);
      }
      what = 'kiro-cli login --use-device-flow';
    } else if (provider === 'copilot') {
      env.COPILOT_HOME = home;
      env.COPILOT_AUTO_UPDATE = 'false';
      args = ['login', '--device-code'];
      what = 'copilot login --device-code';
      loginFile = join(home, 'config.json');
    } else if (provider === 'muse') {
      env.MUSE_NO_AUTO_UPDATE = '1';
      args = ['login'];
      what = 'muse login';
      if (!keptFiles) {
        env.XDG_CONFIG_HOME = join(home, 'config');
        env.XDG_DATA_HOME = join(home, 'data');
        loginFile = join(home, 'config', 'muse', 'auth.json');
      }
    } else if (provider === 'cursor') {
      env.NO_OPEN_BROWSER = '1';
      // Its file, never a keyring, so there is a file to read.
      if (keptFiles) env.AGENT_CLI_CREDENTIAL_STORE = 'file';
      args = ['login'];
      what = 'agent login';
    } else {
      // The retired Antigravity ACP wrapper signs in to a profile of its own, which agy never reads.
      if (/^(antigravity-acp|agy_acp_server)/i.test(basename(input.binaryPath)))
        return Promise.reject(
          new Error(
            "Signing Antigravity in through a browser needs Google's agy CLI. Install it on the machine and select it in provider setup."
          )
        );
      env.BROWSER = 'false';
      // Its token file, never a keyring, so there is a file to read.
      if (keptFiles) env.AGY_CLI_FORCE_FILE_TOKEN_STORAGE = '1';
      args = ['acp', '--login'];
      what = 'agy acp --login';
    }
    /** Whether it shows a one-time code to type on its page, which is how its page is known. */
    const deviceCode =
      browserSignInCli(provider) === 'codex' ||
      provider === 'opencode' ||
      (provider === 'cursor' && isGrokBuild(input.binaryPath)) ||
      provider === 'kiro' ||
      provider === 'copilot' ||
      provider === 'muse';
    /** Whether a refused request for a device code was already tried again. */
    let retried = false;

    return new Promise<SignedIn>((resolve, reject) => {
      let raw = '';
      let settled = false;
      let token: string | null = null;
      let grace: NodeJS.Timeout | null = null;
      const finish = (outcome: { login: SignedIn } | { error: Error }) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (grace) clearTimeout(grace);
        input.signal.removeEventListener('abort', aborted);
        kill();
        if ('login' in outcome) resolve(outcome.login);
        else reject(outcome.error);
      };
      const lastLines = () => {
        const shown = linesOf(terminalText(raw))
          .map((line) => line.trim())
          .filter((line) => line !== '')
          .slice(-6)
          .join('\n');
        return hideCode(shown) || '(it printed nothing)';
      };
      // The code as typed, and as Claude Code echoes it: masked but for its end.
      const hideCode = (text: string) =>
        (entered ? text.replaceAll(entered, '[code]') : text).replace(/\*{3,}\S*/g, '[code]');
      stop = (reason) => finish({ error: new Error(reason) });
      if (cancelled !== null) return stop(cancelled);
      const timer = setTimeout(
        () =>
          finish({
            error: new Error(
              `The sign-in was not finished within ${Math.round(input.timeoutMs / 60_000)} minutes. Start it again.`
            ),
          }),
        input.timeoutMs
      );
      const aborted = () => finish({ error: new Error('The sign-in was stopped.') });
      if (input.signal.aborted) return aborted();
      input.signal.addEventListener('abort', aborted);

      const launch = () => {
        try {
          child = spawn(file, args, {
            cwd: home,
            env,
            stdio: ['pipe', 'pipe', 'pipe'],
            detached: true,
          });
        } catch (error) {
          return finish({
            error: new Error(`Could not run ${what}: ${(error as Error).message}`),
          });
        }
        const read = (chunk: Buffer) => {
          raw = (raw + chunk.toString('utf8')).slice(-OUTPUT_LIMIT);
          const text = terminalText(raw);
          const lines = linesOf(text);
          const url = linksIn(lines).find(
            (link) => link.startsWith('https://') && !callsBackHere(link)
          );
          const userCode = deviceCode
            ? (deviceCodeIn(lines) ?? (provider === 'kiro' ? labelledCodeIn(lines) : null))
            : null;
          if (url && (!deviceCode || userCode)) {
            const next = { url, userCode, needsCode: asksForCode(lines) };
            if (
              !page ||
              page.url !== next.url ||
              page.userCode !== next.userCode ||
              page.needsCode !== next.needsCode
            ) {
              page = next;
              input.onPage(next);
            }
          }
          if (sinceCode !== null)
            sinceCode = (sinceCode + chunk.toString('utf8')).slice(-OUTPUT_LIMIT);
          // It says why it refused a code, then waits for Enter to try again.
          const refusal =
            claude && sinceCode !== null
              ? linesOf(terminalText(sinceCode)).find((line) => /\berror\b/i.test(line))
              : undefined;
          if (refusal && !setupTokenIn(text))
            return finish({
              error: new Error(`${what} did not take the code: ${hideCode(refusal.trim())}`),
            });
          if (claude && !token) {
            token = setupTokenIn(text);
            // It may wait for a key before it exits; the token is all it gives.
            if (token) {
              const login = { kind: 'setup-token' as const, credential: token };
              grace = setTimeout(() => finish({ login }), EXIT_GRACE_MS);
            }
          }
        };
        child.stdout?.on('data', read);
        child.stderr?.on('data', read);
        child.stdin?.on('error', () => {});
        child.once('error', (error) =>
          finish({ error: new Error(`Could not run ${what}: ${error.message}`) })
        );
        // `close`, not `exit`: the token can arrive in the last output, after the exit.
        child.once('close', (code, signalName) => {
          child = null;
          if (claude) {
            if (token) return finish({ login: { kind: 'setup-token', credential: token } });
            return finish({
              error: new Error(
                `${what} ended (${signalName ?? `exit ${code}`}) without a token. It printed:\n${lastLines()}`
              ),
            });
          }
          // Copilot CLI's own words; no other sign-in is read for them.
          const snag = provider === 'copilot' ? signInSnag(linesOf(terminalText(raw))) : null;
          if (snag === 'retry' && !retried && !settled) {
            retried = true;
            raw = '';
            launch();
            return;
          }
          if (snag === 'token-not-saved')
            return finish({
              error: new Error(`${what} signed in but kept no token. It printed:\n${lastLines()}`),
            });
          const unpaid =
            provider === 'muse' ? musePaymentRequired(linesOf(terminalText(raw))) : null;
          if (unpaid) return finish({ error: new Error(unpaid) });
          if (code !== 0)
            return finish({
              error: new Error(
                `${what} ended (${signalName ?? `exit ${code}`}) without signing in. It printed:\n${lastLines()}`
              ),
            });
          if (keptFiles) {
            readKept(home, keptFiles).then(
              (files) => finish({ login: { kind: 'login-files', files } }),
              (error: Error) => finish({ error: new Error(`${what} ${error.message}`) })
            );
            return;
          }
          if (loginFile === null) return finish({ login: { kind: 'kept-on-machine' } });
          readFile(loginFile, 'utf8').then(
            (text) => {
              if (provider === 'copilot') {
                const token = copilotTokenIn(text);
                if (!token)
                  return finish({
                    error: new Error(
                      `${what} signed in but kept no token in its config.json. It printed:\n${lastLines()}`
                    ),
                  });
                return finish({ login: { kind: 'api-key', credential: token } });
              }
              const credential = text.trim();
              try {
                const parsed: unknown = JSON.parse(credential);
                if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))
                  throw new Error('it is not a JSON object');
                // It ends without an error when the sign-in failed, having saved nothing.
                if (
                  provider === 'opencode' &&
                  (parsed as { openai?: { type?: unknown } }).openai?.type !== 'oauth'
                )
                  throw new Error('it holds no ChatGPT sign-in');
              } catch (error) {
                return finish({
                  error: new Error(
                    `${what} wrote a sign-in file that cannot be used: ${(error as Error).message}`
                  ),
                });
              }
              finish({ login: { kind: 'auth-json', credential } });
            },
            (error: Error) =>
              finish({
                error: new Error(`${what} signed in but wrote no sign-in file: ${error.message}`),
              })
          );
        });
      };
      launch();
    });
  }

  /**
   * The login files the CLI wrote under `home`: the first must be there, the
   * others are read if they are. Of a settings file (`KEPT_LOGIN_SETTINGS`)
   * only the login's key is kept, and none where the file holds no such key.
   */
  async function readKept(home: string, paths: readonly string[]): Promise<Record<string, string>> {
    const files: Record<string, string> = {};
    for (const [index, path] of paths.entries()) {
      let text: string;
      try {
        text = await readFile(join(home, path), 'utf8');
      } catch (error) {
        if (index > 0 && (error as NodeJS.ErrnoException).code === 'ENOENT') continue;
        throw new Error(`signed in but wrote no login at ~/${path}: ${(error as Error).message}`);
      }
      const key = KEPT_LOGIN_SETTINGS[path];
      if (key === undefined) {
        files[path] = text;
        continue;
      }
      const value = settingsKey(text, key);
      if (value !== undefined) files[path] = JSON.stringify({ [key]: value });
    }
    if (!files[paths[0]!]?.trim()) throw new Error(`signed in but left ~/${paths[0]} empty.`);
    return files;
  }

  function kill(): void {
    const running = child;
    if (!running) return;
    child = null;
    const signal = (name: NodeJS.Signals) => {
      try {
        if (running.pid !== undefined) process.kill(-running.pid, name);
        else running.kill(name);
      } catch {
        // Already gone.
      }
    };
    signal('SIGTERM');
    setTimeout(() => signal('SIGKILL'), KILL_GRACE_MS).unref();
  }

  return {
    page: () => page,
    enterCode: (code) => {
      const trimmed = code.trim();
      if (!CODE.test(trimmed)) throw new Error('That code cannot be typed in: it is not one line.');
      const stdin = child?.stdin;
      if (!stdin?.writable) throw new Error('The sign-in has already ended. Start it again.');
      entered = trimmed;
      sinceCode = '';
      stdin.write(trimmed);
      // A TUI reads a burst ending in Enter as a paste; Enter on its own submits it.
      // Without a terminal (agy), a line is what is read.
      setTimeout(() => {
        if (stdin.writable) stdin.write(input.provider === 'claude' ? '\r' : '\n');
      }, 300);
    },
    cancel: (reason) => {
      cancelled = reason;
      stop(reason);
    },
    done,
  };
}
