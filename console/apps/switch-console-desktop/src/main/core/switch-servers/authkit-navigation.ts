/**
 * Where the sign-in window showing WorkOS AuthKit's hosted page may go.
 *
 * The window shows AuthKit's own page, so an email and password, a new
 * account and its emailed code are all done in Console. It may load only the
 * Switch server, WorkOS's authorize endpoint the server sends it to, the
 * AuthKit domain that endpoint sends it on to, and the address on this computer
 * the sign-in is handed back to. The WorkOS hosts are learned from the
 * redirects themselves, each from the one before it, so nothing a page shows
 * can widen the list. A WorkOS environment with domains of its own has one
 * more: WorkOS's authorize endpoint sends the sign-in to the same endpoint on
 * the environment's authentication domain, which sends it on to AuthKit's.
 *
 * Anywhere else is an identity provider the person picked on AuthKit's page:
 * Google, GitHub, Microsoft, or their organization's own. Google refuses to
 * sign anyone in inside an embedded window, so none is loaded there; the
 * sign-in starts again in the system browser instead, straight to that
 * provider where WorkOS can name it.
 */

/** WorkOS's names for the identity providers a sign-in can go straight to. */
export type AuthKitDirectProvider = 'GoogleOAuth' | 'GitHubOAuth' | 'MicrosoftOAuth' | 'AppleOAuth';

/** The pages each provider signs people in on, by hostname. */
const PROVIDER_HOSTS: Record<AuthKitDirectProvider, readonly string[]> = {
  GoogleOAuth: ['accounts.google.com'],
  GitHubOAuth: ['github.com'],
  MicrosoftOAuth: ['login.microsoftonline.com', 'login.microsoft.com', 'login.live.com'],
  AppleOAuth: ['appleid.apple.com'],
};

/** The provider whose sign-in page `hostname` is, or null for one WorkOS has no name for. */
export function directProviderFor(hostname: string): AuthKitDirectProvider | null {
  const host = hostname.toLowerCase();
  for (const [provider, hosts] of Object.entries(PROVIDER_HOSTS)) {
    if (hosts.includes(host)) return provider as AuthKitDirectProvider;
  }
  return null;
}

/** An email address, as far as a sign-in hint needs one to look like one. */
const LOGIN_HINT = /^[^\s@]{1,256}@[^\s@]{1,256}$/;

/**
 * The address the person typed, when the page that sends them to their
 * organization's identity provider passes it on (`login_hint`, as OIDC and
 * WorkOS name it), so the browser can start from it; null otherwise.
 */
function loginHintIn(url: URL): string | null {
  const hint = url.searchParams.get('login_hint');
  return hint !== null && hint.length <= 320 && LOGIN_HINT.test(hint) ? hint : null;
}

/** Where a sign-in sent to an identity provider starts again in the system browser. */
export type BrowserHandOff = {
  /** Straight to this provider, past AuthKit's page; null for AuthKit's page. */
  provider: AuthKitDirectProvider | null;
  /** The address to start AuthKit's page from, when one is known. */
  loginHint: string | null;
  /** The hostname the window was stopped from loading, for the log. */
  host: string;
};

export type AuthKitNavigation =
  | { kind: 'allow' }
  /** Not a web page: refused, and nothing else happens. */
  | { kind: 'block' }
  /** An identity provider: refused here, and started again in the browser. */
  | { kind: 'browser'; handOff: BrowserHandOff };

/** Server path of the hop a server makes to the host its sign-in returns to. */
const LOGIN_PATH = '/auth/oidc/login';
/** Marks that hop (`_ON_CALLBACK_HOST` in switch-core's `oidc_routes.py`). */
const ON_CALLBACK_HOST = 'on_callback_host';
/** WorkOS's authorize endpoint, which the server sends a sign-in to. */
const AUTHORIZE_PATH = '/user_management/authorize';

function parsed(url: string): URL | null {
  try {
    return new URL(url);
  } catch {
    return null;
  }
}

export class AuthKitNavigationPolicy {
  private readonly serverOrigins: Set<string>;
  private readonly handoff: URL;
  /** WorkOS's authorize endpoint, and the environment's own domain for it when it has one. */
  private readonly authorizeOrigins = new Set<string>();
  private authKitOrigin: string | null = null;
  /** The origin of the page the window is on, or is being redirected from. */
  private current: string;

  /**
   * `serverOrigins`: every address the Switch server answers on that Console
   * knows of; `startUrl`, the server's page the window opens on, whose
   * address counts as the server's too; `handoffUrl`, where the server hands
   * the finished sign-in back to on this computer.
   */
  constructor(serverOrigins: readonly string[], startUrl: string, handoffUrl: string) {
    this.current = new URL(startUrl).origin;
    this.serverOrigins = new Set([...serverOrigins, this.current]);
    this.handoff = new URL(handoffUrl);
  }

  /**
   * Whether the window's main frame may go to `url`, from a link or script on
   * the page (`navigate`) or a server's redirect (`redirect`).
   */
  decide(url: string, kind: 'navigate' | 'redirect'): AuthKitNavigation {
    const target = parsed(url);
    if (target === null) return { kind: 'block' };
    if (target.origin === this.handoff.origin && target.pathname === this.handoff.pathname)
      return this.allow(target);
    if (target.protocol !== 'https:' && target.protocol !== 'http:') return { kind: 'block' };
    const origin = target.origin;
    if (this.serverOrigins.has(origin)) return this.allow(target);

    const fromServer = kind === 'redirect' && this.serverOrigins.has(this.current);
    if (
      fromServer &&
      target.pathname.endsWith(LOGIN_PATH) &&
      target.searchParams.has(ON_CALLBACK_HOST)
    ) {
      this.serverOrigins.add(origin);
      return this.allow(target);
    }
    const secure = target.protocol === 'https:';
    const toAuthorize = secure && target.pathname === AUTHORIZE_PATH;
    if (fromServer && toAuthorize && this.authorizeOrigins.size === 0) {
      this.authorizeOrigins.add(origin);
      return this.allow(target);
    }
    if (this.authorizeOrigins.has(origin)) return this.allow(target);
    if (
      kind === 'redirect' &&
      secure &&
      this.authKitOrigin === null &&
      this.authorizeOrigins.has(this.current) &&
      directProviderFor(target.hostname) === null
    ) {
      if (toAuthorize) this.authorizeOrigins.add(origin);
      else this.authKitOrigin = origin;
      return this.allow(target);
    }
    if (origin === this.authKitOrigin) return this.allow(target);
    return { kind: 'browser', handOff: this.handOff(target) };
  }

  /**
   * What to do with a page's request for a new window: an identity provider's
   * sign-in starts again in the browser, as a navigation to it would; anything
   * else on the web is a link (terms, privacy) for the browser to open; the
   * rest is refused.
   */
  windowOpen(url: string): AuthKitNavigation | { kind: 'link' } {
    const target = parsed(url);
    if (target === null || (target.protocol !== 'https:' && target.protocol !== 'http:'))
      return { kind: 'block' };
    if (directProviderFor(target.hostname) !== null)
      return { kind: 'browser', handOff: this.handOff(target) };
    return { kind: 'link' };
  }

  /** Whether `url` is on an address the Switch server answers on, as far as is known yet. */
  isServer(url: string): boolean {
    const target = parsed(url);
    return target !== null && this.serverOrigins.has(target.origin);
  }

  private allow(target: URL): AuthKitNavigation {
    this.current = target.origin;
    return { kind: 'allow' };
  }

  private handOff(target: URL): BrowserHandOff {
    return {
      provider: directProviderFor(target.hostname),
      loginHint: loginHintIn(target),
      host: target.hostname,
    };
  }
}
