import { afterEach, describe, expect, it, vi } from 'vitest';
import { browserGateway, GatewayRequestError } from './browser-gateway';

afterEach(() => vi.unstubAllGlobals());

describe('browserGateway', () => {
  const call = browserGateway({ base: '/gateway', headers: { 'X-Switch-Client': 'playground' } });

  it('calls the gateway with the browser sign-in and the app header', async () => {
    const fetchMock = vi.fn(async () => new Response('{}'));
    vi.stubGlobal('fetch', fetchMock);
    await call('/chats', { method: 'POST', body: { a: 1 } });
    expect(fetchMock).toHaveBeenCalledWith('/gateway/chats', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'X-Switch-Client': 'playground' },
      body: JSON.stringify({ a: 1 }),
      signal: undefined,
    });
  });

  it('raises a coded refusal with its code', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({ detail: { code: 'BAD_ROOM_KIND', message: 'Not a kind.' } }),
            {
              status: 422,
            }
          )
      )
    );
    const error = await call('/chats', {}).catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(GatewayRequestError);
    expect(error).toMatchObject({
      kind: 'http',
      status: 422,
      apiCode: 'BAD_ROOM_KIND',
      message: 'Not a kind.',
    });
  });

  it('tells a signed-out caller apart', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () => new Response(JSON.stringify({ detail: 'Not authenticated' }), { status: 401 })
      )
    );
    await expect(call('/auth/session', {})).rejects.toMatchObject({ kind: 'unauthorized' });
  });
});
