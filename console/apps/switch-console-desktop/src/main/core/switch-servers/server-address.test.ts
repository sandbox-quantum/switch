import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

const listServers = vi.hoisted(() => vi.fn());
const clearDashboardUrl = vi.hoisted(() => vi.fn(async () => {}));
const setDashboardUrl = vi.hoisted(() => vi.fn(async () => {}));
const logWarn = vi.hoisted(() => vi.fn());
const logInfo = vi.hoisted(() => vi.fn());

vi.mock('./servers-store', () => ({ listServers, clearDashboardUrl, setDashboardUrl }));
vi.mock('@main/lib/logger', () => ({ log: { warn: logWarn, info: logInfo, error: vi.fn() } }));

const {
  assertServerAddress,
  assertServesDashboard,
  keepSeparateDashboard,
  NoDashboardError,
  NotTheServerAddressError,
  retireDashboardFallback,
  retireDashboardFallbacks,
  separateDashboard,
  servesDashboard,
} = await import('./server-address');

const fetchMock = vi.fn();

beforeEach(() => {
  vi.clearAllMocks();
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
});

function answer(status: number, contentType: string): Response {
  return new Response(contentType.startsWith('text/html') ? '<!doctype html>' : '{}', {
    status,
    headers: { 'content-type': contentType },
  });
}

const PAGE = () => answer(200, 'text/html; charset=utf-8');
const JSON_OK = () => answer(200, 'application/json');
const UNAUTHORIZED = () => answer(401, 'application/json');

function server(overrides: Partial<SwitchServer>): SwitchServer {
  return {
    id: 'srv',
    name: 'Split',
    url: 'https://switch-api.example.com',
    dashboardUrl: 'https://switch-gateway.example.com',
    managed: false,
    managementKind: null,
    sshHost: null,
    createdAt: '',
    updatedAt: '',
    ...overrides,
  };
}

/** Answer each origin's root as given; anything else is a network failure. */
function roots(byOrigin: Record<string, () => Response | Promise<never>>): void {
  fetchMock.mockImplementation(async (url: string) => {
    const respond = byOrigin[new URL(url).origin];
    if (!respond) throw new TypeError('fetch failed');
    return respond();
  });
}

describe('assertServerAddress', () => {
  it('accepts an address whose health check is the API’s', async () => {
    fetchMock.mockResolvedValue(JSON_OK());

    await expect(assertServerAddress('https://switch.example.com/')).resolves.toBeUndefined();
    expect(fetchMock).toHaveBeenCalledWith(
      'https://switch.example.com/health',
      expect.objectContaining({
        headers: { Accept: 'application/json', 'X-Switch-Client': 'console' },
      })
    );
  });

  it('refuses an address that answers with a web page, saying what to enter', async () => {
    fetchMock.mockResolvedValue(PAGE());

    const checking = assertServerAddress('https://switch-gateway.example.com');

    await expect(checking).rejects.toBeInstanceOf(NotTheServerAddressError);
    await expect(checking).rejects.toThrow(
      /https:\/\/switch-gateway\.example\.com answered with a web page.*dashboard.*port 8000/
    );
  });

  it('leaves an address it cannot reach to the sign-in that follows', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    await expect(assertServerAddress('https://down.example.com')).resolves.toBeUndefined();
    expect(logWarn).toHaveBeenCalledWith(
      'switch-servers: could not check the server address before saving it',
      expect.objectContaining({ url: 'https://down.example.com' })
    );
  });

  it('leaves any other answer to the sign-in too', async () => {
    fetchMock.mockResolvedValue(answer(404, 'application/json'));

    await expect(assertServerAddress('https://other.example.com')).resolves.toBeUndefined();
  });

  it('does not take a proxy’s own error page for a dashboard', async () => {
    fetchMock.mockResolvedValue(answer(502, 'text/html'));

    await expect(assertServerAddress('https://behind-proxy.example.com')).resolves.toBeUndefined();
  });
});

describe('servesDashboard', () => {
  it('is true for a page at the root', async () => {
    fetchMock.mockResolvedValue(PAGE());

    expect(await servesDashboard('https://switch.example.com/')).toBe(true);
    expect(fetchMock).toHaveBeenCalledWith(
      'https://switch.example.com/',
      expect.objectContaining({ headers: { Accept: 'text/html', 'X-Switch-Client': 'console' } })
    );
  });

  it('is false where switch-core’s API answers the root', async () => {
    fetchMock.mockResolvedValueOnce(UNAUTHORIZED());
    expect(await servesDashboard('https://old-api.example.com')).toBe(false);

    fetchMock.mockResolvedValueOnce(answer(404, 'text/plain'));
    expect(await servesDashboard('https://old-api.example.com')).toBe(false);
  });

  it('cannot tell when something else answers with a page, or with an outage', async () => {
    // A proxy's sign-in in front of the dashboard, its error page while the
    // server restarts: neither says the server has no dashboard.
    fetchMock.mockResolvedValueOnce(answer(401, 'text/html'));
    expect(await servesDashboard('https://behind-sign-in.example.com')).toBeNull();

    fetchMock.mockResolvedValueOnce(answer(502, 'text/html'));
    expect(await servesDashboard('https://proxy.example.com')).toBeNull();

    fetchMock.mockResolvedValueOnce(answer(503, 'text/plain'));
    expect(await servesDashboard('https://restarting.example.com')).toBeNull();
  });

  it('is null, and says why, when the address cannot be reached', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));

    expect(await servesDashboard('https://down.example.com')).toBeNull();
    expect(logWarn).toHaveBeenCalledWith(
      'switch-servers: could not ask whether an address serves the dashboard',
      { origin: 'https://down.example.com', error: 'TypeError: fetch failed' }
    );
  });
});

describe('retireDashboardFallback', () => {
  it('drops the old address once the server serves its dashboard and the old host is gone', async () => {
    roots({ 'https://switch-api.example.com': PAGE });

    expect(await retireDashboardFallback(server({}))).toBe(true);
    expect(clearDashboardUrl).toHaveBeenCalledExactlyOnceWith(
      'srv',
      'https://switch-api.example.com'
    );
    expect(logInfo).toHaveBeenCalledWith(
      expect.stringContaining('serves its own dashboard'),
      expect.objectContaining({ oldAddressAnswered: false })
    );
  });

  it('drops it when the old host answers but no longer with the dashboard', async () => {
    roots({
      'https://switch-api.example.com': PAGE,
      'https://switch-gateway.example.com': () => answer(404, 'text/plain'),
    });

    expect(await retireDashboardFallback(server({}))).toBe(true);
    expect(clearDashboardUrl).toHaveBeenCalledOnce();
  });

  it('keeps it while the old host still serves the dashboard', async () => {
    // Its identity provider may still return there.
    roots({ 'https://switch-api.example.com': PAGE, 'https://switch-gateway.example.com': PAGE });

    expect(await retireDashboardFallback(server({}))).toBe(false);
    expect(clearDashboardUrl).not.toHaveBeenCalled();
  });

  it('keeps it while the server does not serve its own dashboard', async () => {
    roots({ 'https://switch-api.example.com': UNAUTHORIZED });

    expect(await retireDashboardFallback(server({}))).toBe(false);
    expect(clearDashboardUrl).not.toHaveBeenCalled();
  });

  it('keeps it when the server itself cannot be reached', async () => {
    roots({});

    expect(await retireDashboardFallback(server({}))).toBe(false);
    expect(clearDashboardUrl).not.toHaveBeenCalled();
  });

  it('asks nothing of a server with no separate dashboard', async () => {
    expect(await retireDashboardFallback(server({ dashboardUrl: null }))).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('leaves a managed server to the addresses its stack registers', async () => {
    roots({ 'https://switch-api.example.com': PAGE });

    expect(await retireDashboardFallback(server({ managed: true }))).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(clearDashboardUrl).not.toHaveBeenCalled();
  });
});

describe('retireDashboardFallbacks', () => {
  it('checks every server, and one that fails does not stop the rest', async () => {
    listServers.mockResolvedValue([
      server({ id: 'broken' }),
      server({
        id: 'upgraded',
        url: 'https://new-api.example.com',
        dashboardUrl: 'https://new-gateway.example.com',
      }),
    ]);
    roots({
      'https://switch-api.example.com': PAGE,
      'https://new-api.example.com': PAGE,
    });
    clearDashboardUrl.mockRejectedValueOnce(new Error('database is locked'));

    await retireDashboardFallbacks();

    expect(clearDashboardUrl).toHaveBeenCalledTimes(2);
    expect(clearDashboardUrl).toHaveBeenCalledWith('upgraded', 'https://new-api.example.com');
    expect(logWarn).toHaveBeenCalledWith(
      'switch-servers: could not check whether a server still needs its old dashboard',
      { server: 'broken', error: 'Error: database is locked' }
    );
  });
});

describe('separateDashboard', () => {
  it('keeps the address a link came from when only it serves the dashboard', async () => {
    roots({
      'https://switch-api.example.com': UNAUTHORIZED,
      'https://switch-gateway.example.com': PAGE,
    });

    expect(
      await separateDashboard(
        'https://switch-api.example.com',
        'https://switch-gateway.example.com'
      )
    ).toBe('https://switch-gateway.example.com');
  });

  it('keeps nothing once the server serves its own dashboard', async () => {
    roots({
      'https://switch-api.example.com': PAGE,
      'https://switch-gateway.example.com': PAGE,
    });

    expect(
      await separateDashboard(
        'https://switch-api.example.com',
        'https://switch-gateway.example.com'
      )
    ).toBeNull();
  });

  it('keeps nothing that does not serve the dashboard itself', async () => {
    roots({ 'https://switch-api.example.com': UNAUTHORIZED });

    expect(
      await separateDashboard('https://switch-api.example.com', 'https://elsewhere.example.com')
    ).toBeNull();
  });

  it('asks nothing when the link was to the server’s own address', async () => {
    expect(
      await separateDashboard('https://switch.example.com', 'https://SWITCH.example.com/')
    ).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('keeps a host deeper in the server’s own domain', async () => {
    roots({
      'https://switch-api.acme.example.com': UNAUTHORIZED,
      'https://switch-gateway.example.com': PAGE,
    });

    expect(
      await separateDashboard(
        'https://switch-api.acme.example.com',
        'https://switch-gateway.example.com'
      )
    ).toBe('https://switch-gateway.example.com');
  });

  it('keeps another port on the server’s own host', async () => {
    roots({ 'http://10.0.0.5:8000': UNAUTHORIZED, 'http://10.0.0.5:3000': PAGE });

    expect(await separateDashboard('http://10.0.0.5:8000', 'http://10.0.0.5:3000')).toBe(
      'http://10.0.0.5:3000'
    );
  });

  it.each([
    ['another domain', 'https://switch-api.example.com', 'https://dashboard.example.net'],
    ['another address', 'http://10.0.0.5:8000', 'http://10.0.0.6:3000'],
    ['a shared tunnel domain', 'https://acme.ngrok.app', 'https://evil.ngrok.app'],
    ['a shared hosting domain', 'https://acme.herokuapp.com', 'https://evil.herokuapp.com'],
    ['a shared pages domain', 'https://acme.github.io', 'https://evil.github.io'],
    ['a two-part public suffix', 'https://acme.co.uk', 'https://evil.co.uk'],
  ])('takes no link’s word for a host on %s, and asks nothing', async (_case, url, candidate) => {
    roots({ [url]: UNAUTHORIZED, [candidate]: PAGE });

    expect(await separateDashboard(url, candidate)).toBeNull();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('keepSeparateDashboard', () => {
  const OLDER = server({ dashboardUrl: null });

  it('keeps the host a sign-in returned to, when it serves the dashboard', async () => {
    roots({
      'https://switch-api.example.com': UNAUTHORIZED,
      'https://switch-gateway.example.com': PAGE,
    });

    await keepSeparateDashboard(OLDER, 'https://switch-gateway.example.com');

    expect(setDashboardUrl).toHaveBeenCalledExactlyOnceWith(
      'srv',
      'https://switch-api.example.com',
      'https://switch-gateway.example.com'
    );
  });

  it('keeps nothing the dashboard checks refuse', async () => {
    roots({
      'https://switch-api.example.com': PAGE,
      'https://switch-gateway.example.com': PAGE,
    });

    await keepSeparateDashboard(OLDER, 'https://switch-gateway.example.com');

    expect(setDashboardUrl).not.toHaveBeenCalled();
  });

  it('leaves a managed server’s addresses to its stack', async () => {
    await keepSeparateDashboard(
      server({ managed: true, dashboardUrl: null }),
      'https://switch-gateway.example.com'
    );

    expect(fetchMock).not.toHaveBeenCalled();
    expect(setDashboardUrl).not.toHaveBeenCalled();
  });
});

describe('assertServesDashboard', () => {
  it('refuses, naming the server and the address, where nothing serves the dashboard', async () => {
    roots({ 'https://switch-api.example.com': UNAUTHORIZED });

    const checking = assertServesDashboard(server({ dashboardUrl: null }));

    await expect(checking).rejects.toBeInstanceOf(NoDashboardError);
    await expect(checking).rejects.toThrow(
      /^Split does not serve its dashboard at https:\/\/switch-api\.example\.com\./
    );
  });

  it('asks the separate dashboard address a server keeps, not its own', async () => {
    roots({ 'https://switch-gateway.example.com': PAGE });

    await expect(assertServesDashboard(server({}))).resolves.toBeUndefined();
  });

  it('leaves an address it cannot reach for the browser to report', async () => {
    roots({});

    await expect(assertServesDashboard(server({ dashboardUrl: null }))).resolves.toBeUndefined();
  });
});
