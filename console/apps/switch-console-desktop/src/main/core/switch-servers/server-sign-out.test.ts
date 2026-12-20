import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const getSessionCookie = vi.hoisted(() => vi.fn());
const managedServerHostBlocked = vi.hoisted(() => vi.fn((): unknown => null));
const managedServerStoppedPhase = vi.hoisted(() => vi.fn((): unknown => null));
const warn = vi.hoisted(() => vi.fn());
const openExternal = vi.hoisted(() => vi.fn(async (_url: string) => {}));

vi.mock('electron', () => ({ shell: { openExternal } }));
vi.mock('./servers-store', () => ({ getSessionCookie }));
vi.mock('./console-identity', () => ({ consoleIdentityHeaders: async () => ({}) }));
vi.mock('@main/core/managed-switch-server/managed-server-status', () => ({
  managedServerHostBlocked,
  managedServerStoppedPhase,
}));
vi.mock('@main/lib/logger', () => ({ log: { warn, info: vi.fn(), error: vi.fn() } }));

const { signOutOnServer } = await import('./server-sign-out');

const server = {
  id: 'srv',
  name: 'S',
  url: 'https://switch.example.com',
  managed: false,
  managementKind: null,
  sshHost: null,
} as unknown as Parameters<typeof signOutOnServer>[0];

const fetchMock = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal('fetch', fetchMock);
  managedServerHostBlocked.mockReturnValue(null);
  managedServerStoppedPhase.mockReturnValue(null);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('signing out on the server', () => {
  it('posts the gateway logout with the session cookie Console holds', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    fetchMock.mockResolvedValue(new Response('{"ok":true}', { status: 200 }));

    await signOutOnServer(server);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('https://switch.example.com/gateway/auth/logout');
    expect(init.method).toBe('POST');
    expect(init.headers.Cookie).toBe('switch_auth=jwt-held');
    expect(warn).not.toHaveBeenCalled();
  });

  it('makes no call without a session', async () => {
    getSessionCookie.mockResolvedValue(null);
    await signOutOnServer(server);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('warns rather than throws when the server cannot be reached or refuses', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    fetchMock.mockRejectedValueOnce(new TypeError('fetch failed'));
    await expect(signOutOnServer(server)).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledWith(
      expect.stringMatching(/Could not reach/),
      expect.objectContaining({ serverId: 'srv', error: 'fetch failed' })
    );

    fetchMock.mockResolvedValueOnce(new Response('', { status: 500 }));
    await expect(signOutOnServer(server)).resolves.toBeUndefined();
    expect(warn).toHaveBeenLastCalledWith(
      expect.stringMatching(/refused/),
      expect.objectContaining({ serverId: 'srv', status: 500 })
    );
  });

  it('does not call a managed server whose host is down or whose stack is stopped', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    managedServerStoppedPhase.mockReturnValue('stopped');
    await signOutOnServer(server);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalledWith(
      expect.stringMatching(/not reachable/),
      expect.objectContaining({ serverId: 'srv' })
    );
  });

  it('ends the identity provider’s session in the browser Console signed in through', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    const endAt =
      'https://auth.example.invalid/user_management/sessions/logout?session_id=s&return_to=x';
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ ok: true, end_session_url: endAt }), { status: 200 })
    );

    await signOutOnServer(server);

    expect(openExternal).toHaveBeenCalledExactlyOnceWith(endAt);
    expect(warn).not.toHaveBeenCalled();
  });

  it('opens nothing for a server with no identity provider session to end', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true, end_session_url: null }), { status: 200 })
    );
    await signOutOnServer(server);
    // An older server answers without the field at all.
    fetchMock.mockResolvedValueOnce(new Response('{"ok":true}', { status: 200 }));
    await signOutOnServer(server);

    expect(openExternal).not.toHaveBeenCalled();
    expect(warn).not.toHaveBeenCalled();
  });

  it('opens nothing but a web page', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ ok: true, end_session_url: 'file:///etc/passwd' }), {
        status: 200,
      })
    );
    await signOutOnServer(server);
    expect(openExternal).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalledWith(
      expect.stringMatching(/other than a web page/),
      expect.objectContaining({ serverId: 'srv' })
    );
  });

  it('still signs out here when the browser cannot be opened', async () => {
    getSessionCookie.mockResolvedValue('jwt-held');
    openExternal.mockRejectedValueOnce(new Error('no browser'));
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ ok: true, end_session_url: 'https://auth.example.invalid/logout' }),
        { status: 200 }
      )
    );
    await expect(signOutOnServer(server)).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledWith(
      expect.stringMatching(/Could not open the browser/),
      expect.objectContaining({ serverId: 'srv', error: 'no browser' })
    );
  });
});
