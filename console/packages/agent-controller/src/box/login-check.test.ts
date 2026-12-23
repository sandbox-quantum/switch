import { generateKeyPairSync } from 'node:crypto';
import { bedrockLoginCredential, modelKeyLoginCredential } from '@switch-console/agent-providers';
import { vertexCredentialFixture } from '@switch-console/agent-providers/testing';
import { describe, expect, it } from 'vitest';
import { loginChecker } from '../model-logins';
import type { GivenLogin } from '../sealed-logins';
import {
  answerReason,
  type AskProvider,
  givenLoginCheck,
  type KeyAnswer,
  type KeyAsk,
  type KeyStatus,
  proxiedAsk,
  proxiedOpenAiModels,
  proxiedOpenAiResponses,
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
    const { calls, check } = checkWith({
      status: 200,
      body: { access_token: 'fake-google-access-token' },
    });
    expect(await check(vertex())).toBe('ok');
    expect(calls).toEqual(['https://oauth2.googleapis.com/token']);
  });

  it.each([400, 401, 403])('rejects a key Google refuses (HTTP %i)', async (status) => {
    const { check } = checkWith({ status, body: { error: 'invalid_grant', echo: MARKER } });
    expect(await check(vertex())).toBe('rejected');
  });

  it('checks Antigravity’s Vertex AI login the same way', async () => {
    const accepted = checkWith({ status: 200, body: { access_token: 'fake-google-access-token' } });
    expect(await accepted.check({ ...vertex(), provider: 'antigravity' })).toBe('ok');
    expect(accepted.calls).toEqual(['https://oauth2.googleapis.com/token']);
    const refused = checkWith({ status: 401, body: { error: 'invalid_grant' } });
    expect(await refused.check({ ...vertex(), provider: 'antigravity' })).toBe('rejected');
    expect(loginChecker({ ...vertex(), provider: 'antigravity' })).toBe('Google');
  });

  it('rejects a key that cannot sign the request, without asking Google', async () => {
    // The fixture's private key is a placeholder that signs nothing.
    const { calls, check } = checkWith({
      status: 200,
      body: { access_token: 'fake-google-access-token' },
    });
    expect(await check(vertex({ ...SIGNING_KEY, private_key: 'not a key' }))).toBe('rejected');
    expect(calls).toEqual([]);
  });

  it('rejects a key naming a token endpoint other than Google’s, without asking', async () => {
    const { calls, check } = checkWith({
      status: 200,
      body: { access_token: 'fake-google-access-token' },
    });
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
    const { check } = checkWith({
      status: 200,
      body: { access_token: 'fake-google-access-token' },
    });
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

  function withOpenAi(answer: number | 'network', responsesAnswer: number | 'network' = 403) {
    const keys: string[] = [];
    const asked: string[] = [];
    const models: KeyStatus = async (key) => {
      keys.push(key);
      if (answer === 'network') throw new Error(`connect ECONNREFUSED ${key}`);
      return answer;
    };
    const responses: KeyStatus = async (key) => {
      asked.push(key);
      if (responsesAnswer === 'network') throw new Error(`connect ECONNREFUSED ${key}`);
      return responsesAnswer;
    };
    return {
      keys,
      asked,
      check: givenLoginCheck(undefined, models, undefined, undefined, responses),
    };
  }

  it('passes a key OpenAI lists its models for, asking once with that key', async () => {
    const { keys, check } = withOpenAi(200);
    expect(await check(codexKey())).toBe('ok');
    expect(keys).toEqual(['sk-test-key-0001']);
  });

  it.each([401, 403])('rejects a key OpenAI refuses (HTTP %i)', async (status) => {
    expect(await withOpenAi(status).check(codexKey())).toBe('rejected');
  });

  it('passes a key without the Models permission that Responses takes, asking Responses only then', async () => {
    // Restricted keys with Models set to None: the list is forbidden, Responses answers 400 for the empty request.
    const restricted = withOpenAi(403, 400);
    expect(await restricted.check(codexKey())).toBe('ok');
    expect(restricted.asked).toEqual(['sk-test-key-0001']);
    const listed = withOpenAi(200, 400);
    expect(await listed.check(codexKey())).toBe('ok');
    expect(listed.asked).toEqual([]);
    expect(await withOpenAi(401, 400).check(codexKey())).toBe('rejected');
  });

  it.each([
    [403, 'rejected'],
    [401, 'rejected'],
    [200, 'ok'],
    [503, 'unreachable'],
    ['network', 'unreachable'],
  ] as const)(
    'reads Responses answering a key without the Models permission %s as %s',
    async (answer, verdict) => {
      expect(await withOpenAi(403, answer).check(codexKey())).toBe(verdict);
    }
  );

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

  it('asks Responses with an empty request on its own host, the key only as the bearer', async () => {
    const sent: { url: string; method: string; headers: Record<string, unknown>; body?: string }[] =
      [];
    const responses = proxiedOpenAiResponses(async (url, options) => {
      const entry: (typeof sent)[number] = {
        url: url.toString(),
        method: options.method,
        headers: options.headers as Record<string, unknown>,
      };
      sent.push(entry);
      return {
        request: {
          end: (body?: string) => {
            entry.body = body;
          },
          destroy: () => {},
        } as never,
        response: Promise.resolve({ statusCode: 400, resume: () => {} } as never),
      };
    });
    expect(await responses('sk-test-key-0001')).toBe(400);
    expect(sent).toEqual([
      {
        url: 'https://api.openai.com/v1/responses',
        method: 'POST',
        headers: {
          authorization: 'Bearer sk-test-key-0001',
          accept: 'application/json',
          'content-type': 'application/json',
          'content-length': 2,
        },
        body: '{}',
      },
    ]);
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

describe('the given-login check of a model provider key', () => {
  const KEY = 'MODELKEY-not-a-real-secret';

  /** A check whose model providers answer `answer`, recording what was asked. */
  function asking(answer: KeyAnswer | 'network') {
    const asked: KeyAsk[] = [];
    const ask: AskProvider = async (request) => {
      asked.push(request);
      if (answer === 'network') throw new Error(`connect ECONNREFUSED ${KEY}`);
      return answer;
    };
    const tokens = (credentials: object) =>
      new VertexTokens(credentials as never, {
        post: async () => ({ status: 200, body: { access_token: 'fake-google-access-token' } }),
      });
    return {
      asked,
      check: givenLoginCheck(
        tokens,
        async () => 200,
        async () => 200,
        ask
      ),
    };
  }

  const modelKey = (provider: string, cli = 'goose', fields: Record<string, string> = {}) =>
    ({
      status: 'connected',
      provider: cli,
      revision: '1',
      kind: 'model-key',
      credential: modelKeyLoginCredential({ provider, key: KEY, model: 'some-model', ...fields }),
    }) as GivenLogin;

  it.each([
    ['xai', 'GET https://api.x.ai/v1/models'],
    ['groq', 'GET https://api.groq.com/openai/v1/models'],
    ['openrouter', 'GET https://openrouter.ai/api/v1/key'],
    ['google', 'GET https://generativelanguage.googleapis.com/v1beta/models'],
    ['openai', 'GET https://api.openai.com/v1/models'],
    ['anthropic', 'GET https://api.anthropic.com/v1/models'],
  ])('tries a %s key by listing its models (%s)', async (provider, request) => {
    const { asked, check } = asking({ status: 200, reason: null });
    expect(await check(modelKey(provider))).toBe('ok');
    expect(asked.map((each) => `${each.method} ${each.url}`)).toEqual([request]);
    // The key goes only in the header the model provider takes it in.
    const header = JSON.stringify(asked[0]!.headers);
    expect(header).toContain(KEY);
    expect(asked[0]!.url).not.toContain(KEY);
  });

  it('tries Antigravity’s Gemini API key by listing the Gemini API’s models', async () => {
    const login = {
      status: 'connected',
      provider: 'antigravity',
      revision: '1',
      kind: 'api-key',
      credential: KEY,
    } as GivenLogin;
    const ok = asking({ status: 200, reason: null });
    expect(await ok.check(login)).toBe('ok');
    expect(ok.asked.map((each) => `${each.method} ${each.url}`)).toEqual([
      'GET https://generativelanguage.googleapis.com/v1beta/models',
    ]);
    expect(ok.asked[0]!.headers['x-goog-api-key']).toBe(KEY);
    expect(await asking({ status: 400, reason: 'API_KEY_INVALID' }).check(login)).toBe('rejected');
    expect(await asking({ status: 503, reason: null }).check(login)).toBe('unreachable');
  });

  it('tries a Bedrock key with a one-token Converse on its model, in its region', async () => {
    const { asked, check } = asking({ status: 200, reason: null });
    expect(
      await check(
        modelKey('amazon-bedrock', 'pi', {
          region: 'eu-central-1',
          model: 'eu.anthropic.claude-sonnet-5',
        })
      )
    ).toBe('ok');
    expect(asked[0]).toMatchObject({
      method: 'POST',
      url: 'https://bedrock-runtime.eu-central-1.amazonaws.com/model/eu.anthropic.claude-sonnet-5/converse',
      headers: { authorization: `Bearer ${KEY}` },
    });
    expect(JSON.parse(asked[0]!.body!)).toMatchObject({ inferenceConfig: { maxTokens: 1 } });
  });

  it("tries Qwen's Bedrock key on Mantle, as Qwen calls it", async () => {
    const { asked, check } = asking({ status: 200, reason: null });
    await check(
      modelKey('amazon-bedrock', 'qwen', {
        region: 'eu-west-1',
        model: 'eu.anthropic.claude-sonnet-5',
      })
    );
    expect(asked[0]).toMatchObject({
      method: 'POST',
      url: 'https://bedrock-mantle.eu-west-1.api.aws/anthropic/v1/messages',
    });
    expect(JSON.parse(asked[0]!.body!)).toMatchObject({
      model: 'anthropic.claude-sonnet-5',
      max_tokens: 1,
    });
  });

  it("tries Claude Code's Bedrock login the same way", async () => {
    const { asked, check } = asking({ status: 403, reason: 'UnrecognizedClientException' });
    const verdict = await check({
      status: 'connected',
      provider: 'claude',
      revision: '1',
      kind: 'bedrock',
      credential: bedrockLoginCredential({
        key: KEY,
        region: 'us-east-1',
        model: 'us.anthropic.claude-sonnet-5',
      }),
    } as GivenLogin);
    expect(verdict).toBe('rejected');
    expect(asked[0]!.url).toBe(
      'https://bedrock-runtime.us-east-1.amazonaws.com/model/us.anthropic.claude-sonnet-5/converse'
    );
  });

  it("tries Qwen's Bedrock key that names no model on a model Mantle serves", async () => {
    const { asked, check } = asking({ status: 200, reason: null });
    expect(
      await check(modelKey('amazon-bedrock', 'qwen', { region: 'eu-west-1', model: '' }))
    ).toBe('ok');
    expect(JSON.parse(asked[0]!.body!)).toMatchObject({ model: 'anthropic.claude-sonnet-5' });
  });

  it("says a model Bedrock or Mantle doesn't serve in the region is no refusal of the key", async () => {
    const { check } = asking({ status: 404, reason: 'not_found_error' });
    expect(
      await check(
        modelKey('amazon-bedrock', 'qwen', {
          region: 'eu-west-1',
          model: 'eu.anthropic.claude-opus-5-5',
        })
      )
    ).toBe('no_model');
  });

  it('tries a Bedrock key that names no model on the model its agents run on', async () => {
    const { asked, check } = asking({ status: 404, reason: 'ResourceNotFoundException' });
    const login = (region: string) =>
      ({
        status: 'connected',
        provider: 'claude',
        revision: '1',
        kind: 'bedrock',
        credential: bedrockLoginCredential({ key: KEY, region }),
      }) as GivenLogin;
    expect(await check(login('ap-northeast-1'))).toBe('no_model');
    expect(await check(login('eu-west-1'))).toBe('no_model');
    await check(modelKey('amazon-bedrock', 'qwen', { region: 'ap-southeast-2', model: '' }));
    expect(asked.map((each) => each.url)).toEqual([
      'https://bedrock-runtime.ap-northeast-1.amazonaws.com/model/jp.anthropic.claude-opus-5-5/converse',
      'https://bedrock-runtime.eu-west-1.amazonaws.com/model/eu.anthropic.claude-opus-5-5/converse',
      'https://bedrock-mantle.ap-southeast-2.api.aws/anthropic/v1/messages',
    ]);
    expect(JSON.parse(asked[2]!.body!)).toMatchObject({ model: 'anthropic.claude-sonnet-5' });
  });

  it('refuses a Bedrock or Vertex AI key in a region the gateway has no host for, asking nothing', async () => {
    const { asked, check } = asking({ status: 200, reason: null });
    expect(
      await check(
        modelKey('amazon-bedrock', 'pi', {
          region: 'us-gov-west-1',
          model: 'us.anthropic.claude-sonnet-5',
        })
      )
    ).toBe('rejected');
    expect(
      await check({
        status: 'connected',
        provider: 'junie',
        revision: '1',
        kind: 'model-key',
        credential: modelKeyLoginCredential({
          provider: 'vertex',
          key: JSON.stringify(SIGNING_KEY),
          project: 'example-project',
          region: 'mars-central1',
        }),
      } as GivenLogin)
    ).toBe('rejected');
    expect(asked).toEqual([]);
  });

  it('tries a Vertex AI model key by getting a token from Google', async () => {
    const { asked, check } = asking('network');
    const login = {
      status: 'connected',
      provider: 'pi',
      revision: '1',
      kind: 'model-key',
      credential: modelKeyLoginCredential({
        provider: 'vertex',
        key: JSON.stringify(SIGNING_KEY),
        project: 'example-project',
        region: 'europe-west1',
      }),
    } as GivenLogin;
    expect(await check(login)).toBe('ok');
    expect(asked).toEqual([]);
  });

  // Recorded refusals: what each model provider answers a key it doesn't take.
  it.each<[string, KeyAnswer, string, Record<string, string>?]>([
    ['xai', { status: 400, reason: null }, 'unreachable'],
    ['xai', { status: 400, reason: 'invalid-argument' }, 'rejected'],
    ['xai', { status: 401, reason: null }, 'rejected'],
    ['groq', { status: 401, reason: 'invalid_api_key' }, 'rejected'],
    ['openrouter', { status: 401, reason: null }, 'rejected'],
    ['google', { status: 400, reason: 'API_KEY_INVALID' }, 'rejected'],
    ['google', { status: 400, reason: 'INVALID_ARGUMENT' }, 'unreachable'],
    ['google', { status: 403, reason: 'PERMISSION_DENIED' }, 'rejected'],
    [
      'amazon-bedrock',
      { status: 403, reason: 'AccessDeniedException' },
      'rejected',
      { region: 'eu-central-1' },
    ],
    [
      'amazon-bedrock',
      { status: 400, reason: 'ValidationException' },
      'rejected',
      { region: 'eu-central-1' },
    ],
    [
      'amazon-bedrock',
      { status: 429, reason: 'ThrottlingException' },
      'unreachable',
      { region: 'eu-central-1' },
    ],
    ['openai', { status: 503, reason: null }, 'unreachable'],
  ])('%s answering %o is %s', async (provider, answer, verdict, fields) => {
    const { check } = asking(answer);
    expect(await check(modelKey(provider, 'cline', fields))).toBe(verdict);
  });

  it('knows nothing of the key when the model provider cannot be reached, and never says what was sent', async () => {
    const { check } = asking('network');
    expect(await check(modelKey('xai'))).toBe('unreachable');
  });

  it('reads a refusal’s reason in the model provider’s own fixed words, never its message', () => {
    expect(
      answerReason(
        JSON.stringify({
          error: {
            code: 400,
            message: `API key not valid: ${KEY}`,
            status: 'INVALID_ARGUMENT',
            details: [{ reason: 'API_KEY_INVALID' }],
          },
        }),
        undefined
      )
    ).toBe('API_KEY_INVALID');
    expect(
      answerReason(
        '{"message":"The security token included in the request is invalid."}',
        'UnrecognizedClientException:http://x'
      )
    ).toBe('UnrecognizedClientException');
    expect(
      answerReason(
        JSON.stringify({ error: { type: 'authentication_error', message: KEY } }),
        undefined
      )
    ).toBe('authentication_error');
    expect(
      answerReason(JSON.stringify({ error: { message: `Incorrect API key ${KEY}` } }), undefined)
    ).toBeNull();
    // xAI's refusal of a key (HTTP 400): its code at the top level, its message never read.
    expect(
      answerReason(
        JSON.stringify({ code: 'invalid-argument', error: `Incorrect API key provided: ${KEY}` }),
        undefined
      )
    ).toBe('invalid-argument');
    expect(answerReason('not json', undefined)).toBeNull();
  });

  it('sends the request through the box’s proxy and reads a refusal’s reason', async () => {
    const sent: { url: string; method: string; body: string | undefined }[] = [];
    const ask = proxiedAsk(async (url, options) => {
      let body: string | undefined;
      return {
        request: {
          end: (chunk?: string) => {
            body = chunk;
            sent.push({ url: url.toString(), method: options.method, body });
          },
          destroy: () => {},
        } as never,
        response: Promise.resolve(
          Object.assign(
            (async function* () {
              yield JSON.stringify({ error: { details: [{ reason: 'API_KEY_INVALID' }] } });
            })(),
            { statusCode: 400, headers: {}, resume: () => {} }
          ) as never
        ),
      };
    });
    expect(
      await ask({
        url: 'https://generativelanguage.googleapis.com/v1beta/models',
        method: 'GET',
        headers: {},
      })
    ).toEqual({ status: 400, reason: 'API_KEY_INVALID' });
    expect(sent).toEqual([
      {
        url: 'https://generativelanguage.googleapis.com/v1beta/models',
        method: 'GET',
        body: undefined,
      },
    ]);
  });
});

describe('checking a Muse Code API key', () => {
  const museLogin = (credential = 'LLM-REAL-MUSE-KEY'): GivenLogin =>
    ({
      status: 'connected',
      provider: 'muse',
      revision: '1',
      kind: 'api-key',
      credential,
    }) as GivenLogin;

  it('asks Meta’s model catalog with a bearer token and accepts 200', async () => {
    const asked: KeyAsk[] = [];
    const check = givenLoginCheck(undefined, undefined, undefined, async (request) => {
      asked.push(request);
      return { status: 200, reason: null };
    });
    expect(await check(museLogin())).toBe('ok');
    expect(asked).toEqual([
      {
        url: 'https://api.meta.ai/muse-code/models',
        method: 'GET',
        headers: {
          authorization: 'Bearer LLM-REAL-MUSE-KEY',
          accept: 'application/json',
        },
      },
    ]);
  });

  it('rejects 401 and 403, and treats 5xx or network errors as unreachable', async () => {
    for (const status of [401, 403]) {
      const check = givenLoginCheck(undefined, undefined, undefined, async () => ({
        status,
        reason: 'authentication_error',
      }));
      expect(await check(museLogin()), String(status)).toBe('rejected');
    }
    for (const status of [429, 500, 503]) {
      const check = givenLoginCheck(undefined, undefined, undefined, async () => ({
        status,
        reason: null,
      }));
      expect(await check(museLogin()), String(status)).toBe('unreachable');
    }
    const failing = givenLoginCheck(undefined, undefined, undefined, async () => {
      throw new Error('ECONNRESET');
    });
    expect(await failing(museLogin())).toBe('unreachable');
  });
});
