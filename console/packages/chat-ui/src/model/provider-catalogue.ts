import type { ModelKeySupport, ModelProvider } from './model-key-login';
import type { VertexFrom } from './vertex-login';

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
  | 'vertex'
  | 'model-key'
  | 'bedrock';
export type LoginKindOption = { value: LoginKind; label: string };

/** A kind of login Switch can give a machine, sealed to it: switch-core's `LoginKind`. */
export type GivenLoginKind =
  | 'setup-token'
  | 'api-key'
  | 'auth-json'
  | 'vertex'
  | 'model-key'
  | 'bedrock';

/**
 * What Switch can do for a provider beyond running it, as both apps read it:
 * the web from the server's providers list (`providerSupportFromServer`),
 * Console from its provider registry. switch-core's `providers/registry.py`
 * and Console's runtime registry (`@switch-console/agent-providers`'
 * `support.ts`) hold the same values, which a test on each side holds equal.
 */
export type ProviderSupport = {
  id: string;
  /**
   * The logins a machine can be given for it, in the order offered, as its
   * agent controller opens and applies a sealed one. Empty: none.
   */
  loginKinds: readonly GivenLoginKind[];
  /** Whether Console can send a machine this computer's own sign-in for it (`auth-json`). */
  localSignIn: boolean;
  /** How it takes a model provider's key (`model-key` in `loginKinds`); null where it takes none. */
  modelKey: ModelKeySupport | null;
  /**
   * Its browser sign-in on a machine, with whose account it is; null where it
   * has none. `cloudOnly`: offered on a Switch Cloud box alone (Pi's and
   * Cline's ChatGPT sign-in, which only the box's gateway can use).
   */
  browserSignIn: { account: string; cloudOnly?: boolean } | null;
  /**
   * How it runs on a Switch Cloud box; null where a box does not run it.
   * `login`: `gateway` where the box's provider gateway holds its login,
   * `kept` where the box keeps it in its agents' home, signed out by
   * removing it. `loginKinds`: the fewer logins a box takes, only those the
   * gateway fronts, beside the browser sign-in. `modelProviders`: the
   * model providers whose login a box takes for it, in the order a box
   * model login is chosen for it: for a model provider key, and the box's
   * own model logins (`box-model-logins.ts`).
   */
  cloud: {
    login: 'gateway' | 'kept';
    browserSignIn: boolean;
    loginKinds: readonly GivenLoginKind[];
    modelProviders: readonly ModelProvider[];
  } | null;
};

/** A provider's support as the server serves it (`GET /gateway/management/providers`). */
export type ServedProviderSupport = {
  id: string;
  login_kinds: readonly GivenLoginKind[];
  local_sign_in: boolean;
  model_key: {
    providers: readonly ModelProvider[];
    model: 'required' | 'optional' | 'none';
    base_url: boolean;
  } | null;
  browser_sign_in: { account: string; cloud_only?: boolean } | null;
  cloud: {
    login: 'gateway' | 'kept';
    browser_sign_in: boolean;
    login_kinds: readonly GivenLoginKind[];
    /** Absent from a server older than model keys on a box. */
    model_providers?: readonly ModelProvider[];
  } | null;
};

export function providerSupportFromServer(served: ServedProviderSupport): ProviderSupport {
  return {
    id: served.id,
    loginKinds: served.login_kinds,
    localSignIn: served.local_sign_in,
    modelKey: served.model_key && {
      providers: served.model_key.providers,
      model: served.model_key.model,
      baseUrl: served.model_key.base_url,
    },
    browserSignIn: served.browser_sign_in && {
      account: served.browser_sign_in.account,
      ...(served.browser_sign_in.cloud_only ? { cloudOnly: true } : {}),
    },
    cloud: served.cloud && {
      login: served.cloud.login,
      browserSignIn: served.cloud.browser_sign_in,
      loginKinds: served.cloud.login_kinds,
      modelProviders: served.cloud.model_providers ?? [],
    },
  };
}

/**
 * How a machine takes a model provider key for `provider`: as its CLI does,
 * or on a Switch Cloud box (`cloud`) only for the model providers the box
 * takes, with no endpoint of the person's own. Null where it takes none.
 */
export function modelKeyOn(provider: ProviderSupport, cloud: boolean): ModelKeySupport | null {
  const { modelKey } = provider;
  if (!modelKey || !cloud) return modelKey;
  // The box's own list, in its order: the gateway may front a model provider
  // the CLI isn't offered on a machine of the person's own.
  const providers = provider.cloud?.loginKinds.includes('model-key')
    ? [...provider.cloud.modelProviders]
    : [];
  return providers.length > 0 ? { ...modelKey, providers, baseUrl: false } : null;
}

/** A provider Switch only runs, or one an app's list does not name: no login to give, no browser sign-in, not on Switch Cloud. */
export function noProviderSupport(id: string): ProviderSupport {
  return {
    id,
    loginKinds: [],
    localSignIn: false,
    modelKey: null,
    browserSignIn: null,
    cloud: null,
  };
}

/** A provider's logins offered only with `additional_agent_providers` on (`FLAGGED_LOGIN_KINDS`). */
export type FlaggedLoginKinds = {
  readonly everywhere?: readonly GivenLoginKind[];
  readonly boxOnly?: readonly GivenLoginKind[];
};

/**
 * The logins of a provider every server offers that a server offers only
 * with its `additional_agent_providers` flag on, by provider. `everywhere`:
 * here and on Switch Cloud (switch-core's `flagged_login_kinds`): Claude
 * Code's Amazon Bedrock API key, Antigravity's Gemini API key and OpenCode's
 * model provider keys. `boxOnly`: on a Switch Cloud box alone, as a machine of
 * the person's own takes it either way (core's `cloud.flagged_login_kinds`):
 * Cursor's API key. agent-providers' `FLAGGED_LOGIN_KINDS`, which a test
 * holds this to.
 */
export const FLAGGED_LOGIN_KINDS: Readonly<Record<string, FlaggedLoginKinds>> = {
  claude: { everywhere: ['bedrock'] },
  antigravity: { everywhere: ['api-key'] },
  opencode: { everywhere: ['model-key'] },
  cursor: { boxOnly: ['api-key'] },
};

/**
 * `provider`'s support on a server whose `additional_agent_providers` flag is
 * `on`: with it off, without the logins only that flag offers
 * (`FLAGGED_LOGIN_KINDS`), so everything else reads as before them.
 */
export function supportWithFlag(provider: ProviderSupport, on: boolean): ProviderSupport {
  if (on) return provider;
  const { everywhere = [], boxOnly = [] } = FLAGGED_LOGIN_KINDS[provider.id] ?? {};
  const loginKinds = provider.loginKinds.filter((kind) => !everywhere.includes(kind));
  const cloudKinds = (provider.cloud?.loginKinds ?? []).filter(
    (kind) => !everywhere.includes(kind) && !boxOnly.includes(kind)
  );
  return {
    ...provider,
    loginKinds,
    modelKey: loginKinds.includes('model-key') ? provider.modelKey : null,
    // Nor the box model logins it would sign in with (Claude Code's).
    cloud: provider.cloud && {
      ...provider.cloud,
      loginKinds: cloudKinds,
      modelProviders: cloudKinds.includes('model-key') ? provider.cloud.modelProviders : [],
    },
  };
}

/** The support `list` names for `id`, or none where it doesn't name it. */
export function supportOf(list: readonly ProviderSupport[], id: string): ProviderSupport {
  return list.find((each) => each.id === id) ?? noProviderSupport(id);
}

/** How to get each provider's sign-in file, for a browser that picks it. */
const SIGN_IN_FILES: Record<string, string> = {
  codex:
    'Sign Codex in for this machine alone: run `codex login` with `CODEX_HOME` set to a new, empty folder, and pick the `auth.json` it writes there. It uses your ChatGPT subscription. Don’t pick a sign-in file Codex uses anywhere else, such as your own `~/.codex/auth.json`: a ChatGPT sign-in renews with a token that works only once, so the two would sign each other out.',
  opencode:
    'Sign OpenCode in for this machine alone: run `opencode auth login` with `XDG_DATA_HOME` set to a new, empty folder, and pick the `opencode/auth.json` it writes there. Don’t pick a sign-in file OpenCode uses anywhere else, such as your own `~/.local/share/opencode/auth.json`: a ChatGPT sign-in renews with a token that works only once, so the two would sign each other out.',
  antigravity:
    'Pick the sign-in file an older Antigravity ACP install writes (`antigravity-acp --login`): `~/.local/state/switch/antigravity-acp/antigravity-acp/acp_token.json`. Google’s agy CLI does not read one: sign it in with a browser, or give it a Vertex AI login.',
  muse: 'Pick the sign-in file Muse Code writes when you sign in with your Meta account (`muse login`): `~/.config/muse/auth.json`.',
};

/** Providers whose sign-in file may hold a ChatGPT sign-in, which renews with a token that works only once. */
const CHATGPT_SIGN_IN = new Set(['codex', 'opencode']);

/** What a provider's own API key is called, where "API key" alone would not say whose. */
const API_KEY_LABELS: Record<string, string> = {
  opencode: 'OpenCode Go API key',
  pi: 'OpenCode Go API key',
  antigravity: 'Gemini API key',
  droid: 'Factory API key',
  'mistral-vibe': 'Mistral API key',
  junie: 'Junie API key',
  copilot: 'GitHub token',
  cline: 'Cline API key',
  kiro: 'Kiro API key',
  'deepseek-harness': 'DeepSeek API key',
  muse: 'Meta API key',
};

/** Where a provider's own API key comes from, where a person would not guess. */
const API_KEY_HINTS: Record<string, string> = {
  codex: 'Paste an OpenAI API key.',
  pi: 'Paste an OpenCode Go API key, made in your OpenCode account at opencode.ai. Pi then uses your OpenCode Go subscription.',
  antigravity:
    'Paste a Gemini API key, made in Google AI Studio at aistudio.google.com/apikey. Antigravity then runs on the Gemini API, billed to that key. A Google sign-in Antigravity already has on the machine is used instead of the key.',
  droid:
    'Paste a Factory API key (fk-…), made in your Factory account under Settings → API keys. Droid needs one even to use a model key of your own.',
  'mistral-vibe': 'Paste a Mistral API key, made in Mistral’s console under API keys.',
  junie:
    'Paste a Junie API key, made at junie.jetbrains.com/cli, or give your organisation’s JetBrains service account (AI Seats, from JetBrains Console): its client ID and secret, and a workspace ID if it is not the account’s default. Its use is billed to that key or account.',
  copilot:
    'Paste a fine-grained GitHub personal access token with the Copilot Requests permission, made at github.com/settings/personal-access-tokens, or a GitHub OAuth token (gho_…), such as `gh auth token` prints. A classic token (ghp_…) is refused. Copilot then uses your own Copilot plan. A token made in a GHE.com tenant also needs the tenant’s host below.',
  cline: 'Paste a Cline API key, made in your Cline account at app.cline.bot.',
  kiro: 'Paste a Kiro API key (ksk_…), made at app.kiro.dev. Only paid Kiro plans (Pro, Pro+, Pro Max and Power) have API keys. A Kiro login already stored on the machine is used instead of the key: run kiro-cli logout there first.',
  'deepseek-harness':
    'Paste a DeepSeek API key (sk-…), made on platform.deepseek.com under API keys.',
  muse: 'Paste a Meta API key, the key Muse Code reads from META_API_KEY. It is used instead of a Meta account sign-in on the machine.',
};

/** What a provider's model provider key form says above its fields, where it needs saying. */
const MODEL_KEY_HINTS: Record<string, string> = {
  pi: 'Pi signs in to the model provider you pick with that provider’s own API key, billed by them. Claude Free, Pro and Max subscriptions cannot be used.',
  goose: 'Goose runs on the model provider and model you pick, with that provider’s own API key.',
  opencode:
    'OpenCode runs on the model provider you pick, with that provider’s own API key. On Switch Cloud, Vertex AI runs OpenCode’s Gemini models only.',
  qwen: 'Qwen Code runs on the model provider you pick, with that provider’s own API key. A Qwen Plus or Pro subscription signs in through Qwen OAuth in qwen itself instead, not here; Qwen OAuth’s free tier has ended.',
  'deepseek-harness':
    'DeepSeek Harness runs on the model provider and model you pick instead of DeepSeek’s own, with that provider’s own API key.',
  hermes:
    'Hermes runs on the model provider you pick, with that provider’s own API key, in a Hermes home of this agent’s own: your own Hermes setup on the machine is left as it is. Leave the model blank for the provider’s usual one.',
  'mistral-vibe':
    'Mistral Vibe runs on the model provider you pick instead of Mistral’s own, with that provider’s own API key: Claude through Anthropic or Amazon Bedrock, or OpenAI’s models. Leave the model blank for the provider’s usual one.',
  cline:
    'Cline runs on the model provider you pick, with that provider’s own API key. Name a model as Cline lists it for that provider, or leave it blank: Amazon Bedrock then uses its region’s Claude model, and other model providers Cline’s default. Cline runs a model it does not list on its default instead, and the sign-in check says so.',
};

/**
 * Said after a provider's model provider key hint where the form takes an
 * endpoint (`ModelKeySupport.baseUrl`), for the services its own models are
 * on. Qwen's are on OpenAI-compatible endpoints (Qwen Code's own list).
 */
const MODEL_KEY_ENDPOINT_HINTS: Record<string, string> = {
  cline:
    'An Anthropic or OpenAI endpoint of your own also works: name the model as that endpoint serves it.',
  qwen: 'For Qwen models, pick OpenAI and give an Alibaba Cloud Model Studio or QwenCloud key with that service’s endpoint, such as https://dashscope-intl.aliyuncs.com/compatible-mode/v1 or https://maas.qwencloudapi.com/compatible-mode/v1.',
};

/**
 * The logins a machine can be given for `provider` from this app. A sign-in
 * file is read from this computer where the app runs on one (`thisComputer`,
 * Console) and the provider can send it (`localSignIn`), and picked by the
 * person in a browser. A Switch Cloud box (`cloud`) is offered only the
 * logins it can use.
 */
export function providerLoginKinds(
  provider: ProviderSupport,
  thisComputer: boolean,
  cloud = false
): LoginKindOption[] {
  const kinds = cloud ? (provider.cloud?.loginKinds ?? []) : provider.loginKinds;
  return kinds.flatMap((kind): LoginKindOption[] => {
    if (kind === 'setup-token') return [{ value: 'setup-token', label: 'Setup token' }];
    if (kind === 'api-key')
      return [{ value: 'api-key', label: API_KEY_LABELS[provider.id] ?? 'API key' }];
    if (kind === 'model-key') return [{ value: 'model-key', label: 'Model provider key' }];
    if (kind === 'vertex') return [{ value: 'vertex', label: 'Vertex AI' }];
    if (kind === 'bedrock') return [{ value: 'bedrock', label: 'Amazon Bedrock' }];
    if (!thisComputer) return [{ value: 'auth-json', label: 'Sign-in file' }];
    return provider.localSignIn
      ? [{ value: 'this-computer', label: "This computer's sign-in" }]
      : [];
  });
}

/**
 * Whether no Switch Cloud box runs the provider (Kiro), so Switch Cloud's
 * setup cards and New agent leave it out rather than show a card that can't be
 * picked.
 */
export function keptOffCloud(provider: ProviderSupport): boolean {
  return provider.cloud === null;
}

/**
 * `provider` as a Switch Cloud box runs it, by what its controller reported
 * it can do: Antigravity's Vertex AI login, its own and the box's, and its
 * Gemini API key, which runs agy in the same gateway mode, only on a box that
 * says it runs one (the server's `antigravity_vertex`), as an older box can't
 * use it.
 */
export function cloudSupportOn(
  provider: ProviderSupport,
  box: { antigravityVertex: boolean | null | undefined }
): ProviderSupport {
  if (provider.id !== 'antigravity' || provider.cloud === null || box.antigravityVertex === true)
    return provider;
  return {
    ...provider,
    cloud: {
      ...provider.cloud,
      loginKinds: provider.cloud.loginKinds.filter(
        (kind) => kind !== 'vertex' && kind !== 'api-key'
      ),
      modelProviders: provider.cloud.modelProviders.filter((model) => model !== 'vertex'),
    },
  };
}

/**
 * The one Vertex AI region a Vertex AI login for `provider` may name on a
 * machine, and why; null where it may name any. Antigravity on a Switch Cloud
 * box reaches Vertex AI through the box's gateway at `global` alone, the only
 * location Google serves its Gemini models at.
 */
export function fixedVertexRegion(
  provider: string,
  cloud: boolean
): { region: string; why: string } | null {
  return cloud && provider === 'antigravity'
    ? {
        region: 'global',
        why: 'Antigravity on Switch Cloud runs on Vertex AI at location global only, where Google serves its Gemini models.',
      }
    : null;
}

/**
 * The `kept` providers whose browser sign-in on a Switch Cloud box ends in a
 * login given through Switch, as a pasted one is, rather than in files the box
 * keeps: Copilot's device sign-in, which ends in its token (agent-providers'
 * `box.browserSignInLogin`, which a test holds this to).
 */
export const CLOUD_SIGN_IN_GIVES_LOGIN: readonly string[] = ['copilot'];

/**
 * Whether a Switch Cloud device keeps the provider's browser sign-in itself
 * (Cursor's and Antigravity's, in its agents' home) rather than being given it
 * through Switch: removing it signs the provider out on the device. A key a
 * device keeps for its agents (Copilot's, Droid's…), typed or from Copilot's
 * device sign-in, is given through Switch, and removed like any given login.
 */
export function keptOnCloudDevice(provider: ProviderSupport): boolean {
  return (
    provider.cloud?.login === 'kept' &&
    provider.cloud.browserSignIn &&
    !CLOUD_SIGN_IN_GIVES_LOGIN.includes(provider.id)
  );
}

/** What a browser sign-in asks of the person, by provider, once the machine shows its page. */
const BROWSER_HINTS: Record<string, string> = {
  claude:
    'Sign in with your Claude account on the page that opens. Claude then shows a code: paste it here.',
  codex:
    'Sign in with your ChatGPT account on a page that opens in a new tab, and type in the code shown here. Device code sign-in must be turned on first: in your ChatGPT security settings, or by your workspace admin.',
  opencode:
    'Sign in with your ChatGPT account on a page that opens in a new tab, and type in the code shown here. OpenCode then uses your ChatGPT subscription.',
  pi: 'Sign in with your ChatGPT account on a page that opens in a new tab, and type in the code shown here. Pi then uses your ChatGPT subscription, through Switch Cloud, which keeps the sign-in.',
  cline:
    'Sign in with your ChatGPT account on a page that opens in a new tab, and type in the code shown here. Cline then uses your ChatGPT subscription, through Switch Cloud, which keeps the sign-in.',
  cursor:
    'Sign in with your Cursor account on a page that opens in a new tab; the machine notices by itself. The sign-in stays on the machine, where its agents use it.',
  antigravity:
    'Sign in with your Google account on a page that opens in a new tab, then paste back the code the page shows. The sign-in stays on the machine, where its agents use it.',
  kiro: 'Choose the account your Kiro account was made with (an AWS Builder ID, Google, GitHub or your organization’s IAM Identity Center), sign in on a page that opens in a new tab, and type in the code shown here. The sign-in stays on the machine, where its agents use it.',
  copilot:
    'Sign in with your GitHub account on a page that opens in a new tab, and type in the code shown here. Copilot then uses your own Copilot plan.',
  muse: 'Sign in with your Meta account on a page that opens in a new tab, and approve the code shown here. The sign-in stays on the machine, where its agents use it.',
  qwen: 'Sign in with your Qwen account on a page that opens in a new tab; the machine notices by itself. Qwen Code then uses your Qwen Plus or Pro subscription from chat.qwen.ai. The sign-in stays on the machine, where its agents use it.',
};

/**
 * Whether the `cursor` provider is named as Grok Build, which Cursor became:
 * so the server names it (its label) and Console (its catalogue) where the
 * server's `grok_build` flag is on, and so its hints follow the name.
 */
export function namedGrokBuild(provider: string, name: string): boolean {
  return provider === 'cursor' && /\bGrok Build\b/.test(name);
}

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

/**
 * Signing in through a browser, offered first where a machine can: null where
 * it can't. A Switch Cloud device signs in through a browser only the
 * providers whose login its gateway fronts or it keeps itself.
 */
export function browserSignInKind(
  provider: ProviderSupport,
  cloud: boolean
): LoginKindOption | null {
  const offered = cloud
    ? provider.cloud?.browserSignIn === true
    : provider.browserSignIn !== null && provider.browserSignIn.cloudOnly !== true;
  return offered ? { value: 'browser', label: 'Sign in with browser' } : null;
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
  provider: ProviderSupport,
  cloud: boolean,
  machineCan: boolean
): { kind: LoginKindOption | null; note: string | null } {
  const kind = browserSignInKind(provider, cloud);
  if (kind === null) return { kind: null, note: null };
  return machineCan ? { kind, note: null } : { kind: null, note: BROWSER_SIGN_IN_UPDATE_NOTE };
}

/**
 * What to give for a login of `kind`, for the provider called `name`. A model
 * provider key says where the provider's own models are when the form takes
 * an endpoint for it (`endpoint`, `ModelKeySupport.baseUrl`).
 */
export function loginHint(
  provider: string,
  name: string,
  kind: LoginKind,
  vertexFrom: VertexFrom,
  endpoint = false
): string {
  if (kind === 'vertex' && provider === 'antigravity')
    return `${loginHint('claude', name, kind, vertexFrom)} Antigravity runs on Vertex AI at location global, us or eu (on Switch Cloud, global only), and bills the project given here.`;
  if (kind === 'vertex')
    return vertexFrom === 'key'
      ? `${name} signs in to Google Vertex AI with a service account key. Make one for a service account that can use only Vertex AI (roles/aiplatform.user), and paste its JSON or pick its file.`
      : vertexFrom === 'this-computer'
        ? `${name} signs in to Google Vertex AI as you, with the sign-in \`gcloud auth application-default login\` made on this computer.`
        : `${name} signs in to Google Vertex AI as you, with the sign-in \`gcloud auth application-default login\` makes. Paste or pick the file it writes: application_default_credentials.json, in ~/.config/gcloud (%APPDATA%\\gcloud on Windows).`;
  if (kind === 'bedrock')
    return `${name} signs in to Amazon Bedrock with a Bedrock API key, made in the Bedrock console, and the AWS region it was made in. The model is optional: a Claude model or inference profile id available there, or an application inference profile ARN made in that region.`;
  if (kind === 'browser')
    return namedGrokBuild(provider, name)
      ? 'Sign in with your Grok or Cursor account on a page that opens in a new tab; the machine notices by itself. The sign-in stays on the machine, where its agents use it.'
      : (BROWSER_HINTS[provider] ??
          `Sign in with your ${name} account on a page that opens in a new tab.`);
  if (kind === 'setup-token')
    return 'Run `claude setup-token` in a terminal where you’re signed in to Claude, then paste the token here.';
  if (kind === 'auth-json')
    return SIGN_IN_FILES[provider] ?? `Pick the sign-in file ${name} writes when you sign in.`;
  if (kind === 'this-computer') {
    const sent = `The ${name} sign-in on this computer is sent, sealed for the machine.`;
    return CHATGPT_SIGN_IN.has(provider)
      ? `${sent} If it’s a ChatGPT sign-in, this computer and the machine then share it, and either can sign the other out when it renews. Sign ${name} in on the machine itself to avoid that.`
      : sent;
  }
  if (kind === 'model-key') {
    const hint =
      MODEL_KEY_HINTS[provider] ??
      `${name} runs on the model provider you pick, with that provider’s own API key.`;
    const where = endpoint ? MODEL_KEY_ENDPOINT_HINTS[provider] : undefined;
    return where ? `${hint} ${where}` : hint;
  }
  if (API_KEY_HINTS[provider]) return API_KEY_HINTS[provider];
  if (provider === 'opencode')
    return 'Paste an OpenCode Go API key, made in your OpenCode account at opencode.ai. OpenCode then uses your OpenCode Go subscription.';
  if (namedGrokBuild(provider, name))
    return 'Paste an xAI API key (`xai-…`, made at console.x.ai), or a Cursor API key for a machine with Cursor’s older CLI.';
  if (provider === 'cursor')
    return 'Paste a Cursor API key, made in the Cursor dashboard under Settings → API Keys, or a team service account’s key (Enterprise: Settings → API Keys → Service Accounts), billed to your team’s usage.';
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
