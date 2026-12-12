import { get } from 'node:http';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const readSecrets = vi.hoisted(() => vi.fn());
const getSessionCookie = vi.hoisted(() => vi.fn());
const setSessionCookie = vi.hoisted(() => vi.fn(() => Promise.resolve()));
const logWarn = vi.hoisted(() => vi.fn());
const keepSeparateDashboard = vi.hoisted(() => vi.fn(async () => {}));

vi.mock('electron', () => ({
  BrowserWindow: vi.fn(),
  WebContentsView: vi.fn(),
  session: { fromPartition: vi.fn() },
  shell: { openExternal: vi.fn(async () => {}) },
}));
const getMainWindow = vi.hoisted(() => vi.fn());
vi.mock('@main/app/window', () => ({ getMainWindow }));
vi.mock('@main/app/deeplinks', () => ({ appReturnUrl: () => null, bringToFront: vi.fn() }));
vi.mock('@main/core/managed-switch-server/secrets', () => ({ readSecrets }));
vi.mock('@main/core/managed-switch-server/host/host-for-server', () => ({
  managedServerSecretsKey: (server: { sshHost: string | null }) =>
    server.sshHost
      ? `remote-switch-server:${server.sshHost}:secrets`
      : 'local-switch-server:secrets',
}));
const registerServerPageLinkHandlers = vi.hoisted(() => vi.fn());
const requestExternalLinkOpen = vi.hoisted(() => vi.fn());
vi.mock('@main/utils/externalLinks', () => ({
  registerServerPageLinkHandlers,
  requestExternalLinkOpen,
}));
vi.mock('./servers-store', () => ({ getSessionCookie, setSessionCookie }));
vi.mock('./server-address', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./server-address')>()),
  keepSeparateDashboard,
}));
const consoleIdentityHeaders = vi.hoisted(() =>
  vi.fn(async (): Promise<Record<string, string>> => ({}))
);
vi.mock('./console-identity', () => ({ consoleIdentityHeaders }));
const { forgetServerUserId, keepServerUserIdFrom } = vi.hoisted(() => ({
  forgetServerUserId: vi.fn(async () => {}),
  keepServerUserIdFrom: vi.fn(async () => {}),
}));
vi.mock('@main/core/telemetry/server-user-ids', () => ({
  forgetServerUserId,
  keepServerUserIdFrom,
}));
vi.mock('@main/lib/logger', () => ({ log: { warn: logWarn, error: vi.fn(), info: vi.fn() } }));

const {
  callbackHostHop,
  cancelOidcLogin,
  OIDC_BROWSER_LINGER_MS,
  OIDC_BROWSER_LOGIN_TIMEOUT_MS,
  oidcLogin,
  passwordLogin,
  reauthenticateManagedServer,
  refreshSession,
  SILENT_LOGIN_HOLD_MS,
  signup,
} = await import('./auth');
const { moveAuthKitView } = await import('./authkit-view');
const electron = await import('electron');
const { signInErrorMessage } = await import('@switch-console/chat-ui/model/sign-in-options');

const REMOTE = {
  id: 'srv-remote',
  name: 'Team server',
  url: 'http://localhost:41001',
  dashboardUrl: 'http://localhost:41000',
  managed: true,
  managementKind: 'remote',
  sshHost: 'vm-1',
} as never;
const EXTERNAL = {
  id: 'srv-external',
  name: 'Company server',
  url: 'https://switch-api.example.com',
  dashboardUrl: 'https://switch.example.com',
  managed: false,
  managementKind: null,
  sshHost: null,
} as never;

const fetchMock = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('reauthenticateManagedServer', () => {
  it('signs in with the stored admin password', async () => {
    readSecrets.mockResolvedValue({ gatewayAdminPassword: 'stored-pw' });
    fetchMock.mockResolvedValue({
      status: 200,
      ok: true,
      headers: { get: () => null, getSetCookie: () => ['switch_auth=fresh-jwt; Path=/; HttpOnly'] },
      json: async () => ({ id: 'u1' }),
    });
    getSessionCookie.mockResolvedValue('fresh-jwt');

    expect(await reauthenticateManagedServer(REMOTE)).toBe('fresh-jwt');

    expect(readSecrets).toHaveBeenCalledWith({ secretsKey: 'remote-switch-server:vm-1:secrets' });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://localhost:41001/gateway/auth/login');
    expect(JSON.parse(init.body as string)).toEqual({
      email: 'admin@switch.local',
      password: 'stored-pw',
    });
    expect(setSessionCookie).toHaveBeenCalledWith('srv-remote', 'fresh-jwt');
  });

  it('gives up, and makes up no password, when none is stored', async () => {
    readSecrets.mockResolvedValue(null);

    expect(await reauthenticateManagedServer(REMOTE)).toBeNull();

    expect(fetchMock).not.toHaveBeenCalled();
    expect(logWarn).toHaveBeenCalledWith(
      expect.stringContaining('no stored credentials'),
      expect.objectContaining({ server: 'srv-remote' })
    );
  });

  it('holds no credentials for a server someone else runs', async () => {
    expect(await reauthenticateManagedServer(EXTERNAL)).toBeNull();

    expect(readSecrets).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('falls back to the sign-in panel when the stored password is refused', async () => {
    readSecrets.mockResolvedValue({ gatewayAdminPassword: 'stale-pw' });
    fetchMock.mockResolvedValue({
      status: 401,
      ok: false,
      headers: { get: () => null, getSetCookie: () => [] },
      text: async () => '',
    });

    expect(await reauthenticateManagedServer(REMOTE)).toBeNull();
    expect(setSessionCookie).not.toHaveBeenCalled();
  });

  it('answers every call that finds the session gone with one sign-in', async () => {
    const server = { ...(REMOTE as object), id: 'srv-burst' } as never;
    readSecrets.mockResolvedValue({ gatewayAdminPassword: 'stored-pw' });
    fetchMock.mockResolvedValue({
      status: 200,
      ok: true,
      headers: { get: () => null, getSetCookie: () => ['switch_auth=fresh-jwt; Path=/; HttpOnly'] },
      json: async () => ({ id: 'u1' }),
    });
    getSessionCookie.mockResolvedValue('fresh-jwt');

    const minted = await Promise.all(
      [1, 2, 3, 4, 5].map(() => reauthenticateManagedServer(server))
    );

    expect(minted).toEqual(Array(5).fill('fresh-jwt'));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  // Each refused try is a failed password sign-in: retrying on every call
  // would get the server to pause the account's password sign-in.
  it('waits before trying the stored password again once it is refused', async () => {
    const server = { ...(REMOTE as object), id: 'srv-refused' } as never;
    readSecrets.mockResolvedValue({ gatewayAdminPassword: 'stale-pw' });
    fetchMock.mockResolvedValue({
      status: 429,
      ok: false,
      headers: { get: () => null, getSetCookie: () => [] },
      text: async () =>
        JSON.stringify({ detail: 'Password sign-in for this email address is paused.' }),
    });
    const now = vi.spyOn(Date, 'now').mockReturnValue(1_000_000);
    try {
      expect(await reauthenticateManagedServer(server)).toBeNull();
      expect(await reauthenticateManagedServer(server)).toBeNull();
      expect(fetchMock).toHaveBeenCalledTimes(1);

      now.mockReturnValue(1_000_000 + SILENT_LOGIN_HOLD_MS);
      expect(await reauthenticateManagedServer(server)).toBeNull();
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      now.mockRestore();
    }
  });
});

describe('silent re-login after a server that did not answer', () => {
  // A request that never reached the server counts toward no pause, so the
  // next call that finds the session gone tries again straight away.
  it('tries the stored password again on the next call', async () => {
    const server = { ...(REMOTE as object), id: 'srv-unreachable' } as never;
    readSecrets.mockResolvedValue({ gatewayAdminPassword: 'pw' });
    fetchMock.mockRejectedValue(new Error('connect ECONNREFUSED'));

    expect(await reauthenticateManagedServer(server)).toBeNull();
    expect(await reauthenticateManagedServer(server)).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe('refreshSession', () => {
  it('identifies the Console to a server it manages while renewing, and keeps the new session', async () => {
    consoleIdentityHeaders.mockResolvedValueOnce({
      'X-Switch-Console-Id': 'console-1',
      'X-Switch-Console-Name': 'alice@laptop',
    });
    getSessionCookie.mockResolvedValueOnce('old-jwt');
    fetchMock.mockResolvedValue({
      ok: true,
      headers: { get: () => null, getSetCookie: () => ['switch_auth=fresh-jwt; Path=/; HttpOnly'] },
    });

    expect(await refreshSession(REMOTE, 'old-jwt')).toBe('fresh-jwt');

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://localhost:41001/gateway/auth/refresh');
    expect(init.headers).toMatchObject({
      Cookie: 'switch_auth=old-jwt',
      'X-Switch-Console-Id': 'console-1',
      'X-Switch-Console-Name': 'alice@laptop',
    });
    expect(setSessionCookie).toHaveBeenCalledWith('srv-remote', 'fresh-jwt');
  });

  it('keeps the current session when renewal is refused', async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 401,
      headers: { get: () => null, getSetCookie: () => [] },
    });

    expect(await refreshSession(REMOTE, 'old-jwt')).toBeNull();
    expect(setSessionCookie).not.toHaveBeenCalled();
  });

  it('drops a renewal that finishes after the session was signed out', async () => {
    getSessionCookie.mockResolvedValueOnce(null);
    fetchMock.mockResolvedValue({
      ok: true,
      headers: { get: () => null, getSetCookie: () => ['switch_auth=fresh-jwt; Path=/; HttpOnly'] },
    });

    expect(await refreshSession(REMOTE, 'old-jwt')).toBeNull();
    expect(setSessionCookie).not.toHaveBeenCalled();
  });
});

const SIGNUP_SERVER = {
  id: 'srv-1',
  name: 'S',
  url: 'https://switch.example.com',
  managed: false,
} as never;

const USER = { id: 'u1', name: 'ada', email: 'ada@example.com', role: 'user', server: null };

function response(status: number, body: unknown, cookies: string[] = []): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: cookies.map((cookie) => ['Set-Cookie', cookie] as [string, string]),
  });
}

describe('passwordLogin', () => {
  it("says a paused sign-in in the server's words, not as a server problem", async () => {
    fetchMock.mockResolvedValueOnce({
      status: 429,
      ok: false,
      headers: { get: () => null, getSetCookie: () => [] },
      text: async () =>
        JSON.stringify({
          detail:
            'Password sign-in for this email address is paused after too many failed attempts. Try again in 15 minutes.',
        }),
    });

    const result = await passwordLogin(SIGNUP_SERVER, 'ada@example.com', 'wrong');

    expect(result).toEqual({
      success: false,
      error: {
        kind: 'paused',
        message:
          'Password sign-in for this email address is paused after too many failed attempts. Try again in 15 minutes.',
      },
    });
  });

  it('surfaces secure-storage failures after the server accepts the credentials', async () => {
    fetchMock.mockResolvedValueOnce(response(200, USER, ['switch_auth=SESSION']));
    setSessionCookie.mockRejectedValueOnce(new Error('Secure secret storage is unavailable.'));

    const result = await passwordLogin(SIGNUP_SERVER, 'ada@example.com', 'correct-horse');

    expect(result).toEqual({
      success: false,
      error: {
        kind: 'failed',
        message:
          'Login succeeded, but Switch Console could not save the session securely: Secure secret storage is unavailable. Check that the operating system keychain is available, then sign in again.',
      },
    });
  });
});

describe('signup', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it('creates the account and stores its session as a login does', async () => {
    fetchMock.mockResolvedValueOnce(
      response(201, { ...USER, machine: { status: 'starting', reason: null } }, [
        'switch_auth=SYNTHETIC-JWT; HttpOnly; Path=/',
      ])
    );

    const result = await signup(SIGNUP_SERVER, {
      email: 'ada@example.com',
      password: 'correct-horse',
    });

    expect(result).toEqual({
      success: true,
      data: { user: USER, machine: { status: 'starting', reason: null } },
    });
    expect(setSessionCookie).toHaveBeenCalledWith('srv-1', 'SYNTHETIC-JWT');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://switch.example.com/gateway/auth/signup');
    expect(JSON.parse(init?.body as string)).toEqual({
      email: 'ada@example.com',
      password: 'correct-horse',
    });
  });

  it('sends a display name when one is given', async () => {
    fetchMock.mockResolvedValueOnce(
      response(201, { ...USER, machine: { status: 'unavailable', reason: 'None free.' } }, [
        'switch_auth=SYNTHETIC-JWT',
      ])
    );

    const result = await signup(SIGNUP_SERVER, {
      email: 'ada@example.com',
      password: 'correct-horse',
      displayName: 'Ada',
    });

    expect(JSON.parse(fetchMock.mock.calls[0][1]?.body as string)).toMatchObject({
      display_name: 'Ada',
    });
    expect(result.success && result.data.machine).toEqual({
      status: 'unavailable',
      reason: 'None free.',
    });
  });

  it('reports an existing email with the server’s explanation', async () => {
    fetchMock.mockResolvedValueOnce(response(409, { detail: 'Email already registered' }));

    const result = await signup(SIGNUP_SERVER, {
      email: 'ada@example.com',
      password: 'correct-horse',
    });

    expect(result).toEqual({
      success: false,
      error: { kind: 'email_taken', message: 'Email already registered' },
    });
    expect(setSessionCookie).not.toHaveBeenCalled();
  });

  it('reports the server’s sign-up cap with its explanation and no HTTP prefix', async () => {
    fetchMock.mockResolvedValueOnce(
      response(429, {
        detail: 'Too many sign-ups on this server in the last hour. Try again later.',
      })
    );

    const result = await signup(SIGNUP_SERVER, {
      email: 'ada@example.com',
      password: 'correct-horse',
    });

    expect(result).toEqual({
      success: false,
      error: {
        kind: 'rate_limited',
        message: 'Too many sign-ups on this server in the last hour. Try again later.',
      },
    });
    expect(setSessionCookie).not.toHaveBeenCalled();
  });

  it('renders a validation refusal one sentence per field', async () => {
    fetchMock.mockResolvedValueOnce(
      response(422, {
        detail: [
          {
            type: 'string_too_short',
            loc: ['body', 'password'],
            msg: 'String should have at least 8 characters',
          },
          {
            type: 'value_error',
            loc: ['body', 'display_name'],
            msg: 'Value error, Too long.',
          },
        ],
      })
    );

    const result = await signup(SIGNUP_SERVER, { email: 'ada@example.com', password: 'short' });

    expect(result).toEqual({
      success: false,
      error: {
        kind: 'invalid',
        message: 'Password: String should have at least 8 characters. Display name: Too long.',
      },
    });
  });

  it('fails without a session cookie rather than reporting a sign-in', async () => {
    fetchMock.mockResolvedValueOnce(
      response(201, { ...USER, machine: { status: 'starting', reason: null } })
    );

    const result = await signup(SIGNUP_SERVER, {
      email: 'ada@example.com',
      password: 'correct-horse',
    });

    expect(result).toMatchObject({ success: false, error: { kind: 'failed' } });
    expect(setSessionCookie).not.toHaveBeenCalled();
  });
});

describe('the sign-in window', () => {
  it("says its requests to the server are Console's, and leaves the identity provider's alone", async () => {
    let addHeaders:
      | ((
          details: { url: string; requestHeaders: Record<string, string> },
          callback: (answer: { requestHeaders: Record<string, string> }) => void
        ) => void)
      | undefined;
    let closed: (() => void) | undefined;
    vi.mocked(electron.session.fromPartition).mockReturnValue({
      cookies: { get: vi.fn(async () => []) },
      webRequest: {
        onBeforeSendHeaders: vi.fn((listener) => {
          addHeaders = listener;
        }),
      },
    } as never);
    vi.mocked(electron.BrowserWindow).mockImplementation(function () {
      return {
        loadURL: vi.fn(async () => {}),
        webContents: { on: vi.fn() },
        on: (event: string, listener: () => void) => {
          if (event === 'closed') closed = listener;
        },
        isDestroyed: () => false,
        destroy: vi.fn(),
      } as never;
    });
    const result = oidcLogin(
      { id: 's1', name: 'Server', url: 'https://switch.example', dashboardUrl: null } as never,
      null,
      'window'
    );
    const sent = (url: string) => {
      let headers: Record<string, string> = {};
      addHeaders?.({ url, requestHeaders: { Accept: '*/*' } }, (answer) => {
        headers = answer.requestHeaders;
      });
      return headers;
    };

    expect(sent('https://switch.example/gateway/auth/oidc/callback?code=x')).toEqual({
      Accept: '*/*',
      'X-Switch-Client': 'console',
    });
    expect(sent('https://idp.example/authorize')).toEqual({ Accept: '*/*' });
    closed?.();
    await result;
  });

  it('reads only the server’s own session cookie, not one an identity provider sets', async () => {
    const listeners = new Map<string, ((...args: unknown[]) => void)[]>();
    let cookies: { value: string; domain?: string }[] = [];
    const getCookies = vi.fn(async () => cookies);
    vi.mocked(electron.session.fromPartition).mockReturnValue({
      cookies: { get: getCookies },
      webRequest: { onBeforeSendHeaders: vi.fn() },
    } as never);
    vi.mocked(electron.BrowserWindow).mockImplementation(function () {
      return {
        loadURL: vi.fn(async () => {}),
        webContents: {
          on: (event: string, listener: (...args: unknown[]) => void) => {
            listeners.set(event, [...(listeners.get(event) ?? []), listener]);
          },
        },
        on: vi.fn(),
        isDestroyed: () => false,
        destroy: vi.fn(),
      } as never;
    });
    const emit = (event: string) => (listeners.get(event) ?? []).forEach((listener) => listener());

    const result = oidcLogin(EXTERNAL, null, 'window');

    // A page on the identity provider sets a cookie of the same name on its own domain.
    cookies = [{ value: 'attacker-fixed-jwt', domain: 'evil-idp.example' }];
    emit('did-navigate');
    await Promise.resolve();
    expect(getCookies).toHaveBeenLastCalledWith({
      url: 'https://switch.example.com/gateway/auth/oidc/login',
      name: 'switch_auth',
    });
    expect(setSessionCookie).not.toHaveBeenCalled();

    // The server sets its own cookie on return.
    cookies = [
      { value: 'attacker-fixed-jwt', domain: 'evil-idp.example' },
      { value: 'server-jwt', domain: 'switch.example.com' },
    ];
    emit('did-navigate');
    expect(await result).toEqual({ success: true, data: true });
    expect(setSessionCookie).toHaveBeenCalledExactlyOnceWith('srv-external', 'server-jwt');
  });
});

describe('oidcLogin', () => {
  /** Opens the sign-in window, reports the page it loaded, and closes it. */
  async function loadedPage(server: unknown): Promise<string> {
    const loadURL = vi.fn(async () => {});
    let closed: (() => void) | undefined;
    vi.mocked(electron.session.fromPartition).mockReturnValue({
      cookies: { get: vi.fn(async () => []) },
      webRequest: { onBeforeSendHeaders: vi.fn() },
    } as never);
    vi.mocked(electron.BrowserWindow).mockImplementation(function () {
      return {
        loadURL,
        webContents: { on: vi.fn() },
        on: (event: string, listener: () => void) => {
          if (event === 'closed') closed = listener;
        },
        isDestroyed: () => false,
        destroy: vi.fn(),
      } as never;
    });
    const result = oidcLogin(server as never, null, 'window');
    closed?.();
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
    return (loadURL.mock.calls[0] as unknown as [string])[0];
  }

  it('starts on the dashboard’s host for a server that keeps one apart', async () => {
    // The identity provider of an older split server returns to the dashboard's
    // host, and the server keeps the sign-in state in a cookie on the host the
    // flow started on.
    expect(await loadedPage(EXTERNAL)).toBe('https://switch.example.com/gateway/auth/oidc/login');
  });

  it('forgets the id the last sign-in to the server was reported under', async () => {
    // Whoever signs in now may be someone else; their own id is read after.
    await loadedPage(EXTERNAL);
    expect(forgetServerUserId).toHaveBeenCalledWith('srv-external');
  });

  it('starts on the server’s own address otherwise', async () => {
    expect(
      await loadedPage({
        id: 'srv-one',
        name: 'One address',
        url: 'https://switch.example.org',
        dashboardUrl: null,
        managed: false,
      })
    ).toBe('https://switch.example.org/gateway/auth/oidc/login');
  });
});

describe('callbackHostHop', () => {
  const start = 'https://switch-api.example.com/gateway/auth/oidc/login';
  const idp = (redirectUri: string) =>
    `https://idp.example/authorize?${new URLSearchParams({ redirect_uri: redirectUri, state: 's' })}`;

  it('names the host the provider will return to, when it is another', () => {
    expect(
      callbackHostHop(start, idp('https://switch-gateway.example.com/gateway/auth/oidc/callback'))
    ).toBe('https://switch-gateway.example.com');
  });

  it.each([
    ['the host it started on', idp('https://switch-api.example.com/gateway/auth/oidc/callback')],
    ['the same host on another port', idp('https://switch-api.example.com:8443/cb')],
    ['no return address', 'https://idp.example/authorize?state=s'],
    ['a return address that is not a web address', idp('javascript:alert(1)')],
    ['a return address that does not parse', idp('not a url')],
    // A proxy with a sign-in of its own in front of the dashboard.
    ['a callback that is not Switch’s', idp('https://auth.example.com/oauth2/callback')],
    [
      'a callback with an arbitrary path prefix',
      idp('https://switch-gateway.example.com/sub/auth/oidc/callback'),
    ],
    ['a foreign domain', idp('https://attacker.com/gateway/auth/oidc/callback')],
    [
      'a foreign domain with a prefixed callback path',
      idp('https://attacker.com/sub/auth/oidc/callback'),
    ],
  ])('leaves a sign-in alone that returns to %s', (_case, redirect) => {
    expect(callbackHostHop(start, redirect)).toBeNull();
  });

  it('refuses a callback host on a shared tunnel or public suffix domain', () => {
    expect(
      callbackHostHop(
        'https://acme.ngrok.app/gateway/auth/oidc/login',
        idp('https://evil.ngrok.app/gateway/auth/oidc/callback')
      )
    ).toBeNull();
  });
});

describe('oidcLogin following an older server to its callback host', () => {
  const ONE_ADDRESS = {
    id: 'srv-old',
    name: 'Older server',
    url: 'https://switch-api.example.com',
    dashboardUrl: null,
    managed: false,
  } as never;
  const CALLBACK = 'https://switch-gateway.example.com/gateway/auth/oidc/callback';
  const idp = (redirectUri: string) =>
    `https://idp.example/authorize?${new URLSearchParams({ redirect_uri: redirectUri, state: 's' })}`;

  /** Opens the sign-in window with handles on what it would see and do. */
  function signInWindow(firstLoad: Promise<void> = Promise.resolve()) {
    const listeners = new Map<string, ((...args: unknown[]) => void)[]>();
    const loadURL = vi.fn(async (_url: string) => {});
    loadURL.mockImplementationOnce(() => firstLoad);
    let cookie: string | null = null;
    const destroy = vi.fn();
    const webContents = {
      on: (event: string, listener: (...args: unknown[]) => void) => {
        listeners.set(event, [...(listeners.get(event) ?? []), listener]);
      },
    };
    const getCookies = vi.fn(async () => (cookie === null ? [] : [{ value: cookie }]));
    vi.mocked(electron.session.fromPartition).mockReturnValue({
      cookies: { get: getCookies },
      webRequest: { onBeforeSendHeaders: vi.fn() },
    } as never);
    vi.mocked(electron.BrowserWindow).mockImplementation(function () {
      return { loadURL, webContents, on: vi.fn(), isDestroyed: () => false, destroy } as never;
    });
    const emit = (event: string, ...args: unknown[]) =>
      (listeners.get(event) ?? []).forEach((listener) => listener(...args));
    return {
      loadURL,
      getCookies,
      destroy,
      webContents,
      /** A server-side redirect of the window's main frame, or of a subframe. */
      redirect(url: string, isMainFrame = true) {
        const preventDefault = vi.fn();
        emit('will-redirect', { url, isMainFrame, preventDefault });
        return preventDefault;
      },
      /** The server sets the session cookie, and the window lands. */
      signedIn() {
        cookie = 'jwt';
        emit('did-navigate');
      },
    };
  }

  it('restarts on the host the provider returns to, and keeps it as the dashboard', async () => {
    const win = signInWindow();
    const result = oidcLogin(ONE_ADDRESS, null, 'window');

    expect(win.redirect(idp(CALLBACK))).toHaveBeenCalledOnce();
    expect(win.loadURL.mock.calls.map(([url]) => url)).toEqual([
      'https://switch-api.example.com/gateway/auth/oidc/login',
      'https://switch-gateway.example.com/gateway/auth/oidc/login',
    ]);

    win.signedIn();
    expect(await result).toEqual({ success: true, data: true });
    expect(win.getCookies).toHaveBeenLastCalledWith({
      url: 'https://switch-gateway.example.com',
      name: 'switch_auth',
    });
    expect(keepSeparateDashboard).toHaveBeenCalledExactlyOnceWith(
      ONE_ADDRESS,
      'https://switch-gateway.example.com'
    );
  });

  it('carries the sign-in option to the host it restarts on', async () => {
    const win = signInWindow();
    const result = oidcLogin(ONE_ADDRESS, 'google', 'window');

    win.redirect(idp(CALLBACK));
    expect(win.loadURL.mock.calls.map(([url]) => url)).toEqual([
      'https://switch-api.example.com/gateway/auth/oidc/login?provider=google',
      'https://switch-gateway.example.com/gateway/auth/oidc/login?provider=google',
    ]);

    win.signedIn();
    expect(await result).toMatchObject({ success: true });
  });

  it('leaves a sign-in alone that returns to the host it started on', async () => {
    const win = signInWindow();
    const result = oidcLogin(ONE_ADDRESS, null, 'window');

    expect(
      win.redirect(idp('https://switch-api.example.com/gateway/auth/oidc/callback'))
    ).not.toHaveBeenCalled();

    win.signedIn();
    expect(await result).toMatchObject({ success: true });
    expect(win.loadURL).toHaveBeenCalledOnce();
    expect(keepSeparateDashboard).not.toHaveBeenCalled();
  });

  it('asks only the first redirect that leaves the starting host', async () => {
    const win = signInWindow();
    const result = oidcLogin(ONE_ADDRESS, null, 'window');

    // The same host again (an upgrade to HTTPS, say) is not the decision.
    expect(
      win.redirect('https://switch-api.example.com/gateway/auth/oidc/login?again=1')
    ).not.toHaveBeenCalled();
    // A subframe is not the sign-in.
    expect(win.redirect(idp(CALLBACK), false)).not.toHaveBeenCalled();
    expect(win.redirect(idp(CALLBACK))).toHaveBeenCalledOnce();
    // From here on the provider's pages cannot send it anywhere else.
    expect(win.redirect(idp('https://elsewhere.example.net/cb'))).not.toHaveBeenCalled();

    win.signedIn();
    await result;
    expect(win.loadURL).toHaveBeenCalledTimes(2);
  });

  it('does not take the first load, cancelled by the hop, for a failure', async () => {
    let cancel!: (cause: Error) => void;
    const win = signInWindow(new Promise((_resolve, reject) => (cancel = reject)));
    const result = oidcLogin(ONE_ADDRESS, null, 'window');

    win.redirect(idp(CALLBACK));
    cancel(new Error('ERR_ABORTED (-3)'));
    await Promise.resolve();
    win.signedIn();

    expect(await result).toMatchObject({ success: true });
  });

  it('keeps the server’s pages from opening windows or leaving the web', async () => {
    const win = signInWindow();
    const result = oidcLogin(ONE_ADDRESS, null, 'window');

    expect(registerServerPageLinkHandlers).toHaveBeenCalledExactlyOnceWith(win.webContents);

    win.signedIn();
    await result;
  });

  it('says at once when the session cannot be kept, rather than timing out', async () => {
    vi.useFakeTimers();
    try {
      setSessionCookie.mockRejectedValueOnce(
        new Error('Secure secret storage is unavailable on this system.')
      );
      const win = signInWindow();
      const result = oidcLogin(ONE_ADDRESS, null, 'window');

      win.signedIn();

      // No timer is advanced: the answer cannot be the sign-in timing out.
      expect(await result).toEqual({
        success: false,
        error: {
          kind: 'failed',
          message:
            'Sign-in succeeded, but Switch Console could not save the session securely: Secure secret storage is unavailable on this system. Check that the operating system keychain is available, then sign in again.',
        },
      });
      expect(win.destroy).toHaveBeenCalledOnce();
    } finally {
      vi.useRealTimers();
    }
  });

  it('is signed in even when the host cannot be kept', async () => {
    keepSeparateDashboard.mockRejectedValueOnce(new Error('database is locked'));
    const win = signInWindow();
    const result = oidcLogin(ONE_ADDRESS, null, 'window');

    win.redirect(idp(CALLBACK));
    win.signedIn();

    expect(await result).toMatchObject({ success: true });
    expect(logWarn).toHaveBeenCalledWith(
      'switch-servers: could not keep the host the sign-in returned to',
      expect.objectContaining({ error: 'Error: database is locked' })
    );
  });
});

describe('oidcLogin in the system browser', () => {
  /** Starts the sign-in, reports the page the browser was sent to, and cancels it. */
  async function openedPage(server: { id: string }): Promise<URL> {
    const result = oidcLogin(server as never, 'google', 'browser');
    await vi.waitFor(() => expect(electron.shell.openExternal).toHaveBeenCalledOnce());
    cancelOidcLogin(server.id);
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
    return new URL(vi.mocked(electron.shell.openExternal).mock.calls[0]![0]);
  }

  it('starts on the dashboard’s host for a server that keeps one apart', async () => {
    const page = await openedPage(EXTERNAL);
    expect(`${page.origin}${page.pathname}`).toBe(
      'https://switch.example.com/gateway/auth/oidc/login'
    );
    expect(page.searchParams.get('provider')).toBe('google');
    expect(page.searchParams.get('return_to')).toMatch(
      /^http:\/\/127\.0\.0\.1:\d+\/switch-sign-in$/
    );
  });

  it('starts on the server’s own address otherwise', async () => {
    // A current server answers a sign-in on its own address itself.
    fetchMock.mockResolvedValueOnce(
      new Response(null, { status: 302, headers: { location: 'https://idp.example/authorize' } })
    );
    const page = await openedPage({
      id: 'srv-one',
      name: 'One address',
      url: 'https://switch.example.org',
      dashboardUrl: null,
      managed: false,
    } as never);
    expect(`${page.origin}${page.pathname}`).toBe(
      'https://switch.example.org/gateway/auth/oidc/login'
    );
    expect(keepSeparateDashboard).not.toHaveBeenCalled();
  });

  it('follows an older server to the host its sign-in returns to, and keeps it', async () => {
    const OLDER = {
      id: 'srv-older',
      name: 'Older',
      url: 'https://switch-api.example.com',
      dashboardUrl: null,
      managed: false,
    };
    const toProvider = `https://idp.example/authorize?${new URLSearchParams({
      redirect_uri: 'https://switch-gateway.example.com/gateway/auth/oidc/callback',
    })}`;
    fetchMock.mockImplementation(async (url: string) =>
      url.endsWith('/gateway/auth/oidc/login')
        ? new Response(null, { status: 302, headers: { location: toProvider } })
        : new Response('{}', { status: 200, headers: { 'set-cookie': 'switch_auth=jwt; Path=/' } })
    );

    const result = oidcLogin(OLDER as never, null, 'browser');
    await vi.waitFor(() => expect(electron.shell.openExternal).toHaveBeenCalledOnce());
    const page = new URL(vi.mocked(electron.shell.openExternal).mock.calls[0]![0]);
    expect(`${page.origin}${page.pathname}`).toBe(
      'https://switch-gateway.example.com/gateway/auth/oidc/login'
    );

    // The browser comes back to this computer with a code, as the server sends it.
    const back = new URL(page.searchParams.get('return_to')!);
    back.search = new URLSearchParams({
      code: 'c',
      state: page.searchParams.get('state')!,
    }).toString();
    await new Promise<void>((resolve, reject) =>
      get(back, (res) => res.resume().on('end', resolve)).on('error', reject)
    );

    expect(await result).toEqual({ success: true, data: true });
    expect(fetchMock).toHaveBeenCalledWith(
      'https://switch-api.example.com/gateway/auth/oidc/exchange',
      expect.anything()
    );
    expect(keepSeparateDashboard).toHaveBeenCalledExactlyOnceWith(
      OLDER,
      'https://switch-gateway.example.com'
    );
  });

  /** Starts a sign-in and answers where the browser was sent. */
  async function started(server: { id: string }) {
    const result = oidcLogin(server as never, null, 'browser');
    await vi.waitFor(() => expect(electron.shell.openExternal).toHaveBeenCalledOnce());
    const page = new URL(vi.mocked(electron.shell.openExternal).mock.calls[0]![0]);
    return {
      result,
      state: page.searchParams.get('state')!,
      returnTo: page.searchParams.get('return_to')!,
    };
  }

  /** The browser coming back to the listener with `query`. */
  async function comeBack(
    returnTo: string,
    query: Record<string, string>
  ): Promise<{ status: number; body: string }> {
    const back = new URL(returnTo);
    back.search = new URLSearchParams(query).toString();
    return new Promise((resolve, reject) =>
      get(back, (res) => {
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (chunk: string) => (body += chunk));
        res.on('end', () => resolve({ status: res.statusCode ?? 0, body }));
      }).on('error', reject)
    );
  }

  it('stops waiting when the server sends a sign-in back that did not finish, and says why', async () => {
    const { result, state, returnTo } = await started(EXTERNAL);
    const page = await comeBack(returnTo, { error: 'account_conflict', state });

    const message = signInErrorMessage('account_conflict');
    expect(await result).toEqual({ success: false, error: { kind: 'failed', message } });
    expect(page.status).toBe(400);
    expect(page.body).toContain('linked to this sign-in yet');
    expect(page.body).toContain('Go back to Switch Console to try again.');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('takes a sign-in cancelled at the identity provider as cancelled', async () => {
    const { result, state, returnTo } = await started(EXTERNAL);
    await comeBack(returnTo, { error: 'cancelled', state });
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
  });

  it('keeps waiting through an answer that is not its own', async () => {
    const { result, state, returnTo } = await started(EXTERNAL);
    expect((await comeBack(returnTo, { error: 'refused', state: 'someone-else' })).status).toBe(
      400
    );
    expect((await comeBack(returnTo, { error: '<b>', state })).status).toBe(400);
    let done = false;
    void result.then(() => (done = true));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(done).toBe(false);
    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
  });

  it('tells a browser that comes back after it was cancelled to start again, and trades nothing', async () => {
    const { result, state, returnTo } = await started(EXTERNAL);
    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });

    const late = await comeBack(returnTo, { code: 'c', state });
    expect(late.status).toBe(410);
    expect(late.body).toContain('no longer waiting for this sign-in');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('keeps no session for a sign-in cancelled while its code was being traded, and ends it on the server', async () => {
    let answerExchange!: (response: Response) => void;
    fetchMock.mockImplementation(async (url: string) =>
      url.endsWith('/auth/oidc/exchange')
        ? new Promise<Response>((resolve) => (answerExchange = resolve))
        : new Response('{"ok":true}', { status: 200 })
    );
    const { result, state, returnTo } = await started(EXTERNAL);
    const page = comeBack(returnTo, { code: 'c', state });
    await vi.waitFor(() => expect(answerExchange).toBeDefined());

    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
    answerExchange(
      new Response('{"user_id":"u-1"}', {
        status: 200,
        headers: { 'set-cookie': 'switch_auth=late-jwt; Path=/' },
      })
    );

    const late = await page;
    expect(late.status).toBe(410);
    expect(late.body).toContain('no longer waiting for this sign-in');
    expect(setSessionCookie).not.toHaveBeenCalled();
    expect(keepServerUserIdFrom).not.toHaveBeenCalled();
    const [logoutUrl, logout] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(logoutUrl).toBe('https://switch-api.example.com/gateway/auth/logout');
    expect(logout.method).toBe('POST');
    expect((logout.headers as Record<string, string>).Cookie).toBe('switch_auth=late-jwt');
  });

  it('finishes a sign-in whose session is already being kept when it is cancelled', async () => {
    let saved!: () => void;
    setSessionCookie.mockImplementationOnce(
      () => new Promise<void>((resolve) => (saved = resolve))
    );
    fetchMock.mockResolvedValue(
      new Response('{}', { status: 200, headers: { 'set-cookie': 'switch_auth=jwt; Path=/' } })
    );
    const { result, state, returnTo } = await started(EXTERNAL);
    const page = comeBack(returnTo, { code: 'c', state });
    await vi.waitFor(() => expect(saved).toBeDefined());

    cancelOidcLogin('srv-external');
    saved();

    expect(await result).toEqual({ success: true, data: true });
    expect((await page).status).toBe(200);
    expect(setSessionCookie).toHaveBeenCalledExactlyOnceWith('srv-external', 'jwt');
  });

  it('waits long enough for a new account’s sign-up, then gives up and says so', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      const { result, state, returnTo } = await started(EXTERNAL);
      let done = false;
      void result.then(() => (done = true));
      await vi.advanceTimersByTimeAsync(20 * 60_000);
      expect(done).toBe(false);

      await vi.advanceTimersByTimeAsync(OIDC_BROWSER_LOGIN_TIMEOUT_MS - 20 * 60_000);
      expect(await result).toMatchObject({
        success: false,
        error: { kind: 'failed', message: expect.stringMatching(/after an hour/) },
      });
      const late = await comeBack(returnTo, { code: 'c', state });
      expect(late.body).toContain('stopped waiting for this sign-in after an hour');

      // Then the listener goes.
      await vi.advanceTimersByTimeAsync(OIDC_BROWSER_LINGER_MS);
      await expect(comeBack(returnTo, { code: 'c', state })).rejects.toThrow();
    } finally {
      vi.useRealTimers();
    }
  });

  it('starts on the server’s own address when it cannot ask where sign-in returns', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));
    const page = await openedPage({
      id: 'srv-down',
      name: 'Unreachable for a moment',
      url: 'https://switch.example.net',
      dashboardUrl: null,
      managed: false,
    } as never);
    expect(page.origin).toBe('https://switch.example.net');
    expect(logWarn).toHaveBeenCalledWith(
      'switch-servers: could not ask where the server’s sign-in returns to',
      expect.objectContaining({ server: 'srv-down' })
    );
  });
});

describe('oidcLogin on AuthKit’s page in the app’s window', () => {
  const AUTHORIZE = 'https://api.workos.example/user_management/authorize?client_id=c';
  const AUTHKIT = 'https://auth.example.org/?client_id=c';
  const signedInResponse = () =>
    new Response('{}', { status: 200, headers: { 'set-cookie': 'switch_auth=jwt; Path=/' } });

  const BOUNDS = { x: 100, y: 200, width: 400, height: 580 };
  const movedToBrowser = vi.fn();
  /** AuthKit's page, asked for at `BOUNDS`. */
  const IN_VIEW = { authKitView: BOUNDS, movedToBrowser };

  /** The sign-in page in the app's window, with handles on what it would see and do. */
  function authKitWindow() {
    const listeners = new Map<string, ((...args: unknown[]) => void)[]>();
    let openHandler: ((details: { url: string }) => { action: string }) | undefined;
    let destroyed = false;
    const loadURL = vi.fn(async (_url: string) => {});
    const destroy = vi.fn(() => {
      destroyed = true;
    });
    const webContents = {
      on: (event: string, listener: (...args: unknown[]) => void) => {
        listeners.set(event, [...(listeners.get(event) ?? []), listener]);
      },
      setWindowOpenHandler: (handler: typeof openHandler) => {
        openHandler = handler;
      },
      loadURL,
      isDestroyed: () => destroyed,
      close: destroy,
      focus: vi.fn(),
    };
    let addHeaders:
      | ((
          details: { url: string; requestHeaders: Record<string, string> },
          callback: (answer: { requestHeaders: Record<string, string> }) => void
        ) => void)
      | undefined;
    vi.mocked(electron.session.fromPartition).mockReturnValue({
      on: vi.fn(),
      webRequest: {
        onBeforeSendHeaders: vi.fn((listener) => {
          addHeaders = listener;
        }),
      },
    } as never);
    const setBounds = vi.fn();
    const view = { webContents, setBounds, setBorderRadius: vi.fn() };
    vi.mocked(electron.WebContentsView).mockImplementation(function () {
      return view as never;
    });
    // The app's own window, whose page the sign-in page is shown over.
    const hostListeners = new Map<string, () => void>();
    const addChildView = vi.fn();
    const removeChildView = vi.fn();
    getMainWindow.mockReturnValue({
      isDestroyed: () => false,
      contentView: { addChildView, removeChildView },
      webContents: {
        getZoomFactor: () => 1.5,
        on: (event: string, listener: () => void) => hostListeners.set(event, listener),
        off: (event: string) => hostListeners.delete(event),
      },
    });
    const emit = (event: string, details: Record<string, unknown>, ...args: unknown[]) => {
      const preventDefault = vi.fn();
      (listeners.get(event) ?? []).forEach((listener) =>
        listener({ ...details, preventDefault }, ...args)
      );
      return preventDefault;
    };
    return {
      loadURL,
      destroy,
      webContents,
      view,
      setBounds,
      addChildView,
      removeChildView,
      /** The page the window was opened on. */
      async started(): Promise<URL> {
        await vi.waitFor(() => expect(loadURL).toHaveBeenCalledOnce());
        return new URL(loadURL.mock.calls[0]![0]);
      },
      redirect: (url: string) => emit('will-redirect', { url, isMainFrame: true }),
      navigate: (url: string) => emit('will-navigate', { url, isMainFrame: true }),
      redirectPositional: (url: string, isMainFrame = true) =>
        emit('will-redirect', {}, url, false, isMainFrame),
      navigatePositional: (url: string) => emit('will-navigate', {}, url, false, true),
      windowOpen: (url: string) => openHandler?.({ url }),
      /** The headers the window's request to `url` goes with. */
      sent(url: string): Record<string, string> {
        let headers: Record<string, string> = {};
        addHeaders?.({ url, requestHeaders: { Accept: '*/*' } }, (answer) => {
          headers = answer.requestHeaders;
        });
        return headers;
      },
      /** The app's own page reloads, taking with it the form that asked for the sign-in page. */
      close: () => hostListeners.get('did-navigate')?.(),
    };
  }

  /** A browser, or the window, coming back to the listener with `query`. */
  async function comeBack(returnTo: string, query: Record<string, string>): Promise<number> {
    const back = new URL(returnTo);
    back.search = new URLSearchParams(query).toString();
    return new Promise((resolve, reject) =>
      get(back, (res) => res.resume().on('end', () => resolve(res.statusCode ?? 0))).on(
        'error',
        reject
      )
    );
  }

  /** Where the system browser was sent, once it was. */
  async function browserPage(): Promise<URL> {
    await vi.waitFor(() => expect(electron.shell.openExternal).toHaveBeenCalledOnce());
    return new URL(vi.mocked(electron.shell.openExternal).mock.calls[0]![0]);
  }

  it('shows AuthKit’s sign-in on the app’s page, and is signed in when it hands back', async () => {
    fetchMock.mockResolvedValue(signedInResponse());
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    const start = await win.started();

    expect(`${start.origin}${start.pathname}`).toBe(
      'https://switch.example.com/gateway/auth/oidc/login'
    );
    expect(start.searchParams.get('provider')).toBeNull();
    const returnTo = start.searchParams.get('return_to')!;
    expect(returnTo).toMatch(/^http:\/\/127\.0\.0\.1:\d+\/switch-sign-in$/);
    expect(registerServerPageLinkHandlers).toHaveBeenCalledExactlyOnceWith(win.webContents);

    expect(win.redirect(AUTHORIZE)).not.toHaveBeenCalled();
    expect(win.redirect(AUTHKIT)).not.toHaveBeenCalled();
    expect(win.navigate('https://auth.example.org/email-verification')).not.toHaveBeenCalled();
    expect(
      win.redirect('https://switch.example.com/gateway/auth/oidc/callback?code=x')
    ).not.toHaveBeenCalled();
    const back = `${returnTo}?code=c&state=${start.searchParams.get('state')}`;
    expect(win.redirect(back)).not.toHaveBeenCalled();
    expect(await comeBack(returnTo, { code: 'c', state: start.searchParams.get('state')! })).toBe(
      200
    );

    expect(await result).toEqual({ success: true, data: true });
    expect(setSessionCookie).toHaveBeenCalledExactlyOnceWith('srv-external', 'jwt');
    await vi.waitFor(() => expect(win.destroy).toHaveBeenCalledOnce());
    expect(electron.shell.openExternal).not.toHaveBeenCalled();
  });

  it.each([
    ['https://accounts.google.com/o/oauth2/v2/auth?client_id=x', 'GoogleOAuth'],
    ['https://github.com/login/oauth/authorize?client_id=x', 'GitHubOAuth'],
    ['https://login.microsoftonline.com/common/oauth2/v2.0/authorize', 'MicrosoftOAuth'],
  ])(
    'does not load %s, and signs in afresh in the browser straight to %s',
    async (url, provider) => {
      fetchMock.mockResolvedValue(signedInResponse());
      const win = authKitWindow();
      const result = oidcLogin(EXTERNAL, null, IN_VIEW);
      const start = await win.started();
      win.redirect(AUTHORIZE);
      win.redirect(AUTHKIT);

      expect(win.redirect(url)).toHaveBeenCalledOnce();

      const page = await browserPage();
      expect(`${page.origin}${page.pathname}`).toBe(
        'https://switch.example.com/gateway/auth/oidc/login'
      );
      expect(page.searchParams.get('authkit_provider')).toBe(provider);
      expect(page.searchParams.get('login_hint')).toBeNull();
      // A sign-in of its own, not the window's carried on.
      expect(page.searchParams.get('state')).not.toBe(start.searchParams.get('state'));
      expect(page.searchParams.get('return_to')).not.toBe(start.searchParams.get('return_to'));
      await vi.waitFor(() => expect(win.destroy).toHaveBeenCalledOnce());
      expect(movedToBrowser).toHaveBeenCalledOnce();

      await comeBack(page.searchParams.get('return_to')!, {
        code: 'c',
        state: page.searchParams.get('state')!,
      });
      expect(await result).toEqual({ success: true, data: true });
    }
  );

  it('sends an organization’s own sign-in to the browser on AuthKit’s page, from the address typed', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    win.redirect(AUTHORIZE);
    win.redirect(AUTHKIT);

    expect(
      win.redirect('https://sso.customer.example/login?login_hint=ada%40customer.example')
    ).toHaveBeenCalledOnce();

    const page = await browserPage();
    expect(page.searchParams.get('authkit_provider')).toBeNull();
    expect(page.searchParams.get('login_hint')).toBe('ada@customer.example');
    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
  });

  it('starts AuthKit’s page plainly in the browser when no address was passed on', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    win.redirect(AUTHORIZE);
    win.redirect(AUTHKIT);
    win.navigate('https://sso.customer.example/login');

    const page = await browserPage();
    expect(page.searchParams.get('authkit_provider')).toBeNull();
    expect(page.searchParams.get('login_hint')).toBeNull();
    cancelOidcLogin('srv-external');
    await result;
  });

  it('takes a provider a page opens in a new window to the browser, and links to the browser as links', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    win.redirect(AUTHORIZE);
    win.redirect(AUTHKIT);

    expect(win.windowOpen('https://workos.example/legal/terms')).toEqual({ action: 'deny' });
    expect(requestExternalLinkOpen).toHaveBeenCalledExactlyOnceWith(
      'https://workos.example/legal/terms'
    );
    expect(electron.shell.openExternal).not.toHaveBeenCalled();

    expect(win.windowOpen('https://github.com/login/oauth/authorize')).toEqual({
      action: 'deny',
    });
    expect((await browserPage()).searchParams.get('authkit_provider')).toBe('GitHubOAuth');
    cancelOidcLogin('srv-external');
    await result;
  });

  it('starts the browser once, however many ways the page tries to leave', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    win.redirect(AUTHORIZE);
    win.redirect(AUTHKIT);
    win.redirect('https://accounts.google.com/o/oauth2/auth');
    expect(win.navigate('https://github.com/login')).toHaveBeenCalledOnce();

    expect((await browserPage()).searchParams.get('authkit_provider')).toBe('GoogleOAuth');
    cancelOidcLogin('srv-external');
    await result;
    expect(electron.shell.openExternal).toHaveBeenCalledOnce();
  });

  it('refuses a page that is not on the web, and starts nothing', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();

    expect(win.navigate('switchdash://open')).toHaveBeenCalledOnce();
    win.close();

    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
    expect(electron.shell.openExternal).not.toHaveBeenCalled();
  });

  it('enforces navigation policy when Electron passes URL and frame status as positional arguments', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();

    expect(win.redirectPositional(AUTHORIZE)).not.toHaveBeenCalled();
    expect(win.redirectPositional(AUTHKIT)).not.toHaveBeenCalled();
    expect(
      win.navigatePositional('https://auth.example.org/email-verification')
    ).not.toHaveBeenCalled();
    expect(
      win.redirectPositional('https://evil-phishing-site.example.com/login', false)
    ).not.toHaveBeenCalled();
    expect(electron.shell.openExternal).not.toHaveBeenCalled();

    expect(
      win.redirectPositional('https://evil-phishing-site.example.com/login', true)
    ).toHaveBeenCalledOnce();

    const page = await browserPage();
    expect(page.searchParams.get('authkit_provider')).toBeNull();
    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
  });

  it("says its requests to the server are Console's, and leaves WorkOS's alone", async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();

    expect(win.sent('https://switch.example.com/gateway/auth/oidc/callback?code=x')).toEqual({
      Accept: '*/*',
      'X-Switch-Client': 'console',
    });
    expect(win.sent('https://switch-api.example.com/gateway/auth/oidc/login')).toEqual({
      Accept: '*/*',
      'X-Switch-Client': 'console',
    });
    expect(win.sent(AUTHORIZE)).toEqual({ Accept: '*/*' });
    expect(win.sent(AUTHKIT)).toEqual({ Accept: '*/*' });
    win.close();
    await result;
  });

  it('takes the app’s page reloading for the sign-in cancelled, and puts the sign-in page away', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    win.close();
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
    expect(electron.shell.openExternal).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(win.removeChildView).toHaveBeenCalledExactlyOnceWith(win.view));
    expect(win.destroy).toHaveBeenCalledOnce();
  });

  it('puts the page where the app’s page keeps room for it, in the window’s own pixels, and moves it', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();

    // The app's page is zoomed to 150%.
    expect(win.addChildView).toHaveBeenCalledExactlyOnceWith(win.view);
    expect(win.setBounds).toHaveBeenLastCalledWith({ x: 150, y: 300, width: 600, height: 870 });
    moveAuthKitView('srv-external', { x: 100, y: 120, width: 400, height: 580 });
    expect(win.setBounds).toHaveBeenLastCalledWith({ x: 150, y: 180, width: 600, height: 870 });

    cancelOidcLogin('srv-external');
    await result;
    await vi.waitFor(() => expect(win.removeChildView).toHaveBeenCalledOnce());
    // Nothing left to move once it is put away.
    moveAuthKitView('srv-external', { x: 0, y: 0, width: 1, height: 1 });
    expect(win.setBounds).toHaveBeenCalledTimes(2);
  });

  it('puts the sign-in page away when the sign-in is cancelled from Console', async () => {
    const win = authKitWindow();
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
    await vi.waitFor(() => expect(win.destroy).toHaveBeenCalledOnce());
  });

  it('says so when the sign-in page cannot be opened', async () => {
    const win = authKitWindow();
    win.loadURL.mockRejectedValueOnce(
      Object.assign(new Error('ERR_NAME_NOT_RESOLVED (-105)'), { code: 'ERR_NAME_NOT_RESOLVED' })
    );
    expect(await oidcLogin(EXTERNAL, null, IN_VIEW)).toEqual({
      success: false,
      error: {
        kind: 'failed',
        message: 'Could not open the sign-in page: ERR_NAME_NOT_RESOLVED (-105)',
      },
    });
  });

  it('does not take a load the page cancelled for a failure', async () => {
    const win = authKitWindow();
    win.loadURL.mockRejectedValueOnce(
      Object.assign(new Error('ERR_ABORTED (-3)'), { code: 'ERR_ABORTED' })
    );
    const result = oidcLogin(EXTERNAL, null, IN_VIEW);
    await win.started();
    let done = false;
    void result.then(() => (done = true));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(done).toBe(false);
    cancelOidcLogin('srv-external');
    expect(await result).toMatchObject({ success: false, error: { kind: 'cancelled' } });
  });
});
