import { generateKeyPairSync } from 'node:crypto';
import { vertexCredentialFixture } from '@switch-console/agent-providers/testing';
import { describe, expect, it } from 'vitest';
import type { GivenLogin } from '../sealed-logins';
import {
  givenLoginCheck,
  type KeyStatus,
  proxiedOpenAiModels,
  proxiedOpenCodeGoUsage,
  verdictFor,
} from './login-check';
import { type TokenPost, TokenRefused, TokenUnreachable, VertexTokens } from './vertex-tokens';

const { privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
/** A key that can sign, so the exchange reaches the (fake) Google. */
const SIGNING_KEY = {
  type: 'service_account',
  private_key_id: 'key-1',
  private_key: privateKey.export({ type: 'pkcs8', format: 'pem' }).toString(),
  client_email: 'claude-vertex@acme-ai.iam.gserviceaccount.com',
  token_uri: 'https://oauth2.googleapis.com/token',
};
const MARKER = 'KEYMARKER-not-a-real-secret';

function vertex(credentials: object = SIGNING_KEY): GivenLogin {
  return {
    status: 'connected',
    provider: 'claude',
    revision: '1',
    kind: 'vertex',
    credential: vertexCredentialFixture(credentials),
  };
}

/** A check whose Google answers with `answer`, or throws like a dead network. */
function checkWith(answer: { status: number; body: unknown } | 'network') {
  const calls: string[] = [];
  const post: TokenPost = async (url) => {
    calls.push(url);
    if (answer === 'network') throw new Error(`connect ECONNREFUSED proxy ${MARKER}`);
    return answer;
  };
  return {
    calls,
    check: givenLoginCheck((credentials) => new VertexTokens(credentials, { post })),
  };
}

describe('the given-login check', () => {
  it('passes a Vertex key Google gives a token for, asking Google once', async () => {
    const { calls, check } = checkWith({ status: 200, body: { access_token: 'ya29.OK' } });
    expect(await check(vertex())).toBe('ok');
    expect(calls).toEqual(['https://oauth2.googleapis.com/token']);
  });

  it.each([400, 401, 403])('rejects a key Google refuses (HTTP %i)', async (status) => {
    const { check } = checkWith({ status, body: { error: 'invalid_grant', echo: MARKER } });
    expect(await check(vertex())).toBe('rejected');
  });

  it('rejects a key that cannot sign the request, without asking Google', async () => {
    // The fixture's private key is a placeholder that signs nothing.
    const { calls, check } = checkWith({ status: 200, body: { access_token: 'ya29.OK' } });
    expect(await check(vertex({ ...SIGNING_KEY, private_key: 'not a key' }))).toBe('rejected');
    expect(calls).toEqual([]);
  });

  it('rejects a key naming a token endpoint other than Google’s, without asking', async () => {
    const { calls, check } = checkWith({ status: 200, body: { access_token: 'ya29.OK' } });
    expect(await check(vertex({ ...SIGNING_KEY, token_uri: 'https://example.test/token' }))).toBe(
      'rejected'
    );
    expect(calls).toEqual([]);
  });

  it.each<[string, { status: number; body: unknown } | 'network']>([
    ['the network is down', 'network'],
    ['Google has a passing fault', { status: 503, body: null }],
    ['Google says slow down', { status: 429, body: null }],
  ])('says nothing is known when %s, never ok', async (_why, answer) => {
    expect(await checkWith(answer).check(vertex())).toBe('unreachable');
  });

  it('passes logins other than Vertex without asking anyone', async () => {
    const { calls, check } = checkWith('network');
    for (const kind of ['api-key', 'setup-token'] as const)
      expect(
        await check({
          status: 'connected',
          provider: 'claude',
          revision: '1',
          kind,
          credential: 'x',
        })
      ).toBe('ok');
    expect(calls).toEqual([]);
  });

  it('rejects a Vertex login whose credential is not one', async () => {
    const { check } = checkWith({ status: 200, body: { access_token: 'ya29.OK' } });
    expect(await check({ ...vertex(), credential: '{"not":"vertex"}' })).toBe('rejected');
  });

  it('keeps everything Google said, and the key, out of what it returns and throws', async () => {
    const refused = new TokenRefused(400);
    expect(refused.message).not.toContain(MARKER);
    expect(new TokenUnreachable().message).not.toContain(MARKER);
    expect(verdictFor(refused)).toBe('rejected');
    expect(verdictFor(new TokenUnreachable())).toBe('unreachable');
    // The network error's text (which here holds the marker) is dropped.
    const post: TokenPost = async () => {
      throw new Error(MARKER);
    };
    const tokens = new VertexTokens(SIGNING_KEY as never, { post });
    await expect(tokens.token()).rejects.toThrow(TokenUnreachable);
    await expect(tokens.token()).rejects.not.toThrow(MARKER);
  });
});

describe('the given-login check of a Codex API key', () => {
  const codexKey = (credential = 'sk-test-key-0001'): GivenLogin => ({
    status: 'connected',
    provider: 'codex',
    revision: '1',
    kind: 'api-key',
    credential,
  });

  function withOpenAi(answer: number | 'network') {
    const keys: string[] = [];
    const models: KeyStatus = async (key) => {
      keys.push(key);
      if (answer === 'network') throw new Error(`connect ECONNREFUSED ${key}`);
      return answer;
    };
    return { keys, check: givenLoginCheck(undefined, models) };
  }

  it('passes a key OpenAI lists its models for, asking once with that key', async () => {
    const { keys, check } = withOpenAi(200);
    expect(await check(codexKey())).toBe('ok');
    expect(keys).toEqual(['sk-test-key-0001']);
  });

  it.each([401, 403])('rejects a key OpenAI refuses (HTTP %i)', async (status) => {
    expect(await withOpenAi(status).check(codexKey())).toBe('rejected');
  });

  it.each([408, 429, 500, 503, 404])(
    'knows nothing of the key when OpenAI answers HTTP %i',
    async (status) => {
      expect(await withOpenAi(status).check(codexKey())).toBe('unreachable');
    }
  );

  it('knows nothing of the key when OpenAI cannot be reached', async () => {
    expect(await withOpenAi('network').check(codexKey())).toBe('unreachable');
  });

  it("doesn't ask OpenAI about Claude's logins, or Codex's other kinds", async () => {
    const { keys, check } = withOpenAi(401);
    expect(await check({ ...codexKey(), provider: 'claude' })).toBe('ok');
    expect(await check({ ...codexKey(), kind: 'auth-json', credential: '{}' })).toBe('ok');
    expect(keys).toEqual([]);
  });

  it("lists the models on OpenAI's own host, sending the key only as the bearer and reading only the status", async () => {
    const sent: { url: string; method: string; headers: Record<string, unknown> }[] = [];
    let drained = false;
    let ended = false;
    const models = proxiedOpenAiModels(async (url, options) => {
      sent.push({
        url: url.toString(),
        method: options.method,
        headers: options.headers as Record<string, unknown>,
      });
      return {
        request: {
          end: () => {
            ended = true;
          },
          destroy: () => {},
        } as never,
        response: Promise.resolve({
          statusCode: 401,
          resume: () => {
            drained = true;
          },
        } as never),
      };
    });
    expect(await models('sk-test-key-0001')).toBe(401);
    expect(sent).toEqual([
      {
        url: 'https://api.openai.com/v1/models',
        method: 'GET',
        headers: { authorization: 'Bearer sk-test-key-0001', accept: 'application/json' },
      },
    ]);
    expect(ended).toBe(true);
    expect(drained).toBe(true);
  });
});

describe('the given-login check of an OpenCode Go key', () => {
  const goKey: GivenLogin = {
    status: 'connected',
    provider: 'opencode',
    revision: '1',
    kind: 'api-key',
    credential: 'oc_sk_test-key-0001',
  };

  function withGo(answer: number | 'network') {
    const keys: string[] = [];
    const usage: KeyStatus = async (key) => {
      keys.push(key);
      if (answer === 'network') throw new Error(`connect ECONNREFUSED ${key}`);
      return answer;
    };
    const openAi: KeyStatus = async () => {
      throw new Error('OpenAI is not asked about OpenCode Go keys.');
    };
    return { keys, check: givenLoginCheck(undefined, openAi, usage) };
  }

  it('passes a key OpenCode Go answers its usage for, asking once with that key', async () => {
    const { keys, check } = withGo(200);
    expect(await check(goKey)).toBe('ok');
    expect(keys).toEqual(['oc_sk_test-key-0001']);
  });

  it('tells a key OpenCode Go refuses (401) from one with no subscription (403)', async () => {
    expect(await withGo(401).check(goKey)).toBe('rejected');
    expect(await withGo(403).check(goKey)).toBe('unsubscribed');
  });

  it.each([429, 500, 404])(
    'knows nothing of the key when OpenCode Go answers HTTP %i',
    async (status) => {
      expect(await withGo(status).check(goKey)).toBe('unreachable');
    }
  );

  it('knows nothing of the key when OpenCode Go cannot be reached', async () => {
    expect(await withGo('network').check(goKey)).toBe('unreachable');
  });

  it("doesn't ask about OpenCode's sign-in files", async () => {
    const { keys, check } = withGo(401);
    expect(await check({ ...goKey, kind: 'auth-json', credential: '{}' })).toBe('ok');
    expect(keys).toEqual([]);
  });

  it('asks for the usage on opencode.ai, sending the key only as the bearer', async () => {
    const sent: { url: string; headers: Record<string, unknown> }[] = [];
    const usage = proxiedOpenCodeGoUsage(async (url, options) => {
      sent.push({ url: url.toString(), headers: options.headers as Record<string, unknown> });
      return {
        request: { end: () => {}, destroy: () => {} } as never,
        response: Promise.resolve({ statusCode: 403, resume: () => {} } as never),
      };
    });
    expect(await usage('oc_sk_test-key-0001')).toBe(403);
    expect(sent).toEqual([
      {
        url: 'https://opencode.ai/inference/go/v1/usage',
        headers: { authorization: 'Bearer oc_sk_test-key-0001', accept: 'application/json' },
      },
    ]);
  });
});
