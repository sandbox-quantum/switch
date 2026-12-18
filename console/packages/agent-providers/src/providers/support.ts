import { join } from 'node:path';
import { grokBuildEnabled } from '@switch-console/shared';
import { parseBedrockLogin } from '../bedrock-login';
import {
  CLINE_GATEWAY_SETTINGS,
  CLINE_PROVIDERS,
  clineGatewaySettings,
} from '../cline/gateway-settings';
import {
  DSH_DEEPSEEK_ENDPOINTS,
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
import { PI_BASE_URL_ENV } from '../pi/extension';
import { PI_LOGIN_MODEL, PI_LOGIN_PROVIDER } from '../pi/sign-in';
import { parseVertexLogin, VERTEX_CREDENTIALS_FILE, vertexEnvironment } from '../vertex-login';
import { defaultModel } from './default-models';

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
  /** Whether a box signs it in through a browser. Needs `browserSignIn`. */
  browserSignIn: boolean;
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
};

/** Where `box` holds a login of `kind`: its own mode for that kind (`loginModes`), else `login`. */
export function boxLoginMode(box: ProviderBox, kind: GivenLoginKind): 'gateway' | 'kept' {
  return box.loginModes?.[kind] ?? box.login;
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
  return box?.login === 'kept' && box.browserSignIn;
}

/**
 * How a box runs a provider whose own API key its agents hold (`kept`): the
 * gateway does not speak its API, so the key goes in their environment. Only
 * that key is offered on a box: never a subscription or a shared login.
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
          Object.entries(environment('', { provider: '', kind, credential: marker }))
            .filter(([, value]) => value === marker)
            .map(([name]) => name)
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
   * `browser-sign-in.ts`, which the controller holds to this.
   */
  browserSignIn: { account: string } | null;
  /** How it runs on a Switch Cloud box, or null where a box neither installs nor runs it. */
  box: ProviderBox | null;
  /**
   * On a Switch Cloud box, the environment its CLI gets for a `model-key`
   * login the provider gateway fronts (`box.modelProviders`): pointed at the
   * gateway for that model provider, with the agent's gateway token where the
   * key would go, never the key. Absent where a box fronts no model key for it.
   */
  gatewayModelKeyEnvironment?: (login: GatewayModelKey) => Record<string, string>;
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
 */
export function claudeBedrockEnvironment(credential: string): Record<string, string> {
  const login = parseBedrockLogin(credential);
  return {
    CLAUDE_CODE_USE_VERTEX: '',
    CLAUDE_CODE_USE_BEDROCK: '1',
    AWS_BEARER_TOKEN_BEDROCK: login.key,
    AWS_REGION: login.region,
    ANTHROPIC_MODEL: login.model ?? defaultModel('amazon-bedrock', login.region),
  };
}

export const CLAUDE_SUPPORT: ProviderSupport = {
  // `bedrock` is offered only where `additional_agent_providers` is on
  // (switch-core's `login_kind_flags`, and the box controller).
  loginKinds: ['setup-token', 'api-key', 'vertex', 'bedrock'],
  loginEnvironment: (root, login) => {
    // Blank is unset to Claude Code: a variable the sessions inherit for
    // another way of signing in would otherwise be used instead of this one,
    // Bedrock mode included (`claudeBedrockEnvironment` sets it again).
    const cleared = {
      ANTHROPIC_API_KEY: '',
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
  loginKinds: ['api-key', 'auth-json'],
  loginEnvironment: (root) => ({ XDG_DATA_HOME: join(root, 'provider-data') }),
  modelKey: null,
  localSignIn: true,
  browserSignIn: { account: 'ChatGPT' },
  // On a box it signs in with an OpenCode Go API key only.
  box: {
    login: 'gateway',
    browserSignIn: false,
    loginKinds: ['api-key'],
    signInProxyHost: 'auth.openai.com',
    modelProviders: [],
  },
};

export const ANTIGRAVITY_SUPPORT: ProviderSupport = {
  loginKinds: ['auth-json', 'vertex'],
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
      : { GEMINI_HOME: join(root, 'provider-home') },
  modelKey: null,
  localSignIn: true,
  browserSignIn: { account: 'Google' },
  // On a box its Google sign-in is kept in the agents' home, while a Vertex
  // AI login (its own, or the box's model login) is fronted by the gateway:
  // agy runs in its enterprise gateway mode (`antigravity/gateway.ts`).
  box: {
    login: 'kept',
    loginModes: { vertex: 'gateway' },
    browserSignIn: true,
    loginKinds: ['vertex'],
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
  box: {
    login: 'kept',
    browserSignIn: true,
    loginKinds: [],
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
 * region's usual Claude inference profile (`eu.`, `us.`, `apac.`, `global.`):
 * a CLI left to its own Bedrock default picks a US-only model, which a key
 * made in another region is refused. Undefined for any other login naming
 * none, which keeps the CLI's own default.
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

/**
 * Pi signs in to a model provider with that provider's own key, never with a
 * Claude subscription. Its model provider ids are Switch's. Pi reads no
 * endpoint from its environment, so an Anthropic or OpenAI endpoint goes to
 * the Switch extension every session loads (`PI_BASE_URL_ENV`), which
 * registers it as that provider's base URL. On a Switch Cloud box that is how
 * the provider gateway fronts every model provider's key
 * (`gatewayModelKeyEnvironment`), each through Pi's own provider of it.
 */
export const PI_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['model-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'amazon-bedrock'],
    model: 'optional',
    baseUrl: true,
  },
  box: modelKeyGatewayBox([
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
    const login = modelKeyOf(given);
    if (login.provider === 'vertex') throw new Error(offTheBox('Pi', PI_SUPPORT, login.provider));
    const endpoint =
      login.baseUrl && (login.provider === 'anthropic' || login.provider === 'openai')
        ? { [PI_BASE_URL_ENV[login.provider]]: login.baseUrl }
        : {};
    return only(PI_KEYS, {
      ...only(PI_BASE_URL_ENV, endpoint),
      ...(login.provider === 'amazon-bedrock'
        ? bedrock(login)
        : { [PI_KEYS[login.provider]]: login.key }),
      ...piLoginModel(login),
    });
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
    return only(PI_KEYS, {
      ...only(PI_BASE_URL_ENV, {
        [PI_BASE_URL_ENV[pi]]: `${login.endpoint}${PI_GATEWAY_PATHS[login.provider]}`,
      }),
      [PI_KEYS[login.provider]]: login.token,
      ...where,
      ...piLoginModel(login),
    });
  },
};

const GOOSE_KEYS: Readonly<Partial<Record<ModelProvider, string>>> = {
  anthropic: 'ANTHROPIC_API_KEY',
  openai: 'OPENAI_API_KEY',
  google: 'GOOGLE_API_KEY',
  openrouter: 'OPENROUTER_API_KEY',
  xai: 'XAI_API_KEY',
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
 * Goose has no account: it is the provider (`GOOSE_PROVIDER`), the model
 * (`GOOSE_MODEL`, which it will not start without) and that provider's key.
 * An endpoint for OpenAI is its host and the path of its chat completions.
 * The key is read from the environment only, never the keyring a headless
 * machine has none of.
 */
export const GOOSE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['model-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'amazon-bedrock'],
    model: 'required',
    baseUrl: true,
  },
  // Not Vertex AI: Goose calls the region's host itself, and mints its own
  // token from a service account.
  box: modelKeyGatewayBox([
    'anthropic',
    'openai',
    'google',
    'amazon-bedrock',
    'xai',
    'openrouter',
    'groq',
  ]),
  loginEnvironment: (_root, given) => {
    const login = modelKeyOf(given);
    if (login.provider === 'vertex' || login.provider === 'groq')
      throw new Error(offTheBox('Goose', GOOSE_SUPPORT, login.provider));
    const endpoint: Record<string, string> = {};
    if (login.baseUrl && login.provider === 'anthropic') endpoint.ANTHROPIC_HOST = login.baseUrl;
    if (login.baseUrl && login.provider === 'openai') {
      const url = new URL(login.baseUrl);
      const path = url.pathname.replace(/^\/+|\/+$/g, '');
      endpoint.OPENAI_HOST = url.origin;
      endpoint.OPENAI_BASE_PATH = path ? `${path}/chat/completions` : 'chat/completions';
    }
    const key =
      login.provider === 'amazon-bedrock'
        ? bedrock(login)
        : { [GOOSE_KEYS[login.provider]!]: login.key };
    return {
      GOOSE_PROVIDER: GOOSE_PROVIDERS[login.provider]!,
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
  anthropic: { key: 'ANTHROPIC_API_KEY', url: 'ANTHROPIC_BASE_URL', model: 'ANTHROPIC_MODEL' },
  openai: { key: 'OPENAI_API_KEY', url: 'OPENAI_BASE_URL', model: 'OPENAI_MODEL' },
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
 * Qwen Code picks its provider from the key it finds when its settings name
 * none: Anthropic's or OpenAI's, each with its own endpoint and model
 * variables (checked with Qwen Code 0.29.7 without `~/.qwen/settings.json`).
 * An OpenAI-compatible service is OpenAI with its endpoint. On a Switch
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
  box: modelKeyGatewayBox([
    'anthropic',
    'openai',
    'google',
    'amazon-bedrock',
    'xai',
    'openrouter',
    'groq',
  ]),
  loginEnvironment: (_root, given) => {
    const login = modelKeyOf(given);
    if (login.provider !== 'anthropic' && login.provider !== 'openai')
      throw new Error(`Qwen Code takes no ${login.provider} key.`);
    const names = QWEN_KEYS[login.provider];
    const other = QWEN_KEYS[login.provider === 'anthropic' ? 'openai' : 'anthropic'];
    return {
      [other.key]: '',
      [names.key]: login.key,
      ...(login.baseUrl ? { [names.url]: login.baseUrl } : {}),
      ...(login.model ? { [names.model]: login.model } : {}),
    };
  },
  gatewayModelKeyEnvironment: (login) => {
    const { endpoint, token } = login;
    // Only the one model provider's key: Qwen picks its provider by the key it finds.
    const cleared = { ANTHROPIC_API_KEY: '', OPENAI_API_KEY: '', GEMINI_API_KEY: '' };
    if (login.provider === 'openai')
      return { ...cleared, ...throughLoginEnvironment(QWEN_SUPPORT, login) };
    // Qwen takes Anthropic or Gemini from its environment only with the model
    // too, and another OpenAI-compatible service's models aren't OpenAI's, so
    // a login that names none gets the model provider's usual one.
    const model = login.model ?? defaultModel(login.provider, login.region);
    if (login.provider === 'anthropic')
      return { ...cleared, ...throughLoginEnvironment(QWEN_SUPPORT, { ...login, model }) };
    if (login.provider === 'google')
      return {
        ...cleared,
        GEMINI_API_KEY: token,
        GEMINI_MODEL: model,
        GOOGLE_GEMINI_BASE_URL: endpoint,
      };
    if (login.provider === 'amazon-bedrock')
      return {
        ...cleared,
        ANTHROPIC_API_KEY: token,
        ANTHROPIC_BASE_URL: `${endpoint}/anthropic`,
        ANTHROPIC_MODEL: mantleModelId(model),
      };
    const path = QWEN_OPENAI_PATHS[login.provider];
    if (path === undefined) throw new Error(noLogin('Qwen Code', login.provider));
    return {
      ...cleared,
      OPENAI_API_KEY: token,
      OPENAI_BASE_URL: `${endpoint}${path}`,
      OPENAI_MODEL: model,
    };
  },
};

const JUNIE_KEYS: Readonly<Partial<Record<ModelProvider, { key: string; provider: string }>>> = {
  anthropic: { key: 'JUNIE_ANTHROPIC_API_KEY', provider: 'anthropic' },
  openai: { key: 'JUNIE_OPENAI_API_KEY', provider: 'openai' },
  google: { key: 'JUNIE_GOOGLE_API_KEY', provider: 'google' },
  openrouter: { key: 'JUNIE_OPENROUTER_API_KEY', provider: 'openrouter' },
};

/**
 * Junie signs in with a Junie API key, or runs on a model provider's key of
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
    providers: ['anthropic', 'openai', 'google', 'openrouter'],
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
    if (given.kind === 'api-key') return { JUNIE_API_KEY: given.credential };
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
 * that variable (`browser-sign-in.ts`). On a box, the token is kept in its
 * agents' environment, and only a pasted one is offered there.
 */
export const COPILOT_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key'],
  loginEnvironment: (_root, login) => ({ COPILOT_GITHUB_TOKEN: login.credential }),
  browserSignIn: { account: 'GitHub' },
  box: KEPT_KEY_BOX,
};

/**
 * Cline signs in with a Cline API key (`CLINE_API_KEY`), or runs on a model
 * provider's key of one's own: Cline's ACP mode then takes `CLINE_API_KEY` as
 * the key of the provider `CLINE_PROVIDER` names, with `CLINE_MODEL` as its
 * model, and Bedrock's region from `AWS_REGION` (checked with Cline 3.0.76
 * and no saved settings). Over ACP it ignores a key saved with `cline auth`
 * for another provider, and an endpoint in the environment: it takes one only
 * from its saved settings, so a login names none. Its account sign-in has no
 * headless flow, and its terms limit automation, so it is not offered. On a
 * box, only a Cline API key, kept in its agents' environment.
 */
export const CLINE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'model-key'],
  modelKey: {
    providers: ['anthropic', 'openai', 'google', 'openrouter', 'amazon-bedrock'],
    model: 'optional',
    baseUrl: false,
  },
  // On a box, a Cline API key is kept in its agents' environment; a model
  // provider's key is fronted by the gateway, the endpoint in a provider
  // settings file each launch writes (`cline/gateway-settings.ts`). Not
  // Vertex AI: Cline's Claude on Vertex needs the gateway to answer a token
  // exchange.
  box: keptKeyAndGatewayModelKeyBox([
    'anthropic',
    'openai',
    'google',
    'amazon-bedrock',
    'xai',
    'openrouter',
    'groq',
  ]),
  loginEnvironment: (_root, given) => {
    if (given.kind === 'api-key')
      return { CLINE_API_KEY: given.credential, CLINE_PROVIDER: 'cline', CLINE_MODEL: '' };
    const login = modelKeyOf(given);
    if (login.provider === 'vertex')
      throw new Error(offTheBox('Cline', CLINE_SUPPORT, login.provider));
    return {
      CLINE_API_KEY: login.key,
      CLINE_PROVIDER: CLINE_PROVIDERS[login.provider],
      CLINE_MODEL: loginModel(login) ?? '',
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
 * the gateway, which is that provider's `api_base`.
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
 * writes `$XDG_CONFIG_HOME/muse/auth.json`.
 */
export const MUSE_SUPPORT: ProviderSupport = {
  ...NO_SUPPORT,
  loginKinds: ['api-key', 'auth-json'],
  loginEnvironment: (root, login): Record<string, string> =>
    login.kind === 'auth-json'
      ? { XDG_CONFIG_HOME: join(root, 'provider-config'), META_API_KEY: '' }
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
 * its device flow on a machine nobody sits at, with an AWS Builder ID; the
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
 * needs the model. A machine's own `DEEPSEEK_BASE_URL` still applies to a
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
      return { DEEPSEEK_API_KEY: given.credential, [DSH_LOGIN_ROUTE]: '' };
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
  'CLAUDE_CODE_OAUTH_TOKEN',
  'CLAUDE_CODE_USE_VERTEX',
  'CLAUDE_CODE_USE_BEDROCK',
  'CLAUDE_CODE_SKIP_BEDROCK_AUTH',
  'ANTHROPIC_BEDROCK_BASE_URL',
  'AWS_ENDPOINT_URL_BEDROCK_RUNTIME',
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
  'JUNIE_LLM_PROVIDER',
  'JUNIE_MODEL',
  'JUNIE_OPENAI_API_KEY',
  'JUNIE_OPENROUTER_API_KEY',
  'KIRO_API_KEY',
  'META_API_KEY',
  MUSE_BASE_URL_ENV,
  'MISTRAL_API_KEY',
  ...VIBE_ROUTE_VARIABLES,
  'OPENAI_API_KEY',
  'OPENAI_BASE_PATH',
  'OPENAI_BASE_URL',
  'OPENAI_HOST',
  'OPENAI_MODEL',
  'OPENROUTER_API_KEY',
  PI_LOGIN_MODEL,
  PI_LOGIN_PROVIDER,
  ...Object.values(PI_BASE_URL_ENV),
  DSH_LOGIN_ROUTE,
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
    browser_sign_in: capabilities.browserSignIn && { account: capabilities.browserSignIn.account },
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
