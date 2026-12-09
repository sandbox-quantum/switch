/**
 * The AI providers an app offers, as one list both apps draw from: which
 * providers there are (the server's list on the web, the provider registry in
 * Console, each filtered by the same feature flags), where each stands on the
 * chosen machine, and the logins each can be given there.
 */

/** A way a machine can be given a provider's login. */
export type LoginKind =
  | 'browser'
  | 'setup-token'
  | 'api-key'
  | 'auth-json'
  | 'this-computer'
  | 'vertex';
export type LoginKindOption = { value: LoginKind; label: string };

type LoginWay = 'setup-token' | 'api-key' | 'vertex' | 'sign-in-file';

/**
 * The logins a machine's agent controller takes for each provider, as it
 * opens and applies a sealed one (`@switch-console/agent-providers`'
 * `hostedCredentialSchema` and `materializeHostedProvider`), in the order
 * they are offered. A provider not here takes none.
 */
const LOGIN_WAYS: Record<string, readonly LoginWay[]> = {
  claude: ['setup-token', 'api-key', 'vertex'],
  codex: ['api-key', 'sign-in-file'],
  cursor: ['api-key'],
  opencode: ['api-key', 'sign-in-file'],
  antigravity: ['sign-in-file', 'vertex'],
};

/**
 * Where a Switch Cloud box takes fewer logins than other machines: only those
 * its provider gateway fronts (`agent-controller`'s `gatewayPlanFor`) beside
 * the browser sign-in. Codex's ChatGPT sign-in is given through the browser,
 * and Cursor and Antigravity take only theirs, which the box keeps where its
 * agents read it: their API key, sign-in file and Vertex AI login are not fronted.
 * OpenCode takes only an OpenCode Go API key there.
 */
const CLOUD_LOGIN_WAYS: Record<string, readonly LoginWay[]> = {
  codex: ['api-key'],
  opencode: ['api-key'],
  cursor: [],
  antigravity: [],
};

/** How to get each provider's sign-in file, for a browser that picks it. */
const SIGN_IN_FILES: Record<string, string> = {
  codex:
    'Pick the sign-in file Codex writes when you sign in with your ChatGPT account (`codex login`): `~/.codex/auth.json`. It uses your ChatGPT subscription.',
  opencode:
    'Pick the sign-in file OpenCode writes when you sign in (`opencode auth login`): `~/.local/share/opencode/auth.json`.',
  antigravity:
    'Pick the sign-in file Antigravity writes when Switch Console signs it in: `~/.local/state/switch/antigravity-acp/antigravity-acp/acp_token.json`.',
};

/**
 * The logins a machine can be given for `provider` from this app. A sign-in
 * file is read from this computer where the app runs on one (`thisComputer`,
 * Console), and picked by the person in a browser. A Switch Cloud box
 * (`cloud`) is offered only the logins it can use.
 */
export function providerLoginKinds(
  provider: string,
  thisComputer: boolean,
  cloud = false
): LoginKindOption[] {
  const ways = (cloud ? CLOUD_LOGIN_WAYS[provider] : undefined) ?? LOGIN_WAYS[provider] ?? [];
  return ways.map((way) => {
    if (way === 'setup-token') return { value: 'setup-token', label: 'Setup token' };
    if (way === 'api-key')
      return {
        value: 'api-key',
        label: provider === 'opencode' ? 'OpenCode Go API key' : 'API key',
      };
    if (way === 'vertex') return { value: 'vertex', label: 'Vertex AI' };
    return thisComputer
      ? { value: 'this-computer', label: "This computer's sign-in" }
      : { value: 'auth-json', label: 'Sign-in file' };
  });
}

/** The providers a machine's controller signs in through a browser. */
const BROWSER_SIGN_IN = new Set(['claude', 'codex', 'cursor', 'antigravity', 'opencode']);
/**
 * Those a Switch Cloud device signs in through a browser. The provider
 * gateway holds Claude Code's setup token and Codex's ChatGPT sign-in, so its
 * agents' CLIs never do. Cursor and Antigravity read a login only from their
 * own files, so theirs is kept on the device, where its agents read it.
 * OpenCode is given an OpenCode Go API key there instead.
 */
const CLOUD_BROWSER_SIGN_IN = new Set(['claude', 'codex', 'cursor', 'antigravity']);

/**
 * Whether a Switch Cloud device keeps the provider's sign-in itself (Cursor's
 * and Antigravity's, in its agents' home) rather than being given it through
 * Switch: removing it signs the provider out on the device.
 */
export function keptOnCloudDevice(provider: string): boolean {
  return provider === 'cursor' || provider === 'antigravity';
}

/** What a browser sign-in asks of the person, by provider, once the machine shows its page. */
const BROWSER_HINTS: Record<string, string> = {
  claude:
    'Sign in with your Claude account on the page that opens. Claude then shows a code: paste it here.',
  codex:
    'Sign in with your ChatGPT account on a page that opens in a new tab, and type in the code shown here.',
  opencode:
    'Sign in with your ChatGPT account on a page that opens in a new tab, and type in the code shown here. OpenCode then uses your ChatGPT subscription.',
  cursor:
    'Sign in with your Grok or Cursor account on a page that opens in a new tab; the machine notices by itself. The sign-in stays on the machine, where its agents use it.',
  antigravity:
    'Sign in with your Google account on a page that opens in a new tab, then paste back the code the page shows. The sign-in stays on the machine, where its agents use it.',
};

/** What to paste back into a browser sign-in waiting for the code its page shows. */
export function browserCodePrompt(provider: string): string {
  return provider === 'antigravity'
    ? 'Paste the code the page shows, or the full address of the page you landed on'
    : 'Paste the code the page shows';
}

/**
 * Another login to point to from a browser sign-in, for the people its page
 * turns away: Claude's sign-in is Anthropic's, which refuses someone whose
 * company has them on Claude through Google Cloud.
 */
const BROWSER_ALTERNATIVES: Record<
  string,
  { question: string; kind: LoginKind; action: string } | undefined
> = {
  claude: {
    question: 'Use Claude through Vertex AI or your company’s Google Cloud?',
    kind: 'vertex',
    action: 'Use Vertex AI instead',
  },
};

/** The login a browser sign-in for `provider` points to instead, where `kinds` offers it; else null. */
export function browserAlternative(
  provider: string,
  kinds: readonly LoginKindOption[]
): { question: string; kind: LoginKind; action: string } | null {
  const alternative = BROWSER_ALTERNATIVES[provider];
  return alternative && kinds.some((each) => each.value === alternative.kind) ? alternative : null;
}

/** Signing in through a browser, offered first where a machine can: null where it can't. */
export function browserSignInKind(provider: string, cloud: boolean): LoginKindOption | null {
  if (!(cloud ? CLOUD_BROWSER_SIGN_IN : BROWSER_SIGN_IN).has(provider)) return null;
  return { value: 'browser', label: 'Sign in with browser' };
}

/** Said where a machine's controller is too old to sign `provider` in through a browser. */
export const BROWSER_SIGN_IN_UPDATE_NOTE = 'Update this machine to sign in with a browser.';

/**
 * Signing in through a browser on a machine, where it can be: offered
 * (`kind`) only where the provider signs in that way and the machine's
 * controller says it can (`machineCan`, the server's `browser_sign_in`).
 * Where only the controller stands in the way, `note` says to update it.
 */
export function browserSignInOffer(
  provider: string,
  cloud: boolean,
  machineCan: boolean
): { kind: LoginKindOption | null; note: string | null } {
  const kind = browserSignInKind(provider, cloud);
  if (kind === null) return { kind: null, note: null };
  return machineCan ? { kind, note: null } : { kind: null, note: BROWSER_SIGN_IN_UPDATE_NOTE };
}

/** What to give for a login of `kind`, for the provider called `name`. */
export function loginHint(
  provider: string,
  name: string,
  kind: LoginKind,
  vertexFrom: 'key' | 'this-computer'
): string {
  if (kind === 'vertex')
    return vertexFrom === 'key'
      ? `${name} signs in to Google Vertex AI with a service account key. Make one for a service account that can use only Vertex AI (roles/aiplatform.user), and paste its JSON or pick its file.`
      : `${name} signs in to Google Vertex AI as you, with the sign-in \`gcloud auth application-default login\` made on this computer.`;
  if (kind === 'browser')
    return (
      BROWSER_HINTS[provider] ??
      `Sign in with your ${name} account on a page that opens in a new tab.`
    );
  if (kind === 'setup-token')
    return 'Run `claude setup-token` in a terminal where you’re signed in to Claude, then paste the token here.';
  if (kind === 'auth-json')
    return SIGN_IN_FILES[provider] ?? `Pick the sign-in file ${name} writes when you sign in.`;
  if (kind === 'this-computer')
    return `The ${name} sign-in on this computer is sent, sealed for the machine.`;
  if (provider === 'codex') return 'Paste an OpenAI API key.';
  if (provider === 'opencode')
    return 'Paste an OpenCode Go API key, made in your OpenCode account at opencode.ai. OpenCode then uses your OpenCode Go subscription.';
  if (provider === 'cursor')
    return 'Paste an xAI API key (`xai-…`, made at console.x.ai), or a Cursor API key for a machine with Cursor’s older CLI.';
  return `Paste a ${name} API key.`;
}

/** A provider a machine may run an agent with, as it last reported it. */
export type MachineProviderOption<P extends string> = {
  id: P;
  name: string;
  ready: boolean;
  problem: string | null;
};

/** How long after a machine connects the checks it starts with may still be reporting. */
const REPORT_PATIENCE_MS = 60_000;

/**
 * Whether a machine has reported every provider it runs: it checks them all
 * as it starts and reports each as its check ends, so one still missing from
 * a report made a minute after it connected is one it does not run. False
 * while either time is unknown.
 */
export function providerReportSettled(
  connectedAt: string | null,
  observedAt: string | null
): boolean {
  if (!connectedAt || !observedAt) return false;
  return Date.parse(observedAt) - Date.parse(connectedAt) >= REPORT_PATIENCE_MS;
}

/**
 * Each provider offered, in the order offered, with where it stands on the
 * machine: ready (installed and signed in), or why not. One the machine has
 * not reported is "not checked yet" while its report may still be coming
 * (`settled`, `providerReportSettled`), and "not available" once it is not.
 */
export function machineProviderOptions<P extends string>(
  offered: readonly { id: P; name: string }[],
  reported: readonly { provider: string; ready: boolean; problem: string | null }[],
  settled: boolean
): MachineProviderOption<P>[] {
  return offered.map((provider) => {
    const report = reported.find((entry) => entry.provider === provider.id);
    return {
      id: provider.id,
      name: provider.name,
      ready: report?.ready ?? false,
      problem: report ? report.problem : settled ? 'not available' : 'not checked yet',
    };
  });
}
