import { join } from 'node:path';
import { parseVertexLogin, VERTEX_CREDENTIALS_FILE, vertexEnvironment } from '../vertex-login';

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
 * registries' values, which a test on each side holds its own to.
 */

/** A kind of login Switch can give a machine, sealed to it: switch-core's `LoginKind`. */
export const GIVEN_LOGIN_KINDS = ['api-key', 'setup-token', 'auth-json', 'vertex'] as const;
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
 * Support for a provider whose given login is an API key in one variable its
 * CLI reads (`variable`), and which a box runs with that key kept in its
 * agents' environment (`kept`): the gateway does not speak its API. On a box,
 * only that key is offered: never a subscription or a shared login.
 */
function keyedSupport(variable: string): ProviderSupport {
  return {
    loginKinds: ['api-key'],
    loginEnvironment: (_root, login) => ({ [variable]: login.credential }),
    localSignIn: false,
    browserSignIn: null,
    box: { login: 'kept', browserSignIn: false, loginKinds: ['api-key'], signInProxyHost: null },
  };
}

/** GitHub Copilot: a fine-grained token with the Copilot Requests permission, its documented headless sign-in. */
export const COPILOT_SUPPORT = keyedSupport('COPILOT_GITHUB_TOKEN');
/** Factory Droid: a Factory API key (`fk-…`). */
export const DROID_SUPPORT = keyedSupport('FACTORY_API_KEY');
/** Cline: a Cline account's API key. Cline's own account sign-in has no headless flow, so it is not offered. */
export const CLINE_SUPPORT = keyedSupport('CLINE_API_KEY');
/** Junie: a Junie API key, made at junie.jetbrains.com/cli. */
export const JUNIE_SUPPORT = keyedSupport('JUNIE_API_KEY');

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
}

/** A provider Switch only runs: every login is its owner's, made on the machine itself. */
export const NO_SUPPORT: ProviderSupport = {
  loginKinds: [],
  loginEnvironment: null,
  localSignIn: false,
  browserSignIn: null,
  box: null,
};

export const CLAUDE_SUPPORT: ProviderSupport = {
  loginKinds: ['setup-token', 'api-key', 'vertex'],
  loginEnvironment: (root, login) => {
    // Blank is unset to Claude Code: a variable the sessions inherit for
    // another way of signing in would otherwise be used instead of this one.
    const cleared = { ANTHROPIC_API_KEY: '', CLAUDE_CODE_OAUTH_TOKEN: '' };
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
  localSignIn: false,
  browserSignIn: { account: 'Claude' },
  box: {
    login: 'gateway',
    browserSignIn: true,
    loginKinds: ['setup-token', 'api-key', 'vertex'],
    signInProxyHost: 'platform.claude.com',
  },
};

export const CODEX_SUPPORT: ProviderSupport = {
  loginKinds: ['api-key', 'auth-json'],
  loginEnvironment: (root) => ({ CODEX_HOME: join(root, 'provider-home') }),
  localSignIn: true,
  browserSignIn: { account: 'ChatGPT' },
  // A ChatGPT sign-in is given on a box through the browser alone.
  box: {
    login: 'gateway',
    browserSignIn: true,
    loginKinds: ['api-key'],
    signInProxyHost: 'auth.openai.com',
  },
};

export const OPENCODE_SUPPORT: ProviderSupport = {
  loginKinds: ['api-key', 'auth-json'],
  loginEnvironment: (root) => ({ XDG_DATA_HOME: join(root, 'provider-data') }),
  localSignIn: true,
  browserSignIn: { account: 'ChatGPT' },
  // On a box it signs in with an OpenCode Go API key only.
  box: {
    login: 'gateway',
    browserSignIn: false,
    loginKinds: ['api-key'],
    signInProxyHost: 'auth.openai.com',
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
  localSignIn: true,
  browserSignIn: { account: 'Google' },
  box: {
    login: 'kept',
    browserSignIn: true,
    loginKinds: [],
    signInProxyHost: 'oauth2.googleapis.com',
  },
};

export const CURSOR_SUPPORT: ProviderSupport = {
  loginKinds: ['api-key'],
  loginEnvironment: (_root, login) => ({ CURSOR_API_KEY: login.credential }),
  localSignIn: false,
  browserSignIn: { account: 'Cursor' },
  box: {
    login: 'kept',
    browserSignIn: true,
    loginKinds: [],
    signInProxyHost: 'api2.cursor.sh',
  },
};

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
      browser_sign_in: box.browserSignIn,
      login_kinds: [...box.loginKinds],
      sign_in_proxy_host: box.signInProxyHost,
    },
    local_sign_in: capabilities.localSignIn,
  };
}
