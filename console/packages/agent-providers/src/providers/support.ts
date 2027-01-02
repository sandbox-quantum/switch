import { join } from 'node:path';
import { grokBuildEnabled } from '@switch-console/shared';
import { ANTIGRAVITY_GATEWAY_URL } from '../antigravity/gateway';
import { bedrockModelBoxRefusal, parseBedrockLogin } from '../bedrock-login';
import {
  CLINE_ENDPOINT_PROVIDERS,
  CLINE_GATEWAY_SETTINGS,
  CLINE_PROVIDERS,
  clineEndpointSettings,
  clineGatewaySettings,
} from '../cline/gateway-settings';
import { parseCopilotLogin } from '../copilot/ghe-host';
import {
  DSH_DEEPSEEK_ENDPOINTS,
  DSH_GIVEN_LOGIN,
  DSH_LOGIN_ROUTE,
  DSH_MODEL_PROVIDERS,
  DSH_ROUTE_KEYS,
  isDshModelProvider,
} from '../deepseek-harness/login-route';
import {
  HERMES_LOGIN_ROUTE,
  HERMES_OWN_HOME,
  HERMES_MODEL_PROVIDERS,
  type HermesModelProvider,
  hermesModelEnvironment,
  isHermesModelProvider,
} from '../hermes/login-profile';
import {
  JUNIE_GATEWAY_PROFILE,
  JUNIE_GATEWAY_PROXY,
  junieGatewayEnvironment,
} from '../junie/gateway-profile';
import {
  JUNIE_SERVICE_ACCOUNT_VARIABLES,
  junieApiKeyEnvironment,
  junieServiceAccountCredential,
} from '../junie/service-account';
import {
  isVibeModelProvider,
  NO_VIBE_ROUTE,
  VIBE_MODEL_PROVIDERS,
  VIBE_ROUTE_VARIABLES,
  type VibeModelProvider,
  vibeModelEnvironment,
  vibeVendorApiBase,
} from '../mistral-vibe/model-route';
import {
  type ModelKeyLogin,
  type ModelKeySupport,
  type ModelProvider,
  modelProviderLabel,
  parseModelKeyLogin,
} from '../model-key-login';
import { MUSE_BASE_URL_ENV } from '../muse/muse-adapter';
import { MUSE_CONFIG_HOME_ENV } from '../muse/sign-in';
import {
  OPENCODE_BOX_MODEL_PROVIDERS,
  OPENCODE_LOCAL_MODEL_PROVIDERS,
  openCodeGatewayModelKeyEnvironment,
  openCodeModelKeyEnvironment,
} from '../opencode/model-key';
import {
  PI_BASE_URL_ENV,
  PI_CHATGPT_BASE_URL_ENV,
  PI_OPENAI_COMPATIBLE_MODEL_ENV,
} from '../pi/extension';
import { PI_LOGIN_MODEL, PI_LOGIN_PROVIDER } from '../pi/sign-in';
import { QWEN_AUTH_TYPE_ENV } from '../qwen/qwen-acp';
import {
  parseVertexLogin,
  VERTEX_CREDENTIALS_FILE,
  VERTEX_VARIABLES,
  vertexEnvironment,
} from '../vertex-login';
import { bedrockGeography, defaultModel } from './default-models';

/**
 * What Switch can do for a provider beyond running it: give a machine its
 * login, sign it in through a browser on a machine nobody sits at, run it on
 * a Switch Cloud box, and send another machine this computer's sign-in. Each
 * provider's runtime carries these (`ProviderRuntime`), and every list of
 * providers for one of them is read from there: the agent host's login
 * schema, the box's providers, browser sign-ins, proxy hosts and kept
 * logins, and Console's catalogue, which its interface reads. A provider
 * opts into one by setting its field.
 *
 * switch-core's `providers/registry.py` holds the same fields for each
 * provider (`login_kinds`, `browser_sign_in`, `cloud`, `local_sign_in`) and
 * serves them to the web; `support.json` beside this file is both
 * registries' values, with each provider's auto mode (`supportsAutoMode`,
 * `newAgentAutoMode` and `newAgentAutoApprove` on its runtime), which a test
 * on each side holds its own to.
 */

/** A kind of login Switch can give a machine, sealed to it: switch-core's `LoginKind`. */
export const GIVEN_LOGIN_KINDS = [
  'api-key',
  'setup-token',
  'auth-json',
  'vertex',
  'model-key',
  'bedrock',
] as const;
export type GivenLoginKind = (typeof GIVEN_LOGIN_KINDS)[number];

/** A login given to a machine, as a provider's `loginEnvironment` reads it. */
export type GivenLoginCredential = { provider: string; kind: GivenLoginKind; credential: string };

/** How a provider runs on a Switch Cloud box: switch-core's `CloudSupport`, but for its egress hosts. */
export type ProviderBox = {
  /**
   * Where its login is held on a box. `gateway`: the controller's provider
   * gateway holds it (`gatewayPlanFor`), and the agents' CLI gets only a base
   * URL on the gateway and an opaque token. `kept`: the gateway can't front
   * the CLI's API, so the agents' CLI holds the login itself, where they
   * could read it: a risk accepted, as a box is one person's. A browser
   * sign-in's files are kept in the agents' home (`kept-logins.ts`), and a
   * given key (`loginKinds`) goes in the agents' environment, through
   * `loginEnvironment`.
   */
  login: 'gateway' | 'kept';
  /**
   * Where a kind of login is held when it isn't where `login` says: Cline's
   * and Junie's model provider key is fronted by the gateway (`gateway`),
   * while their vendor's own key is kept in their agents' environment. Read
   * it through `boxLoginMode`. Absent: every kind is held as `login` says.
   */
  loginModes?: Partial<Record<GivenLoginKind, 'gateway' | 'kept'>>;
  /**
   * Whether a box signs it in through a browser. Needs `browserSignIn`, but
   * for a sign-in only a box keeps (Qwen Code's: on a machine of the person's
   * own it is made in the CLI itself), whose box keeps its files.
   */
  browserSignIn: boolean;
  /**
   * For a `kept` provider whose browser sign-in ends in a login given
   * through Switch, as a pasted one is, rather than in files the box keeps
   * (`KEPT_LOGIN_FILES`): that login's kind (Copilot's device sign-in ends
   * in its token, kept as its `api-key`). Absent: a kept provider's browser
   * sign-in keeps files.
   */
  browserSignInLogin?: GivenLoginKind;
  /** The logins a box may be given for it, in the order offered: for `gateway`, those the gateway fronts. */
  loginKinds: readonly GivenLoginKind[];
  /**
   * A host its browser sign-in reaches, asked of the box's egress proxy
   * before the sign-in starts. One of switch-core's `egress_hosts` for it.
   * Null for a provider a box does not sign in through a browser.
   */
  signInProxyHost: string | null;
  /**
   * For a `model-key` login on a box, the model providers whose key it takes:
   * for `gateway`, those the gateway fronts (`gatewayPlanFor`), and never with
   * an endpoint of the person's own. Empty where a box takes no model key.
   * Also the box model logins (`model:<model provider>`) it signs in with
   * when it has no login of its own, in the order it prefers them: for a
   * provider that takes no model key (Claude Code), only those.
   * Each is one the provider's pinned CLI can be pointed at the gateway for
   * (the "Verified matrix" of the cloud-model-providers change), which may
   * be more than the CLI takes on a machine of the person's own
   * (`modelKey.providers`): the gateway path is its own.
   */
  modelProviders: readonly ModelProvider[];
  /**
   * Why a box can't run the CLI on `model` of a model provider it fronts for
   * it, or null where it can: a model the CLI sends somewhere the gateway
   * can't be put in front of. Absent: every model of `modelProviders` runs.
   */
  modelRefusal?: (provider: ModelProvider, model: string) => string | null;
};

/** Where `box` holds a login of `kind`: its own mode for that kind (`loginModes`), else `login`. */
export function boxLoginMode(box: ProviderBox, kind: GivenLoginKind): 'gateway' | 'kept' {
  return box.loginModes?.[kind] ?? box.login;
}

/**
 * A provider's logins a server offers only with its
 * `additional_agent_providers` flag on. `everywhere`: on a machine of the
 * person's own and on a Switch Cloud box (switch-core's
 * `flagged_login_kinds`). `boxOnly`: on a box alone, as a machine of the
 * person's own takes it either way (core's `cloud.flagged_login_kinds`).
 */
export type FlaggedLoginKinds = {
  readonly everywhere?: readonly GivenLoginKind[];
  readonly boxOnly?: readonly GivenLoginKind[];
};

/**
 * The logins of a provider every server offers that a server offers only
 * with its `additional_agent_providers` flag on, by provider: new on it
 * (Claude Code's Amazon Bedrock API key, Antigravity's Gemini API key,
 * OpenCode's model provider keys), or new on a Switch Cloud box (Cursor's
 * API key). A box uses one only while its server says the flag is on
 * (`flaggedLogin`); chat-ui's `FLAGGED_LOGIN_KINDS` is this, which a test
 * holds it to. A provider only that flag offers (Copilot, Qwen Code, Pi,
 * Cline) needs no entry: every login of it is flagged with it.
 */
export const FLAGGED_LOGIN_KINDS: Readonly<Record<string, FlaggedLoginKinds>> = {
  claude: { everywhere: ['bedrock'] },
  antigravity: { everywhere: ['api-key'] },
  opencode: { everywhere: ['model-key'] },
  cursor: { boxOnly: ['api-key'] },
};

/**
 * Whether a Switch Cloud box takes `login` only with `additional_agent_providers`
 * on (`FLAGGED_LOGIN_KINDS`, either kind).
 */
export function flaggedLogin(login: { provider: string; kind: GivenLoginKind }): boolean {
  const flagged = FLAGGED_LOGIN_KINDS[login.provider];
  return (
    (flagged?.everywhere?.includes(login.kind) ?? false) ||
    (flagged?.boxOnly?.includes(login.kind) ?? false)
  );
}

/**
 * A model provider's key on a Switch Cloud box, as the provider gateway hands
 * it to a CLI: the gateway's address to point the CLI at for that model
 * provider, and the agent's opaque gateway token where the key would go. The
 * key itself stays with the gateway.
 */
export type GatewayModelKey = {
  provider: ModelProvider;
  /** The gateway's address, e.g. `http://127.0.0.1:41000`. */
  endpoint: string;
  /** The agent's gateway token (`swpg_…`). */
  token: string;
  model?: string | undefined;
  /** Amazon Bedrock's AWS region; Vertex AI's Google Cloud region. */
  region?: string | undefined;
  /** Vertex AI only: the Google Cloud project. */
  project?: string | undefined;
  /**
   * A folder of the agent's own, where a CLI that needs a file beside its
   * login keeps it (Junie's home). Absent for a one-off sign-in check, whose
   * CLI keeps it in a folder of its own for the check.
   */
  root?: string | undefined;
};

/**
 * Whether a box keeps a browser sign-in's files for the provider in its
 * agents' home (Cursor's, Antigravity's): removing them is its sign-out
 * there. A `kept` provider signed in only with a given key has none.
 */
export function keepsSignInFiles(box: ProviderBox | null): boolean {
  return box?.login === 'kept' && box.browserSignIn && box.browserSignInLogin === undefined;
}

/**
 * How a box runs a provider whose own API key its agents hold (`kept`): the
 * gateway does not speak its API, so the key goes in their environment. Only
 * that key is offered on a box, never a browser sign-in or a shared login,
 * though the key may bill the person's own plan (Copilot's token theirs).
 */
const KEPT_KEY_BOX: ProviderBox = {
  login: 'kept',
  browserSignIn: false,
  loginKinds: ['api-key'],
  signInProxyHost: null,
  modelProviders: [],
};

/**
 * How a box runs a provider whose own API key its agents hold (`kept`, as
 * `KEPT_KEY_BOX`), and whose CLI can also run on a model provider's key the
 * gateway fronts (`model-key`, `gateway`): Cline, Junie. Its CLI is pointed
 * at the gateway through a settings file or a model profile, which hold the
 * gateway's address and token, never the key.
 */
function keptKeyAndGatewayModelKeyBox(modelProviders: readonly ModelProvider[]): ProviderBox {
  return {
    ...KEPT_KEY_BOX,
    loginKinds: ['api-key', 'model-key'],
    loginModes: { 'model-key': 'gateway' },
    modelProviders,
  };
}

/**
 * How a box runs a provider that signs in only with a model provider's key
 * (Goose, Pi, Qwen Code): the gateway holds the key of each of
 * `modelProviders`, and the CLI gets the gateway as that model provider's
 * endpoint and an opaque token (`gatewayModelKeyEnvironment`,
 * `gatewayPlanFor`).
 */
function modelKeyGatewayBox(modelProviders: readonly ModelProvider[]): ProviderBox {
  return {
    login: 'gateway',
    browserSignIn: false,
    loginKinds: ['model-key'],
    signInProxyHost: null,
    modelProviders,
  };
}

/**
 * The variables `support`'s given logins put the login itself in: those a
 * kept provider's agents hold on a box, and what is cleared from an agent's
 * configuration when its login is withdrawn.
 */
export function loginVariables(support: ProviderSupport, kinds = support.loginKinds): string[] {
  const environment = support.loginEnvironment;
  if (!environment) return [];
  const marker = 'switch-login-variable-probe';
  return [
    ...new Set(
      kinds
        .filter((kind) => kind === 'api-key' || kind === 'setup-token')
        .flatMap((kind) =>
          [marker, ...(support.loginVariableProbes?.(kind, marker) ?? [])].flatMap((credential) =>
            Object.entries(environment('', { provider: '', kind, credential }))
              .filter(([, value]) => value === marker)
              .map(([name]) => name)
          )
        )
    ),
  ];
}

export interface ProviderSupport {
  /**
   * The logins Switch can give a machine for it, in the order offered. Empty:
   * none, so its owner signs it in on the machine itself.
   */
  loginKinds: readonly GivenLoginKind[];
  /**
   * The environment the sessions of an agent host rooted at `root` run with
   * to use a login given to the machine: the CLI's token variable, or the
   * directory `materializeHostedProvider` writes its login file into under
   * `root`. Null for a provider that takes no given login. Read it through
   * `providerLoginEnvironment`.
   */
  loginEnvironment: ((root: string, login: GivenLoginCredential) => Record<string, string>) | null;
  /**
   * How it takes a `model-key` login (a model provider's key, and maybe the
   * model), or null where it takes none. Set exactly when `loginKinds` has
   * `model-key`.
   */
  modelKey: ModelKeySupport | null;
  /** Whether Console can send another machine this computer's own sign-in for it, as `auth-json`. */
  localSignIn: boolean;
  /**
   * A browser sign-in a machine's controller runs for someone elsewhere, with
   * whose account the person signs in (as the forms name it); null where it
   * has none. The sign-in itself, the command the controller runs and how it
   * reads the page, code and login, is in `@switch-console/plugins`'
   * `browser-sign-in.ts`, which the controller holds to this. `cloudOnly`:
   * only a Switch Cloud box runs it (`box.browserSignIn`), as only its
   * provider gateway can use the login it ends with (Pi's and Cline's
   * ChatGPT sign-in).
   */
  browserSignIn: { account: string; cloudOnly?: true } | null;
  /** How it runs on a Switch Cloud box, or null where a box neither installs nor runs it. */
  box: ProviderBox | null;
  /**
   * On a Switch Cloud box, the environment its CLI gets for a `model-key`
   * login the provider gateway fronts (`box.modelProviders`): pointed at the
   * gateway for that model provider, with the agent's gateway token where the
   * key would go, never the key. Absent where a box fronts no model key for it.
   */
  gatewayModelKeyEnvironment?: (login: GatewayModelKey) => Record<string, string>;
  /**
   * For a kind whose credential can take another shape than a bare key
   * (Junie's `api-key`, which can hold a JetBrains service account), a
   * credential of each such shape with `marker` in every secret part, so
   * `loginVariables` finds the variables that shape puts them in too.
   */
  loginVariableProbes?: (kind: GivenLoginKind, marker: string) => readonly string[];
}

/** A provider Switch only runs: every login is its owner's, made on the machine itself. */
export const NO_SUPPORT: ProviderSupport = {
  loginKinds: [],
  loginEnvironment: null,
  modelKey: null,
  localSignIn: false,
  browserSignIn: null,
  box: null,
};

/**
 * Claude Code on Amazon Bedrock with a Bedrock API key (a `bedrock` login),
 * on a machine of the person's own or a device: its Bedrock mode, which
 * sends `AWS_BEARER_TOKEN_BEDROCK` as a bearer token to the region's runtime
 * host. On a Switch Cloud box the provider gateway holds the key instead
 * (`gatewayPlanFor`).
 *
 * Claude Code picks its own models' geography by region, `apac.` for all of
 * Asia-Pacific (checked with 2.1.308) where it can't list the account's
 * inference profiles, as on a box. `ANTHROPIC_BEDROCK_REGION_PREFIX` gives
 * it the one the login's default model has, for its faster model too.
 */
export function claudeBedrockEnvironment(credential: string): Record<string, string> {
  const login = parseBedrockLogin(credential);
  return {
    CLAUDE_CODE_USE_VERTEX: '',
    CLAUDE_CODE_USE_BEDROCK: '1',
    AWS_BEARER_TOKEN_BEDROCK: login.key,
    AWS_REGION: login.region,
    ANTHROPIC_MODEL: login.model ?? defaultModel('amazon-bedrock', login.region),
    ANTHROPIC_BEDROCK_REGION_PREFIX: bedrockGeography(login.region),
  };
}

/**
 * Why a Switch Cloud box can't run `support`'s CLI on a login of a kind it
 * takes, for what the login holds (a Bedrock model its gateway won't call:
 * `bedrockModelBoxRefusal`; a model the CLI sends past the gateway:
 * `ProviderBox.modelRefusal`), in words to show as they are; null where it
 * can. A login that can't be read is null here: its own check says what is
 * wrong with it.
 */
export function boxLoginRefusal(
  support: Pick<ProviderSupport, 'box'> | null,
  login: GivenLoginCredential
): string | null {
  let key: { provider: ModelProvider; model?: string | undefined; region?: string | undefined };
  try {
    if (login.kind === 'bedrock')
      key = { provider: 'amazon-bedrock', ...parseBedrockLogin(login.credential) };
    else if (login.kind === 'model-key') key = parseModelKeyLogin(login.credential);
    else return null;
  } catch {
    return null;
  }
  const bedrock =
    key.provider === 'amazon-bedrock' ? bedrockModelBoxRefusal(key.model, key.region ?? '') : null;
  if (bedrock) return bedrock;
  return key.model ? (support?.box?.modelRefusal?.(key.provider, key.model) ?? null) : null;
}

export const CLAUDE_SUPPORT: ProviderSupport = {
  // `bedrock` is offered only where `additional_agent_providers` is on
  // (switch-core's `login_kind_flags`, and the box controller).
  loginKinds: ['setup-token', 'api-key', 'vertex', 'bedrock'],
  loginEnvironment: (root, login) => {
    // Blank is unset to Claude Code: a variable the sessions inherit for
    // another way of signing in would otherwise be used instead of this one,
    // Bedrock mode included (`claudeBedrockEnvironment` sets it again). An
    // inherited `ANTHROPIC_AUTH_TOKEN` beats the given key or token, and an
    // inherited `ANTHROPIC_BASE_URL` would be sent it.
    const cleared = {
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      ANTHROPIC_BASE_URL: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    };
    if (login.kind === 'bedrock')
      return { ...cleared, ...claudeBedrockEnvironment(login.credential) };
    if (login.kind === 'vertex')
      return {
        ...cleared,
        ...vertexEnvironment(
          'claude',
          parseVertexLogin(login.credential),
          join(root, VERTEX_CREDENTIALS_FILE)
        ),
      };
    return {
      ...cleared,
      CLAUDE_CODE_USE_VERTEX: '',
      ...(login.kind === 'api-key'
        ? { ANTHROPIC_API_KEY: login.credential }
        : { CLAUDE_CODE_OAUTH_TOKEN: login.credential }),
    };
  },
  modelKey: null,
  localSignIn: false,
  browserSignIn: { account: 'Claude' },
  box: {
    login: 'gateway',
    browserSignIn: true,
    loginKinds: ['setup-token', 'api-key', 'vertex', 'bedrock'],
    signInProxyHost: 'platform.claude.com',
    // Claude Code takes no model key, but signs in with the box's model login
    // for these, in this order (the box controller's `box-model-logins.ts`):
    // an Anthropic key as its API key, Vertex AI and Bedrock as its own.
    modelProviders: ['anthropic', 'vertex', 'amazon-bedrock'],
  },
};

export const CODEX_SUPPORT: ProviderSupport = {
  loginKinds: ['api-key', 'auth-json'],
  loginEnvironment: (root) => ({ CODEX_HOME: join(root, 'provider-home') }),
  modelKey: null,
  localSignIn: true,
  browserSignIn: { account: 'ChatGPT' },
  // A ChatGPT sign-in is given on a box through the browser alone.
  box: {
    login: 'gateway',
    browserSignIn: true,
    loginKinds: ['api-key'],
    signInProxyHost: 'auth.openai.com',
    modelProviders: [],
  },
};

export const OPENCODE_SUPPORT: ProviderSupport = {
  // `model-key` is offered only where `additional_agent_providers` is on
  // (`FLAGGED_LOGIN_KINDS`).
  loginKinds: ['api-key', 'auth-json', 'model-key'],
  // Blank is unset to OpenCode: an `OPENCODE_API_KEY` the sessions inherit
  // signs its own providers (OpenCode Zen and Go) in beside the given login.
  loginEnvironment: (root, login) => ({
    XDG_DATA_HOME: join(root, 'provider-data'),
    OPENCODE_API_KEY: '',
    ...(login.kind === 'model-key'
      ? openCodeModelKeyEnvironment(parseModelKeyLogin(login.credential))
      : {}),
  }),
  modelKey: { providers: OPENCODE_LOCAL_MODEL_PROVIDERS, model: 'optional', baseUrl: false },
  localSignIn: true,
  browserSignIn: { account: 'ChatGPT' },
  // On a box it signs in with an OpenCode Go API key, or a model provider's
  // key the gateway fronts (`opencode/model-key.ts`).
  box: {
    login: 'gateway',
    browserSignIn: false,
    loginKinds: ['api-key', 'model-key'],
    signInProxyHost: 'auth.openai.com',
    modelProviders: OPENCODE_BOX_MODEL_PROVIDERS,
  },
  gatewayModelKeyEnvironment: openCodeGatewayModelKeyEnvironment,
};

/**
 * Antigravity on a Gemini API key (`api-key`) on a machine of the person's
 * own: agy's own Gemini API key sign-in (`GEMINI_API_KEY`), which its ACP
 * session is sent only when agy could not sign itself in, so a Google
 * sign-in on the machine still wins. The Vertex AI and gateway variables are
 * blank, so neither is signed in with instead. On a Switch Cloud box the
 * provider gateway holds the key instead (`gatewayPlanFor`).
 */
function antigravityGeminiKeyEnvironment(key: string): Record<string, string> {
  return {
    ...Object.fromEntries(VERTEX_VARIABLES.antigravity.map((name) => [name, ''])),
    [ANTIGRAVITY_GATEWAY_URL]: '',
    AGY_LLM_GATEWAY_API_KEY: '',
    GEMINI_API_KEY: key,
  };
}

export const ANTIGRAVITY_SUPPORT: ProviderSupport = {
  // `api-key` (a Gemini API key) is offered only where
  // `additional_agent_providers` is on (`FLAGGED_LOGIN_KINDS`).
  loginKinds: ['auth-json', 'vertex', 'api-key'],
  loginEnvironment: (root, login): Record<string, string> =>
    // Blank, so a Gemini API key the sessions inherit is not signed in with instead.
    login.kind === 'vertex'
      ? {
          GEMINI_API_KEY: '',
          ...vertexEnvironment(
            'antigravity',
            parseVertexLogin(login.credential),
            join(root, VERTEX_CREDENTIALS_FILE)
          ),
        }
      : login.kind === 'api-key'
        ? antigravityGeminiKeyEnvironment(login.credential)
        : { GEMINI_HOME: join(root, 'provider-home') },
  modelKey: null,
  localSignIn: true,
  browserSignIn: { account: 'Google' },
  // On a box its Google sign-in is kept in the agents' home, while a Vertex
  // AI login (its own, or the box's model login) and a Gemini API key are
  // fronted by the gateway: agy runs in its enterprise gateway mode
  // (`antigravity/gateway.ts`).
  box: {
    login: 'kept',
    loginModes: { vertex: 'gateway', 'api-key': 'gateway' },
    browserSignIn: true,
    loginKinds: ['vertex', 'api-key'],
    signInProxyHost: 'oauth2.googleapis.com',
    modelProviders: ['vertex'],
  },
};

/**
 * The variable a key given for the `cursor` provider goes in. With
 * `grok_build` on (`grokBuildEnabled`), where it is Grok Build: an xAI key
 * (`xai-…`) in Grok Build's `XAI_API_KEY`, anything else in Cursor's
 * `CURSOR_API_KEY`, which a Cursor API key given before the rename still is.
 * Only that one is set: Grok Build takes an `XAI_API_KEY` set blank as its
 * key. Off, every key is Cursor's, as before.
 */
export function grokBuildKeyVariable(key: string): 'XAI_API_KEY' | 'CURSOR_API_KEY' {
  return grokBuildEnabled() && key.trim().startsWith('xai-') ? 'XAI_API_KEY' : 'CURSOR_API_KEY';
}

export const CURSOR_SUPPORT: ProviderSupport = {
  loginKinds: ['api-key'],
  loginEnvironment: (_root, login) => ({
    [grokBuildKeyVariable(login.credential)]: login.credential,
  }),
  modelKey: null,
  localSignIn: false,
  // Grok Build signs in with a Grok account; Cursor's CLI, and a Switch Cloud
  // box (which has Cursor's CLI), with a Cursor one.
  get browserSignIn() {
    return { account: grokBuildEnabled() ? 'Grok or Cursor' : 'Cursor' };
  },
  // On a box its browser sign-in is kept in the agents' home, and an API key
  // (a person's own, or a team's service account's) in their environment,
  // only where `additional_agent_providers` is on (`FLAGGED_LOGIN_KINDS`).
  box: {
    login: 'kept',
    browserSignIn: true,
    loginKinds: ['api-key'],
    signInProxyHost: 'api2.cursor.sh',
    modelProviders: [],
  },
};

/** The model-key login a login of kind `model-key` holds; throws for any other kind. */
function modelKeyOf(login: GivenLoginCredential): ModelKeyLogin {
  if (login.kind !== 'model-key')
    throw new Error(`A ${login.kind} login is not a model provider key.`);
  return parseModelKeyLogin(login.credential);
}

/**
 * `chosen`, with every other variable of `keys` blank: a key the sessions
 * inherit from the machine for another model provider is not used instead.
 */
function only(
  keys: Readonly<Record<string, string>>,
  chosen: Record<string, string>
): Record<string, string> {
  return {
    ...Object.fromEntries(Object.values(keys).map((name) => [name, ''])),
    ...chosen,
  };
}

/**
 * The model a login names, or for a Bedrock login that names none the
 * region's Claude inference profile (`defaultModel`: `us.`, `eu.`, `jp.`,
 * `au.` or `global.`): a CLI left to its own Bedrock default can pick one a
 * key made in another region is refused (Pi's is a `us.` profile), or one
 * the CLI doesn't list. Undefined for any other login naming none, which
 * keeps the CLI's own default.
 */
export function loginModel(login: {
  provider: ModelProvider;
  model?: string | undefined;
  region?: string | undefined;
}): string | undefined {
  if (login.model) return login.model;
  return login.provider === 'amazon-bedrock'
    ? defaultModel(login.provider, login.region)
    : undefined;
}

/** Why `cli` refuses a model provider's login on a machine of the person's own. */
function cloudOnly(cli: string, provider: ModelProvider): string {
  return `${cli} takes a ${modelProviderLabel(provider)} login only on a Switch Cloud box, through its provider gateway.`;
}

/** Why `cli` refuses a model provider's login it takes nowhere, a Switch Cloud box included. */
function noLogin(cli: string, provider: ModelProvider): string {
  return `${cli} takes no ${modelProviderLabel(provider)} login, on a Switch Cloud box or elsewhere.`;
}

/**
 * Why `cli`, with `support`, refuses a model provider's login on a machine of
 * the person's own: one it takes on a Switch Cloud box (`box.modelProviders`)
 * only there, any other nowhere.
 */
function offTheBox(cli: string, support: ProviderSupport, provider: ModelProvider): string {
  return support.box?.modelProviders.includes(provider)
    ? cloudOnly(cli, provider)
    : noLogin(cli, provider);
}

/**
 * `login`'s environment as `support`'s own `loginEnvironment` makes it for an
 * Anthropic or OpenAI key at another endpoint: the gateway, as each SDK takes
 * its base URL, with the agent's token as the key.
 */
function throughLoginEnvironment(
  support: ProviderSupport,
  login: GatewayModelKey
): Record<string, string> {
  if (login.provider !== 'anthropic' && login.provider !== 'openai')
    throw new Error(`Only an Anthropic or OpenAI key takes an endpoint, not ${login.provider}.`);
  if (!support.loginEnvironment) throw new Error('This provider takes no given login.');
  return support.loginEnvironment('', {
    provider: '',
    kind: 'model-key',
    credential: JSON.stringify({
      v: 1,
      provider: login.provider,
      key: login.token,
      ...(login.model ? { model: login.model } : {}),
      baseUrl: login.provider === 'anthropic' ? login.endpoint : `${login.endpoint}/v1`,
    }),
  });
}

/** The Amazon Bedrock API key and its region, as the AWS SDKs read them. */
function bedrock(login: { key: string; region?: string | undefined }): Record<string, string> {
  return { AWS_BEARER_TOKEN_BEDROCK: login.key, AWS_REGION: login.region ?? '' };
}

const PI_KEYS: Readonly<Record<ModelProvider, string>> = {
  anthropic: 'ANTHROPIC_API_KEY',
  openai: 'OPENAI_API_KEY',
  google: 'GEMINI_API_KEY',
  openrouter: 'OPENROUTER_API_KEY',
  'amazon-bedrock': 'AWS_BEARER_TOKEN_BEDROCK',
  xai: 'XAI_API_KEY',
  groq: 'GROQ_API_KEY',
  // Vertex AI's express mode, which the gateway turns into the login's own
  // project and region (`vertex_express_generate_content`).
  vertex: 'GOOGLE_CLOUD_API_KEY',
};

/**
 * Anthropic credentials Pi reads ahead of `ANTHROPIC_API_KEY`: a bearer token,
 * then an OAuth token such as a Claude subscription's. Blank, so one the
 * sessions inherit is not used instead of the given login.
 */
const PI_ANTHROPIC_TOKENS = { ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_OAUTH_TOKEN: '' };

/** Pi's id for each model provider, as its models are named (`<id>/<model>`). */
const PI_PROVIDERS: Readonly<Record<ModelProvider, keyof typeof PI_BASE_URL_ENV>> = {
  anthropic: 'anthropic',
  openai: 'openai',
  google: 'google',
  openrouter: 'openrouter',
  'amazon-bedrock': 'amazon-bedrock',
  xai: 'xai',
  groq: 'groq',
  vertex: 'google-vertex',
};

/** What each model provider's SDK in Pi adds to its base URL, so the gateway is given as Pi takes it. */
const PI_GATEWAY_PATHS: Readonly<Record<ModelProvider, string>> = {
  anthropic: '',
  openai: '/v1',
  google: '/v1beta',
  openrouter: '/api/v1',
  'amazon-bedrock': '',
  xai: '/v1',
  groq: '/openai/v1',
  vertex: '',
};

/**
 * The model a Pi session starts on, as Pi names models
 * (`<Pi's provider>/<model>`), and Pi's provider alone, which the adapter puts
 * in front of an agent's model given without one (`PI_LOGIN_PROVIDER`).
 */
function piLoginModel(login: {
  provider: ModelProvider;
  model?: string | undefined;
  region?: string | undefined;
}): Record<string, string> {
  const pi = PI_PROVIDERS[login.provider];
  const model = loginModel(login);
  return { [PI_LOGIN_MODEL]: model ? `${pi}/${model}` : '', [PI_LOGIN_PROVIDER]: pi };
}

/** The variables Pi's other logins (OpenCode Go, ChatGPT) are given in, blank. */
const PI_OTHER_LOGINS = { OPENCODE_API_KEY: '', [PI_CHATGPT_BASE_URL_ENV]: '' };

/**
 * Pi on a Switch Cloud box, which lets it reach no catalogue host (pi.dev):
 * offline, so it keeps the catalogue the image's Pi was built with rather
 * than have each start's refresh refused.
 */
const PI_ON_A_BOX = { PI_OFFLINE: '1' };

/**
 * Pi signs in to a model provider with that provider's own key, never with a
 * Claude subscription. An OpenAI key at an endpoint of the person's own runs
 * the login's model there over Chat Completions (`PI_OPENAI_COMPATIBLE_MODEL_ENV`),
 * as Pi knows only OpenAI's own models. A credential saved in Pi's own `auth.json` would win
 * over that key, so a session on a given login (`PI_LOGIN_PROVIDER`) runs on an
 * agent directory of its own without it (the adapter's `loginAgentDir`). Its
 * model provider ids are Switch's. Pi reads no
 * endpoint from its environment, so an Anthropic or OpenAI endpoint goes to
 * the Switch extension every session loads (`PI_BASE_URL_ENV`), which
 * registers it as that provider's base URL. On a Switch Cloud box that is how
 * the provider gateway fronts every model provider's key
 * (`gatewayModelKeyEnvironment`), each through Pi's own provider of it.
 */
export const PI_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  // A model provider's key, or an OpenCode Go key (`api-key`, Pi's
  // `opencode-go` provider).
  loginKinds: ['model-key', 'api-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'amazon-bedrock', 'xai', 'groq'],
    model: 'optional',
    baseUrl: true,
  },
  // On a box also a ChatGPT subscription, signed in through a browser with
  // Codex's sign-in and fronted by the gateway, which renews it as Codex's.
  browserSignIn: { account: 'ChatGPT', cloudOnly: true },
  box: {
    ...modelKeyGatewayBox([
      'anthropic',
      'openai',
      'google',
      'vertex',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ]),
    browserSignIn: true,
    loginKinds: ['model-key', 'api-key'],
    signInProxyHost: 'auth.openai.com',
  },
  loginEnvironment: (_root, given) => {
    if (given.kind === 'api-key') return piOpenCodeGoEnvironment(given.credential);
    const login = modelKeyOf(given);
    if (login.provider === 'vertex') throw new Error(offTheBox('Pi', PI_SUPPORT, login.provider));
    const endpoint =
      login.baseUrl && (login.provider === 'anthropic' || login.provider === 'openai')
        ? { [PI_BASE_URL_ENV[login.provider]]: login.baseUrl }
        : {};
    return {
      ...PI_OTHER_LOGINS,
      ...only(PI_KEYS, {
        ...PI_ANTHROPIC_TOKENS,
        ...only(PI_BASE_URL_ENV, endpoint),
        [PI_OPENAI_COMPATIBLE_MODEL_ENV]:
          login.provider === 'openai' && login.baseUrl ? (login.model ?? '') : '',
        ...(login.provider === 'amazon-bedrock'
          ? bedrock(login)
          : { [PI_KEYS[login.provider]]: login.key }),
        ...piLoginModel(login),
      }),
    };
  },
  gatewayModelKeyEnvironment: (login) => {
    const pi = PI_PROVIDERS[login.provider];
    const where: Record<string, string> =
      login.provider === 'amazon-bedrock'
        ? // Pi's Bedrock client speaks HTTP/2 unless told not to; the gateway speaks HTTP/1.1.
          { AWS_REGION: login.region ?? '', AWS_BEDROCK_FORCE_HTTP1: '1' }
        : login.provider === 'vertex'
          ? { GOOGLE_CLOUD_PROJECT: login.project ?? '', GOOGLE_CLOUD_LOCATION: login.region ?? '' }
          : {};
    return {
      ...PI_OTHER_LOGINS,
      ...only(PI_KEYS, {
        ...PI_ANTHROPIC_TOKENS,
        ...only(PI_BASE_URL_ENV, {
          [PI_BASE_URL_ENV[pi]]: `${login.endpoint}${PI_GATEWAY_PATHS[login.provider]}`,
        }),
        [PI_OPENAI_COMPATIBLE_MODEL_ENV]: '',
        [PI_KEYS[login.provider]]: login.token,
        ...where,
        ...piLoginModel(login),
        // A box lets Pi reach no catalogue host (pi.dev), so each start's
        // refresh of its model catalogue is refused: it keeps the catalogue the
        // image's Pi was built with. Not for OpenRouter, whose catalogue is the
        // key's own model list, which the gateway fronts.
        ...(login.provider === 'openrouter' ? {} : PI_ON_A_BOX),
      }),
    };
  },
};

/**
 * The model a Pi session on an OpenCode Go key starts on: Pi 1.8.0's own
 * default for its `opencode-go` provider. Named, so the adapter selects it
 * once the Switch extension has registered the provider's base URL: Pi picks
 * its default model before it loads extensions, and that model would keep
 * OpenCode Go's own address.
 */
export const PI_OPENCODE_GO_MODEL = 'opencode-go/kimi-k3.1-pro';

/**
 * Pi on an OpenCode Go key: its `opencode-go` provider, with the key in
 * `OPENCODE_API_KEY` and every model provider's key blank, at `baseUrl` where
 * one is given (a Switch Cloud box's provider gateway, under which Pi calls
 * each model's path as OpenCode Go serves it).
 */
export function piOpenCodeGoEnvironment(key: string, baseUrl?: string): Record<string, string> {
  return only(PI_KEYS, {
    ...PI_ANTHROPIC_TOKENS,
    ...only(PI_BASE_URL_ENV, baseUrl ? { [PI_BASE_URL_ENV['opencode-go']]: baseUrl } : {}),
    [PI_OPENAI_COMPATIBLE_MODEL_ENV]: '',
    [PI_CHATGPT_BASE_URL_ENV]: '',
    OPENCODE_API_KEY: key,
    [PI_LOGIN_MODEL]: PI_OPENCODE_GO_MODEL,
    [PI_LOGIN_PROVIDER]: 'opencode-go',
    ...(baseUrl ? PI_ON_A_BOX : {}),
  });
}

/**
 * Pi on a ChatGPT sign-in a Switch Cloud box's provider gateway holds: its
 * `openai-codex` provider at `baseUrl` (`PI_CHATGPT_BASE_URL_ENV`, which
 * carries the agent's gateway token), every key blank. Pi picks the model.
 */
export function piChatgptGatewayEnvironment(baseUrl: string): Record<string, string> {
  return only(PI_KEYS, {
    ...PI_ANTHROPIC_TOKENS,
    ...only(PI_BASE_URL_ENV, {}),
    [PI_OPENAI_COMPATIBLE_MODEL_ENV]: '',
    OPENCODE_API_KEY: '',
    [PI_CHATGPT_BASE_URL_ENV]: baseUrl,
    [PI_LOGIN_MODEL]: '',
    [PI_LOGIN_PROVIDER]: 'openai-codex',
    ...PI_ON_A_BOX,
  });
}

const GOOSE_KEYS: Readonly<Partial<Record<ModelProvider, string>>> = {
  anthropic: 'ANTHROPIC_API_KEY',
  openai: 'OPENAI_API_KEY',
  google: 'GOOGLE_API_KEY',
  openrouter: 'OPENROUTER_API_KEY',
  xai: 'XAI_API_KEY',
  groq: 'GROQ_API_KEY',
};

/**
 * Goose's provider for each model provider. Its Gemini API provider is
 * `google` (Goose 1.62 refuses `gemini`). Groq goes through Goose's `openai`
 * provider at Groq's OpenAI-compatible path: Goose's own `groq` has no host
 * setting, so it can't be pointed at the gateway.
 */
const GOOSE_PROVIDERS: Readonly<Partial<Record<ModelProvider, string>>> = {
  anthropic: 'anthropic',
  openai: 'openai',
  google: 'google',
  openrouter: 'openrouter',
  'amazon-bedrock': 'aws_bedrock',
  xai: 'xai',
  groq: 'openai',
};

/**
 * Goose's own default host for each model provider it takes on a person's
 * computer, set for a session whose login names no endpoint: Goose reads a
 * variable before its `config.yaml`, so a host left there by `goose
 * configure` (or another tool) doesn't take the given key elsewhere.
 */
const GOOSE_DEFAULT_HOSTS: Readonly<Partial<Record<ModelProvider, Record<string, string>>>> = {
  anthropic: { ANTHROPIC_HOST: 'https://api.anthropic.com' },
  openai: { OPENAI_HOST: 'https://api.openai.com', OPENAI_BASE_PATH: 'v1/chat/completions' },
  google: { GOOGLE_HOST: 'https://generativelanguage.googleapis.com' },
  openrouter: { OPENROUTER_HOST: 'https://openrouter.ai' },
};

/** The Bedrock models Goose 1.62 calls on Mantle by name rather than by the shape of their id. */
const GOOSE_MANTLE_MODELS: readonly string[] = [
  'google.gemma-4-31b',
  'google.gemma-4-26b-a4b',
  'google.gemma-4-e2b',
];

/**
 * Whether Goose sends Bedrock calls for `model` to Bedrock's Mantle API
 * rather than its runtime: OpenAI's GPT models (`openai.gpt-5.5`, `gpt-5.5`,
 * with or without a reasoning effort after them) and Gemma 4, as Goose 1.62's
 * `mantle_model_id` picks them. Goose calls Mantle at
 * `bedrock-mantle.<region>.api.aws` with no setting to point it elsewhere, so
 * on a box it would go past the gateway.
 */
export function gooseCallsMantle(model: string): boolean {
  if (GOOSE_MANTLE_MODELS.includes(model)) return true;
  const base = model.replace(/^openai\./, '').replace(/-(none|low|medium|high|xhigh)$/i, '');
  return /^gpt-\d/i.test(base);
}

function gooseBoxModelRefusal(provider: ModelProvider, model: string): string | null {
  if (provider !== 'amazon-bedrock' || !gooseCallsMantle(model)) return null;
  return `Goose calls ${model} through Bedrock's Mantle API at an address of its own, which Switch Cloud can't put its gateway in front of. Give Goose a Claude or other Bedrock model it calls through Bedrock's runtime, such as eu.anthropic.claude-opus-5-5, or an OpenAI key for GPT models.`;
}

/**
 * Goose has no account: it is the provider (`GOOSE_PROVIDER`), the model
 * (`GOOSE_MODEL`, which it will not start without) and that provider's key.
 * An endpoint for OpenAI is its host and the path of its chat completions;
 * with none, the provider's own host is set (`GOOSE_DEFAULT_HOSTS`). The key
 * is read from the environment only, never the keyring a headless machine
 * has none of. On Bedrock, an endpoint set in the AWS environment or profile
 * is ignored, so the key goes only to Bedrock in its region; an `AWS_REGION`
 * or `AWS_PROFILE` in Goose's own `config.yaml` still wins, as Goose 1.62
 * copies those over its environment before it reads them.
 */
export const GOOSE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['model-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'amazon-bedrock', 'xai', 'groq'],
    model: 'required',
    baseUrl: true,
  },
  // Not Vertex AI: Goose calls the region's host itself, and mints its own
  // token from a service account. Nor Bedrock's Mantle models, for the same reason.
  box: {
    ...modelKeyGatewayBox([
      'anthropic',
      'openai',
      'google',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ]),
    modelRefusal: gooseBoxModelRefusal,
  },
  loginEnvironment: (_root, given) => {
    const login = modelKeyOf(given);
    if (login.provider === 'vertex')
      throw new Error(offTheBox('Goose', GOOSE_SUPPORT, login.provider));
    const endpoint: Record<string, string> = { ...GOOSE_DEFAULT_HOSTS[login.provider] };
    if (login.baseUrl && login.provider === 'anthropic') endpoint.ANTHROPIC_HOST = login.baseUrl;
    if (login.baseUrl && login.provider === 'openai') {
      const url = new URL(login.baseUrl);
      const path = url.pathname.replace(/^\/+|\/+$/g, '');
      endpoint.OPENAI_HOST = url.origin;
      endpoint.OPENAI_BASE_PATH = path ? `${path}/chat/completions` : 'chat/completions';
    }
    const key =
      login.provider === 'amazon-bedrock'
        ? { ...bedrock(login), AWS_IGNORE_CONFIGURED_ENDPOINT_URLS: 'true' }
        : { [GOOSE_KEYS[login.provider]!]: login.key };
    return {
      // Groq straight from the machine is Goose's own Groq provider, which
      // needs no host; only the gateway needs it reached as OpenAI.
      GOOSE_PROVIDER: login.provider === 'groq' ? 'groq' : GOOSE_PROVIDERS[login.provider]!,
      GOOSE_MODEL: login.model ?? '',
      GOOSE_DISABLE_KEYRING: '1',
      ...key,
      ...endpoint,
    };
  },
  gatewayModelKeyEnvironment: (login) => {
    const { endpoint, token } = login;
    // Goose won't start without a model: a login that names none gets the model provider's usual one.
    const model = login.model ?? defaultModel(login.provider, login.region);
    if (login.provider === 'anthropic' || login.provider === 'openai')
      return throughLoginEnvironment(GOOSE_SUPPORT, { ...login, model });
    const goose = {
      GOOSE_PROVIDER: GOOSE_PROVIDERS[login.provider] ?? '',
      GOOSE_MODEL: model,
      GOOSE_DISABLE_KEYRING: '1',
    };
    switch (login.provider) {
      case 'google':
        return { ...goose, GOOGLE_API_KEY: token, GOOGLE_HOST: endpoint };
      case 'xai':
        return { ...goose, XAI_API_KEY: token, XAI_HOST: `${endpoint}/v1` };
      case 'openrouter':
        return { ...goose, OPENROUTER_API_KEY: token, OPENROUTER_HOST: endpoint };
      case 'groq':
        return {
          ...goose,
          OPENAI_API_KEY: token,
          OPENAI_HOST: endpoint,
          OPENAI_BASE_PATH: 'openai/v1/chat/completions',
        };
      case 'amazon-bedrock':
        return {
          ...goose,
          AWS_BEARER_TOKEN_BEDROCK: token,
          AWS_REGION: login.region ?? '',
          AWS_ENDPOINT_URL_BEDROCK_RUNTIME: endpoint,
          // Never the box's own instance role.
          AWS_EC2_METADATA_DISABLED: 'true',
        };
      default:
        throw new Error(noLogin('Goose', login.provider));
    }
  },
};

const QWEN_KEYS = {
  anthropic: {
    key: 'ANTHROPIC_API_KEY',
    url: 'ANTHROPIC_BASE_URL',
    model: 'ANTHROPIC_MODEL',
    baseUrl: 'https://api.anthropic.com',
  },
  openai: {
    key: 'OPENAI_API_KEY',
    url: 'OPENAI_BASE_URL',
    model: 'OPENAI_MODEL',
    baseUrl: 'https://api.openai.com/v1',
  },
} as const;

/** Where Qwen Code reaches each OpenAI-compatible model provider on the gateway: Qwen's OpenAI client, at its path. */
const QWEN_OPENAI_PATHS: Readonly<Partial<Record<ModelProvider, string>>> = {
  openai: '/v1',
  xai: '/v1',
  openrouter: '/api/v1',
  groq: '/openai/v1',
};

/** A Bedrock model or inference profile id without its geography (`eu.anthropic.…` → `anthropic.…`): Mantle's ids have none. */
export function mantleModelId(model: string): string {
  return model.replace(/^(?:us|eu|apac|au|ca|jp|global|us-gov)\./, '');
}

/**
 * The model Qwen Code runs on through Bedrock's Mantle API, for a Bedrock
 * login that names `model` or none. Mantle serves fewer models than Bedrock's
 * runtime: no Claude 5.5 model, so not the Bedrock default
 * (`anthropic.claude-opus-5-5` is "not found" there). With none named, Claude
 * Sonnet 5, which Mantle lists in its regions and Qwen Code runs on (checked
 * in eu-west-1).
 */
export function qwenMantleModel(model: string | undefined): string {
  return model ? mantleModelId(model) : 'anthropic.claude-sonnet-5';
}

/**
 * Qwen Code takes Anthropic's or OpenAI's key, each with its own endpoint
 * and model variables. Left to itself it picks its provider from the key it
 * finds only when the key, the model and the endpoint are all set, and only
 * when `~/.qwen/settings.json` names no provider (checked with Qwen Code
 * 0.29.7). So the login's auth type always goes with it
 * (`QWEN_AUTH_TYPE_ENV`, given to Qwen as `--auth-type`), with the endpoint
 * and model the login names or the model provider's own. An OpenAI-compatible
 * service is OpenAI with its endpoint; one that names no model keeps Qwen's
 * own default, a Qwen model, as the services the form names serve. On a Switch
 * Cloud box it reaches xAI, OpenRouter and Groq as OpenAI at their paths on
 * the gateway, the Gemini API through its Gemini client, and Amazon Bedrock
 * only through Bedrock's Anthropic-shaped Mantle API (it has no Bedrock
 * client of its own), so only in a region Mantle runs in. Not Vertex AI:
 * that would need the gateway to answer a token exchange.
 */
export const QWEN_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['model-key'],
  modelKey: { providers: ['openai', 'anthropic'], model: 'optional', baseUrl: true },
  // On a box, a model provider's key is fronted by the gateway, and its
  // subscription sign-in (Qwen OAuth for a Plus or Pro plan) is kept in the
  // agents' home, run through `qwen serve` by the controller
  // (`qwen-sign-in.ts` in plugins). Its sessions use that sign-in only where
  // given no model provider key (`qwenAuthTypeArgs`). Box only: on a machine
  // of the person's own the sign-in is made in Qwen itself.
  box: {
    ...modelKeyGatewayBox([
      'anthropic',
      'openai',
      'google',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ]),
    login: 'kept',
    loginModes: { 'model-key': 'gateway' },
    browserSignIn: true,
    signInProxyHost: 'auth.qwen.ai',
  },
  loginEnvironment: (_root, given) => {
    const login = modelKeyOf(given);
    if (login.provider !== 'anthropic' && login.provider !== 'openai')
      throw new Error(`Qwen Code takes no ${login.provider} key.`);
    const names = QWEN_KEYS[login.provider];
    const other = QWEN_KEYS[login.provider === 'anthropic' ? 'openai' : 'anthropic'];
    const ownService = login.provider === 'openai' && login.baseUrl !== undefined;
    const model = login.model ?? (ownService ? undefined : defaultModel(login.provider));
    return {
      [other.key]: '',
      [names.key]: login.key,
      [names.url]: login.baseUrl ?? names.baseUrl,
      [names.model]: model ?? '',
      [QWEN_AUTH_TYPE_ENV]: login.provider,
    };
  },
  gatewayModelKeyEnvironment: (login) => {
    const { endpoint, token } = login;
    // Only the one model provider's key.
    const cleared = { ANTHROPIC_API_KEY: '', OPENAI_API_KEY: '', GEMINI_API_KEY: '' };
    // Each through the gateway is the model provider's own service, so a login
    // that names no model gets the model provider's usual one.
    const model = login.model ?? defaultModel(login.provider, login.region);
    if (login.provider === 'anthropic' || login.provider === 'openai')
      return { ...cleared, ...throughLoginEnvironment(QWEN_SUPPORT, { ...login, model }) };
    if (login.provider === 'google')
      return {
        ...cleared,
        GEMINI_API_KEY: token,
        GEMINI_MODEL: model,
        GOOGLE_GEMINI_BASE_URL: endpoint,
        [QWEN_AUTH_TYPE_ENV]: 'gemini',
      };
    if (login.provider === 'amazon-bedrock')
      return {
        ...cleared,
        ANTHROPIC_API_KEY: token,
        ANTHROPIC_BASE_URL: `${endpoint}/anthropic`,
        ANTHROPIC_MODEL: qwenMantleModel(login.model),
        [QWEN_AUTH_TYPE_ENV]: 'anthropic',
      };
    const path = QWEN_OPENAI_PATHS[login.provider];
    if (path === undefined) throw new Error(noLogin('Qwen Code', login.provider));
    return {
      ...cleared,
      OPENAI_API_KEY: token,
      OPENAI_BASE_URL: `${endpoint}${path}`,
      OPENAI_MODEL: model,
      [QWEN_AUTH_TYPE_ENV]: 'openai',
    };
  },
};

const JUNIE_KEYS: Readonly<Partial<Record<ModelProvider, { key: string; provider: string }>>> = {
  anthropic: { key: 'JUNIE_ANTHROPIC_API_KEY', provider: 'anthropic' },
  openai: { key: 'JUNIE_OPENAI_API_KEY', provider: 'openai' },
  google: { key: 'JUNIE_GOOGLE_API_KEY', provider: 'google' },
  openrouter: { key: 'JUNIE_OPENROUTER_API_KEY', provider: 'openrouter' },
  xai: { key: 'JUNIE_GROK_API_KEY', provider: 'xai' },
};

/**
 * Junie signs in with a Junie API key or a JetBrains service account (its
 * `api-key` login holding one, `junie/service-account.ts`), or runs on a model provider's key of
 * one's own (`JUNIE_<PROVIDER>_API_KEY`), named with `JUNIE_LLM_PROVIDER` so
 * it does not prefer its own. Always in the environment, never `--auth`,
 * which older builds wrote to their logs. A model named `custom:<profile>` is
 * one of Junie's custom model profiles on the machine (any Anthropic- or
 * OpenAI-compatible endpoint), which reads the key from that variable itself:
 * Junie runs no custom model while `JUNIE_LLM_PROVIDER` names a provider.
 */
export const JUNIE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'model-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'xai'],
    model: 'optional',
    baseUrl: false,
  },
  // On a box, a Junie API key is kept in its agents' environment; a model
  // provider's key is fronted by the gateway, Junie running on a model
  // profile (or a Bedrock proxy) at the gateway (`junieGatewayEnvironment`).
  box: keptKeyAndGatewayModelKeyBox([
    'anthropic',
    'openai',
    'google',
    'vertex',
    'amazon-bedrock',
    'xai',
    'openrouter',
    'groq',
  ]),
  loginEnvironment: (_root, given) => {
    if (given.kind === 'api-key') return junieApiKeyEnvironment(given.credential);
    const login = modelKeyOf(given);
    const names = JUNIE_KEYS[login.provider];
    if (!names || login.provider === 'vertex')
      throw new Error(`Junie takes no ${login.provider} key.`);
    return {
      JUNIE_API_KEY: '',
      [names.key]: login.key,
      ...(login.model?.startsWith('custom:') ? {} : { JUNIE_LLM_PROVIDER: names.provider }),
      ...(login.model ? { JUNIE_MODEL: login.model } : {}),
    };
  },
  gatewayModelKeyEnvironment: junieGatewayEnvironment,
  loginVariableProbes: (kind, marker) =>
    kind === 'api-key'
      ? [junieServiceAccountCredential({ id: marker, secret: marker, workspace: marker })]
      : [],
};

/**
 * Factory Droid signs in with a Factory API key; its ACP mode needs one even
 * with a key of one's own. On a box, the key is kept in its agents'
 * environment.
 */
export const DROID_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key'],
  loginEnvironment: (_root, login) => ({ FACTORY_API_KEY: login.credential }),
  box: KEPT_KEY_BOX,
};

/**
 * GitHub Copilot signs in with a fine-grained GitHub token with the Copilot
 * Requests permission (`COPILOT_GITHUB_TOKEN`), its documented headless
 * sign-in. A machine nobody sits at signs in through a browser with GitHub's
 * device flow, which ends with the same: the OAuth token it kept, given as
 * that variable (`browser-sign-in.ts`). On a box, the token, pasted or from
 * that device sign-in (which the controller runs, reaching github.com), is
 * kept in its agents' environment.
 */
export const COPILOT_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key'],
  // A token for a GHE.com tenant names the tenant too (`parseCopilotLogin`),
  // which Copilot signs in to through COPILOT_GH_HOST.
  loginEnvironment: (_root, login) => {
    const { token, host } = parseCopilotLogin(login.credential);
    return { COPILOT_GITHUB_TOKEN: token, ...(host ? { COPILOT_GH_HOST: host } : {}) };
  },
  browserSignIn: { account: 'GitHub' },
  box: {
    ...KEPT_KEY_BOX,
    browserSignIn: true,
    browserSignInLogin: 'api-key',
    signInProxyHost: 'github.com',
  },
};

/**
 * Cline signs in with a Cline API key (`CLINE_API_KEY`), or runs on a model
 * provider's key of one's own: Cline's ACP mode then takes `CLINE_API_KEY` as
 * the key of the provider `CLINE_PROVIDER` names, with `CLINE_MODEL` as its
 * model, and Bedrock's region from `AWS_REGION` (checked with Cline 3.0.76
 * and no saved settings). Over ACP it ignores a key saved with `cline auth`
 * for another provider, and an endpoint in the environment: it takes one only
 * from its saved settings, so an Anthropic or OpenAI endpoint of the person's
 * own goes in a settings file each launch writes, as the gateway's does on a
 * box (`clineEndpointSettings`). Its account sign-in has no
 * headless flow, and its terms limit automation, so it is not offered. On a
 * box, only a Cline API key, kept in its agents' environment.
 */
export const CLINE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'model-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'amazon-bedrock', 'xai', 'groq'],
    model: 'optional',
    baseUrl: true,
  },
  // On a box also a ChatGPT subscription, signed in through a browser with
  // Codex's sign-in and fronted by the gateway (`clineChatgptGatewayEnvironment`).
  browserSignIn: { account: 'ChatGPT', cloudOnly: true },
  // On a box, a Cline API key is kept in its agents' environment; a model
  // provider's key is fronted by the gateway, the endpoint in a provider
  // settings file each launch writes (`cline/gateway-settings.ts`). Not
  // Vertex AI: Cline's Claude on Vertex needs the gateway to answer a token
  // exchange.
  box: {
    ...keptKeyAndGatewayModelKeyBox([
      'anthropic',
      'openai',
      'google',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ]),
    // Its Cline API key alone is kept: its ChatGPT sign-in, like its model
    // key, is fronted, so the box keeps no sign-in files of its.
    login: 'gateway',
    loginModes: { 'api-key': 'kept' },
    browserSignIn: true,
    signInProxyHost: 'auth.openai.com',
  },
  loginEnvironment: (_root, given) => {
    if (given.kind === 'api-key')
      return { CLINE_API_KEY: given.credential, CLINE_PROVIDER: 'cline', CLINE_MODEL: '' };
    const login = modelKeyOf(given);
    if (login.provider === 'vertex')
      throw new Error(offTheBox('Cline', CLINE_SUPPORT, login.provider));
    const model = loginModel(login);
    const own =
      login.baseUrl && (login.provider === 'anthropic' || login.provider === 'openai')
        ? { provider: login.provider, baseUrl: login.baseUrl, model }
        : null;
    return {
      CLINE_API_KEY: login.key,
      CLINE_PROVIDER: own
        ? CLINE_ENDPOINT_PROVIDERS[own.provider]
        : CLINE_PROVIDERS[login.provider],
      CLINE_MODEL: model ?? '',
      // Blank without one, so an endpoint given before does not stay.
      [CLINE_GATEWAY_SETTINGS]: own ? JSON.stringify(clineEndpointSettings(own)) : '',
      ...(login.provider === 'amazon-bedrock' ? { AWS_REGION: login.region ?? '' } : {}),
    };
  },
  gatewayModelKeyEnvironment: (given) => {
    const model = loginModel(given);
    const login = model ? { ...given, model } : given;
    return {
      CLINE_API_KEY: login.token,
      CLINE_PROVIDER: CLINE_PROVIDERS[login.provider],
      CLINE_MODEL: model ?? '',
      [CLINE_GATEWAY_SETTINGS]: JSON.stringify(clineGatewaySettings(login)),
      ...(login.provider === 'amazon-bedrock' ? { AWS_REGION: login.region ?? '' } : {}),
    };
  },
};

/** Where Vibe reaches each model provider on the gateway, as its `api_base` takes it. */
const VIBE_GATEWAY_PATHS: Readonly<Record<VibeModelProvider, string>> = {
  anthropic: '',
  openai: '/v1',
  'amazon-bedrock': '/anthropic',
};

/**
 * Mistral Vibe signs in with a Mistral API key, or runs on a model provider's
 * key of one's own: Anthropic's, OpenAI's, or an Amazon Bedrock API key for
 * Claude on Bedrock, as a provider of Vibe's config pointed at that model
 * provider (`vibeModelEnvironment`). On a Switch Cloud box the Mistral key is
 * kept in its agents' environment, and a model provider's key is fronted by
 * the gateway, which is that provider's `api_base`. A given Mistral key wins
 * over Vibe's own sign-in, a Mistral account's made on the machine itself
 * (`vibe-acp --setup`), which Switch gives no login for.
 */
export const MISTRAL_VIBE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'model-key'],
  modelKey: { providers: VIBE_MODEL_PROVIDERS, model: 'optional', baseUrl: true },
  box: keptKeyAndGatewayModelKeyBox(VIBE_MODEL_PROVIDERS),
  loginEnvironment: (_root, given) => {
    if (given.kind === 'api-key') return { MISTRAL_API_KEY: given.credential, ...NO_VIBE_ROUTE };
    const login = modelKeyOf(given);
    if (login.provider === 'vertex' || !isVibeModelProvider(login.provider))
      throw new Error(noLogin('Mistral Vibe', login.provider));
    return vibeModelEnvironment({
      provider: login.provider,
      key: login.key,
      model: login.model ?? defaultModel(login.provider, login.region),
      apiBase: login.baseUrl ?? vibeVendorApiBase(login.provider, login.region),
      region: login.region,
    });
  },
  gatewayModelKeyEnvironment: (login) => {
    if (!isVibeModelProvider(login.provider))
      throw new Error(noLogin('Mistral Vibe', login.provider));
    return vibeModelEnvironment({
      provider: login.provider,
      key: login.token,
      model: login.model ?? defaultModel(login.provider, login.region),
      apiBase: `${login.endpoint}${VIBE_GATEWAY_PATHS[login.provider]}`,
      region: login.region,
    });
  },
};

/**
 * Meta's Muse Code signs in with a Meta API key (`META_API_KEY`), or with a
 * Meta account subscription via `muse login` (OAuth device-code flow), which
 * writes `$XDG_CONFIG_HOME/muse/auth.json`. A sign-in file given to the machine
 * is kept under `MUSE_CONFIG_HOME_ENV`, which only `muse serve` runs on, so the
 * agent's other tools keep the config folder they had.
 */
export const MUSE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'auth-json'],
  loginEnvironment: (root, login): Record<string, string> =>
    login.kind === 'auth-json'
      ? { [MUSE_CONFIG_HOME_ENV]: join(root, 'provider-config'), META_API_KEY: '' }
      : { META_API_KEY: login.credential },
  localSignIn: true,
  browserSignIn: { account: 'Meta' },
  box: {
    login: 'kept',
    loginModes: { 'api-key': 'gateway' },
    browserSignIn: true,
    loginKinds: ['api-key'],
    signInProxyHost: 'auth.meta.com',
    modelProviders: [],
  },
};

/**
 * Kiro CLI signs in with a Kiro API key (paid Kiro plans only), or through
 * its device flow on a machine nobody sits at, with an AWS Builder ID (its
 * default), Google, GitHub or IAM Identity Center, as the person chooses; the
 * CLI keeps that login on the machine itself. A login stored there wins over
 * the key, which its check says (`KIRO_KEY_UNUSED`).
 */
export const KIRO_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key'],
  loginEnvironment: (_root, login) => ({ KIRO_API_KEY: login.credential }),
  browserSignIn: { account: 'AWS Builder ID' },
};

/**
 * DeepSeek Harness signs in with a DeepSeek API key (`DEEPSEEK_API_KEY`), or
 * runs on a model provider's key of one's own: Anthropic's or OpenAI's, each
 * maybe at another endpoint, or an Amazon Bedrock API key. That route goes in
 * `DSH_LOGIN_ROUTE`, which each session turns into a `--patch` overlay, and
 * needs the model. Either way a key saved in dsh's own credentials file
 * would win, so the sessions read none (`DSH_GIVEN_LOGIN`), on a machine and
 * on a box. A machine's own `DEEPSEEK_BASE_URL` still applies to a
 * DeepSeek key. On a Switch Cloud box the provider gateway holds either: a
 * DeepSeek key is fronted as DeepSeek's Anthropic-shaped API
 * (`dshGatewayEnvironment`, and `gatewayPlanFor` in the box controller), and
 * a model provider's key as that provider, the route's endpoint being the
 * gateway.
 */
export const DEEPSEEK_HARNESS_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'model-key'],
  modelKey: {
    providers: DSH_MODEL_PROVIDERS,
    model: 'required',
    baseUrl: true,
  },
  box: {
    login: 'gateway',
    browserSignIn: false,
    loginKinds: ['api-key', 'model-key'],
    signInProxyHost: null,
    modelProviders: DSH_MODEL_PROVIDERS,
  },
  loginEnvironment: (_root, given) => {
    // Blank, so a route given before does not stay in the agent's configuration.
    if (given.kind === 'api-key')
      return { DEEPSEEK_API_KEY: given.credential, [DSH_LOGIN_ROUTE]: '', [DSH_GIVEN_LOGIN]: '1' };
    const login = modelKeyOf(given);
    if (login.provider === 'vertex' || !isDshModelProvider(login.provider) || !login.model)
      throw new Error(`DeepSeek Harness cannot run on this ${login.provider} login.`);
    return only(DSH_ROUTE_KEYS, {
      ...(login.provider === 'amazon-bedrock'
        ? bedrock(login)
        : { [DSH_ROUTE_KEYS[login.provider]]: login.key }),
      [DSH_LOGIN_ROUTE]: JSON.stringify({
        provider: login.provider,
        model: login.model,
        ...(login.baseUrl ? { baseUrl: login.baseUrl } : {}),
      }),
      [DSH_GIVEN_LOGIN]: '1',
    });
  },
  gatewayModelKeyEnvironment: (login) => {
    if (!isDshModelProvider(login.provider))
      throw new Error(noLogin('DeepSeek Harness', login.provider));
    // pi-ai's Bedrock client speaks HTTP/2 unless told not to; the gateway speaks HTTP/1.1.
    const where: Record<string, string> =
      login.provider === 'amazon-bedrock'
        ? {
            AWS_REGION: login.region ?? '',
            AWS_BEDROCK_FORCE_HTTP1: '1',
            AWS_EC2_METADATA_DISABLED: 'true',
          }
        : {};
    return only(DSH_ROUTE_KEYS, {
      DEEPSEEK_API_KEY: '',
      ...Object.fromEntries(DSH_DEEPSEEK_ENDPOINTS.map((name) => [name, ''])),
      [DSH_ROUTE_KEYS[login.provider]]: login.token,
      ...where,
      [DSH_LOGIN_ROUTE]: JSON.stringify({
        provider: login.provider,
        model: loginModel(login) ?? defaultModel(login.provider, login.region),
        baseUrl: login.provider === 'openai' ? `${login.endpoint}/v1` : login.endpoint,
      }),
      [DSH_GIVEN_LOGIN]: '1',
    });
  },
};

/** Where Hermes reaches each model provider on the gateway, as its `model.base_url` takes it. */
const HERMES_GATEWAY_PATHS: Readonly<Record<HermesModelProvider, string | null>> = {
  // Hermes takes an Anthropic base URL only on Anthropic's hosts or under
  // `/anthropic`, which the gateway maps to Anthropic's own path.
  anthropic: '/anthropic',
  openai: '/v1',
  // Bedrock's runtime endpoint goes where AWS's SDK reads it instead.
  'amazon-bedrock': null,
};

/**
 * Hermes Agent signs in to a model provider of its own choosing on the
 * machine (`hermes model`), or runs on a model provider's key given through
 * Switch: Anthropic's, OpenAI's, or an Amazon Bedrock API key, which it keeps
 * in a Hermes home of the agent's own (`hermes/login-profile.ts`), where
 * neither the person's own `.env` nor a daemon started on another setup can
 * take its place: a profile of the person's own Hermes home on their machine,
 * a home of its own on a Switch Cloud box, where the gateway fronts the key.
 */
export const HERMES_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['model-key'],
  modelKey: { providers: HERMES_MODEL_PROVIDERS, model: 'optional', baseUrl: false },
  box: modelKeyGatewayBox(HERMES_MODEL_PROVIDERS),
  loginEnvironment: (_root, given) => {
    const login = modelKeyOf(given);
    if (login.provider === 'vertex' || !isHermesModelProvider(login.provider))
      throw new Error(noLogin('Hermes', login.provider));
    return hermesModelEnvironment({
      provider: login.provider,
      key: login.key,
      model: login.model ?? defaultModel(login.provider, login.region),
      region: login.region,
    });
  },
  gatewayModelKeyEnvironment: (login) => {
    if (!isHermesModelProvider(login.provider)) throw new Error(noLogin('Hermes', login.provider));
    const path = HERMES_GATEWAY_PATHS[login.provider];
    return hermesModelEnvironment({
      provider: login.provider,
      key: login.token,
      model: login.model ?? defaultModel(login.provider, login.region),
      baseUrl: path === null ? undefined : `${login.endpoint}${path}`,
      region: login.region,
      bedrockEndpoint: login.provider === 'amazon-bedrock' ? login.endpoint : undefined,
      ownHome: login.root ? join(login.root, 'hermes-home') : undefined,
    });
  },
};

/**
 * Every variable a `loginEnvironment` hands a login's key or settings in,
 * rather than the path of a file it wrote: removed from an agent's saved
 * configuration when the login is withdrawn (the agent controller's
 * `configWithoutLoginToken`). `support.test.ts` holds each provider's to it.
 */
export const GIVEN_LOGIN_VARIABLES: readonly string[] = [
  'ANTHROPIC_API_KEY',
  'ANTHROPIC_AUTH_TOKEN',
  'CLAUDE_CODE_OAUTH_TOKEN',
  'CLAUDE_CODE_USE_VERTEX',
  'CLAUDE_CODE_USE_BEDROCK',
  'CLAUDE_CODE_SKIP_BEDROCK_AUTH',
  'ANTHROPIC_BEDROCK_BASE_URL',
  'ANTHROPIC_BEDROCK_REGION_PREFIX',
  'AWS_ENDPOINT_URL_BEDROCK_RUNTIME',
  'AWS_IGNORE_CONFIGURED_ENDPOINT_URLS',
  'AWS_EC2_METADATA_DISABLED',
  'AWS_BEDROCK_FORCE_HTTP1',
  CLINE_GATEWAY_SETTINGS,
  'GEMINI_MODEL',
  'GOOGLE_CLOUD_API_KEY',
  'GOOGLE_CLOUD_LOCATION',
  'GOOGLE_CLOUD_PROJECT',
  'GOOGLE_GEMINI_BASE_URL',
  'GOOGLE_HOST',
  'GROQ_API_KEY',
  'JUNIE_HOME',
  'JUNIE_LITELLM_API_KEY',
  JUNIE_GATEWAY_PROFILE,
  JUNIE_GATEWAY_PROXY,
  'OPENROUTER_HOST',
  'XAI_API_KEY',
  'XAI_HOST',
  'CURSOR_API_KEY',
  'OPENCODE_API_KEY',
  'CLINE_API_KEY',
  'DEEPSEEK_API_KEY',
  'CLINE_MODEL',
  'CLINE_PROVIDER',
  'COPILOT_GITHUB_TOKEN',
  'ANTHROPIC_BASE_URL',
  'ANTHROPIC_HOST',
  'ANTHROPIC_MODEL',
  'AWS_BEARER_TOKEN_BEDROCK',
  'AWS_REGION',
  'FACTORY_API_KEY',
  'GEMINI_API_KEY',
  'GOOGLE_API_KEY',
  'GOOSE_DISABLE_KEYRING',
  'GOOSE_MODEL',
  'GOOSE_PROVIDER',
  'JUNIE_ANTHROPIC_API_KEY',
  'JUNIE_API_KEY',
  'JUNIE_GOOGLE_API_KEY',
  'JUNIE_GROK_API_KEY',
  'JUNIE_LLM_PROVIDER',
  'JUNIE_MODEL',
  'JUNIE_OPENAI_API_KEY',
  'JUNIE_OPENROUTER_API_KEY',
  ...Object.values(JUNIE_SERVICE_ACCOUNT_VARIABLES),
  'KIRO_API_KEY',
  'META_API_KEY',
  MUSE_BASE_URL_ENV,
  MUSE_CONFIG_HOME_ENV,
  'MISTRAL_API_KEY',
  ...VIBE_ROUTE_VARIABLES,
  'OPENAI_API_KEY',
  'OPENAI_BASE_PATH',
  'OPENAI_BASE_URL',
  'OPENAI_HOST',
  'OPENAI_MODEL',
  'OPENROUTER_API_KEY',
  // Pi's, blanked so an inherited one does not beat the login.
  'ANTHROPIC_AUTH_TOKEN',
  'ANTHROPIC_OAUTH_TOKEN',
  PI_CHATGPT_BASE_URL_ENV,
  'OPENCODE_AUTH_CONTENT',
  'OPENCODE_CONFIG_CONTENT',
  PI_LOGIN_MODEL,
  PI_LOGIN_PROVIDER,
  'PI_OFFLINE',
  ...Object.values(PI_BASE_URL_ENV),
  QWEN_AUTH_TYPE_ENV,
  PI_OPENAI_COMPATIBLE_MODEL_ENV,
  DSH_LOGIN_ROUTE,
  DSH_GIVEN_LOGIN,
  ...DSH_DEEPSEEK_ENDPOINTS,
  HERMES_LOGIN_ROUTE,
  HERMES_OWN_HOME,
];

/**
 * A provider's capabilities as switch-core serves them
 * (`GET /gateway/management/providers`), with the box's sign-in proxy host,
 * which core keeps among its egress hosts: the shape of `support.json`.
 */
export function supportWire(capabilities: ProviderSupport) {
  const { box } = capabilities;
  return {
    login_kinds: [...capabilities.loginKinds],
    browser_sign_in: capabilities.browserSignIn && {
      account: capabilities.browserSignIn.account,
      ...(capabilities.browserSignIn.cloudOnly ? { cloud_only: true } : {}),
    },
    cloud: box && {
      login: box.login,
      login_modes: { ...box.loginModes },
      browser_sign_in: box.browserSignIn,
      login_kinds: [...box.loginKinds],
      model_providers: [...box.modelProviders],
      sign_in_proxy_host: box.signInProxyHost,
    },
    local_sign_in: capabilities.localSignIn,
    model_key: capabilities.modelKey && {
      providers: [...capabilities.modelKey.providers],
      model: capabilities.modelKey.model,
      base_url: capabilities.modelKey.baseUrl,
    },
  };
}
