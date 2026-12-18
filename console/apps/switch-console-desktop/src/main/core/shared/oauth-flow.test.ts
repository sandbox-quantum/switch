import * as http from 'http';
import { afterEach, describe, expect, it, vi } from 'vitest';

const openExternalMock = vi.hoisted(() => vi.fn<(url: string) => Promise<void>>());

vi.mock('electron', () => ({
  shell: {
    openExternal: openExternalMock,
  },
}));

import { executeOAuthFlow } from './oauth-flow';

function sendRawRequest(
  port: number,
  path: string,
  hostHeader: string
): Promise<{ statusCode: number; headers: http.IncomingHttpHeaders }> {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        hostname: '127.0.0.1',
        port,
        path,
        method: 'GET',
        headers: {
          Host: hostHeader,
        },
      },
      (res) => {
        res.resume();
        resolve({ statusCode: res.statusCode ?? 0, headers: res.headers });
      }
    );
    req.on('error', reject);
    req.end();
  });
}

describe('executeOAuthFlow', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    openExternalMock.mockReset();
  });

  it('does not crash on malformed Host headers and completes a valid OAuth flow', async () => {
    const exchangeServer = http.createServer((req, res) => {
      let body = '';
      req.on('data', (chunk) => {
        body += chunk;
      });
      req.on('end', () => {
        const parsed = JSON.parse(body) as {
          state: string;
          code: string;
          code_verifier: string;
        };
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(
          JSON.stringify({
            access_token: 'test-token',
            received_code: parsed.code,
            has_verifier: Boolean(parsed.code_verifier),
          })
        );
      });
    });

    await new Promise<void>((resolve) => exchangeServer.listen(0, '127.0.0.1', resolve));
    const exchangePort = (exchangeServer.address() as { port: number }).port;

    openExternalMock.mockImplementation(async (authorizeFullUrl: string) => {
      const parsedAuthUrl = new URL(authorizeFullUrl);
      const state = parsedAuthUrl.searchParams.get('state')!;
      const redirectUri = parsedAuthUrl.searchParams.get('redirect_uri')!;
      const callbackUrl = new URL(redirectUri);
      const port = Number(callbackUrl.port);

      // Send requests with malformed Host headers that previously threw TypeError: Invalid URL
      const malformedHosts = ['[invalid', 'bad_host:99999', 'foo bar'];
      for (const badHost of malformedHosts) {
        const probe = await sendRawRequest(port, '/other', badHost);
        expect(probe.statusCode).toBe(404);
      }

      // Send a request with a malformed URL target that cannot be parsed by new URL()
      const badUrlRes = await sendRawRequest(port, 'http://[invalid', '127.0.0.1');
      expect(badUrlRes.statusCode).toBe(400);

      // Complete the legitimate callback
      const callbackRes = await sendRawRequest(
        port,
        `/callback?state=${encodeURIComponent(state)}&code=valid-auth-code`,
        '[invalid'
      );
      expect(callbackRes.statusCode).toBe(302);
      expect(callbackRes.headers.location).toBe('https://example.com/success');
    });

    try {
      const result = await executeOAuthFlow({
        authorizeUrl: 'https://example.com/oauth/authorize',
        exchangeUrl: `http://127.0.0.1:${exchangePort}/exchange`,
        successRedirectUrl: 'https://example.com/success',
        errorRedirectUrl: 'https://example.com/error',
        timeoutMs: 5000,
      });

      expect(result).toEqual({
        access_token: 'test-token',
        received_code: 'valid-auth-code',
        has_verifier: true,
      });
    } finally {
      exchangeServer.close();
    }
  });

  it('ignores unsolicited or invalid /callback requests without aborting the OAuth flow', async () => {
    const exchangeServer = http.createServer((req, res) => {
      let body = '';
      req.on('data', (chunk) => {
        body += chunk;
      });
      req.on('end', () => {
        const parsed = JSON.parse(body) as {
          state: string;
          code: string;
          code_verifier: string;
        };
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(
          JSON.stringify({
            access_token: 'test-token',
            received_code: parsed.code,
            received_state: parsed.state,
          })
        );
      });
    });

    await new Promise<void>((resolve) => exchangeServer.listen(0, '127.0.0.1', resolve));
    const exchangePort = (exchangeServer.address() as { port: number }).port;

    openExternalMock.mockImplementation(async (authorizeFullUrl: string) => {
      const parsedAuthUrl = new URL(authorizeFullUrl);
      const state = parsedAuthUrl.searchParams.get('state')!;
      const redirectUri = parsedAuthUrl.searchParams.get('redirect_uri')!;
      const callbackUrl = new URL(redirectUri);
      const port = Number(callbackUrl.port);

      // Unsolicited request with no state or code
      const noParamsRes = await sendRawRequest(port, '/callback', '127.0.0.1');
      expect(noParamsRes.statusCode).toBe(400);

      // Unsolicited request with mismatched state
      const badStateRes = await sendRawRequest(
        port,
        '/callback?state=wrong-state&code=attacker-code',
        '127.0.0.1'
      );
      expect(badStateRes.statusCode).toBe(400);

      // Wait past the old 1000ms server.close() delay to ensure the server stays open
      await new Promise((resolve) => setTimeout(resolve, 1100));

      // Legitimate callback arrives with valid state and code
      const validRes = await sendRawRequest(
        port,
        `/callback?state=${encodeURIComponent(state)}&code=legit-code`,
        '127.0.0.1'
      );
      expect(validRes.statusCode).toBe(302);
      expect(validRes.headers.location).toBe('https://example.com/success');
    });

    try {
      const result = await executeOAuthFlow({
        authorizeUrl: 'https://example.com/oauth/authorize',
        exchangeUrl: `http://127.0.0.1:${exchangePort}/exchange`,
        successRedirectUrl: 'https://example.com/success',
        errorRedirectUrl: 'https://example.com/error',
        timeoutMs: 5000,
      });

      expect(result).toEqual({
        access_token: 'test-token',
        received_code: 'legit-code',
        received_state: expect.any(String),
      });
    } finally {
      exchangeServer.close();
    }
  });

  it('redirects to the error page and fails at once when the provider returns an error', async () => {
    let denial: Promise<{ statusCode: number; headers: http.IncomingHttpHeaders }> | undefined;
    openExternalMock.mockImplementation(async (authorizeFullUrl: string) => {
      const parsedAuthUrl = new URL(authorizeFullUrl);
      const state = parsedAuthUrl.searchParams.get('state')!;
      const port = Number(new URL(parsedAuthUrl.searchParams.get('redirect_uri')!).port);
      denial = sendRawRequest(
        port,
        `/callback?state=${encodeURIComponent(state)}&error=access_denied`,
        '127.0.0.1'
      );
    });

    await expect(
      executeOAuthFlow({
        authorizeUrl: 'https://example.com/oauth/authorize',
        exchangeUrl: 'http://127.0.0.1:1/exchange',
        successRedirectUrl: 'https://example.com/success',
        errorRedirectUrl: 'https://example.com/error',
        timeoutMs: 5000,
      })
    ).rejects.toThrow('OAuth authorization failed: access_denied');
    const denialRes = await denial!;
    expect(denialRes.statusCode).toBe(302);
    expect(denialRes.headers.location).toBe('https://example.com/error');
  });
});
