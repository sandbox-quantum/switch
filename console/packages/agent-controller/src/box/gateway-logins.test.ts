import {
  GIVEN_LOGIN_KINDS,
  modelKeyLoginCredential,
  PROVIDER_RUNTIMES,
} from '@switch-console/agent-providers';
import { describe, expect, it } from 'vitest';
import type { GivenLogin } from '../sealed-logins';
import { fakeChatgptSignIn, fakeOpenCodeSignIn } from '../testing/chatgpt-sign-in';
import { ChatgptTokenCache, ChatgptTokens } from './chatgpt-tokens';
import {
  BOX_BROWSER_SIGN_IN,
  gatewayPlanFor,
  isOpenCodeGatewayAuth,
  type LoginCaches,
  VertexTokenCache,
  vertexUpstream,
} from './gateway-logins';
import { VertexTokens } from './vertex-tokens';

const ENDPOINT = 'http://127.0.0.1:41000';
const TOKEN = `swpg_${'a'.repeat(43)}`;

function login(fields: Partial<GivenLogin> & Pick<GivenLogin, 'kind' | 'credential'>): GivenLogin {
  return { status: 'connected', revision: '1', provider: 'claude', ...fields } as GivenLogin;
}

const VERTEX = JSON.stringify({
  v: 1,
  project: 'example-project',
  region: 'global',
  credentials: {
    type: 'authorized_user',
    client_id: 'c.apps.googleusercontent.com',
    client_secret: 's',
    refresh_token: 'r',
  },
});

/** Caches whose tokens never call Google or OpenAI. */
function quietCache(): LoginCaches {
  return { vertex: quietVertex(), chatgpt: quietChatgpt() };
}

function quietChatgpt(): ChatgptTokenCache {
  return new ChatgptTokenCache(
    (login) =>
      new ChatgptTokens(login, {
        save: null,
        log: { debug() {}, info() {}, warn() {}, error() {} },
        post: async () => ({ status: 500, body: null }),
      })
  );
}

const CODEX_SIGN_IN = fakeChatgptSignIn({ expMs: Date.now() + 3_600_000, refresh: 'rt-REAL' });
const OPENCODE_SIGN_IN = fakeOpenCodeSignIn({ expMs: Date.now() + 3_600_000, refresh: 'rt-REAL' });

function quietVertex(): VertexTokenCache {
  return new VertexTokenCache(
    () =>
      new VertexTokens(
        {
          type: 'authorized_user',
          client_id: 'c',
          client_secret: 's',
          refresh_token: 'r',
        } as never,
        { post: async () => ({ status: 200, body: { access_token: 'ya29.T', expires_in: 3600 } }) }
      )
  );
}

describe('the CLI never gets the login', () => {
  for (const [name, given] of [
    ['a Claude API key', login({ kind: 'api-key', credential: 'sk-ant-api03-REAL' })],
    ['a Claude setup-token', login({ kind: 'setup-token', credential: 'sk-ant-oat01-REAL' })],
    ['a Claude Vertex login', login({ kind: 'vertex', credential: VERTEX })],
    ['a Codex API key', login({ provider: 'codex', kind: 'api-key', credential: 'sk-proj-REAL' })],
    [
      'a Codex ChatGPT sign-in',
      login({ provider: 'codex', kind: 'auth-json', credential: CODEX_SIGN_IN }),
    ],
    [
      'an OpenCode ChatGPT sign-in',
      login({ provider: 'opencode', kind: 'auth-json', credential: OPENCODE_SIGN_IN }),
    ],
  ] as const) {
    it(`${name}: the environment holds the gateway and its token only`, () => {
      const plan = gatewayPlanFor(given, quietCache())!;
      expect(plan).not.toBeNull();
      const env = JSON.stringify(plan.env(ENDPOINT, TOKEN));
      expect(env).not.toContain('REAL');
      expect(env).not.toContain('refresh_token');
      expect(env).toContain(TOKEN);
      // Codex's base URL is in its configuration, which carries no token or login.
      const config = plan.codexConfig?.(ENDPOINT) ?? '';
      expect(env + config).toContain(ENDPOINT);
      expect(config).not.toContain('REAL');
      expect(config).not.toContain(TOKEN);
    });
  }
});

describe('a browser sign-in on a box', () => {
  it('is offered for every provider the box carries but OpenCode; the gateway fronts the logins two of them end with', () => {
    // OpenCode is given an OpenCode Go key on a box instead.
    expect([...BOX_BROWSER_SIGN_IN].sort()).toEqual([
      'antigravity',
      'claude',
      'codex',
      'cursor',
      'muse',
    ]);
    // What `claude setup-token` and `codex login --device-auth` end with.
    expect(
      gatewayPlanFor(login({ kind: 'setup-token', credential: 'sk-ant-oat01-x' }), quietCache())
    ).not.toBeNull();
    expect(
      gatewayPlanFor(
        login({ provider: 'codex', kind: 'auth-json', credential: CODEX_SIGN_IN }),
        quietCache()
      )
    ).not.toBeNull();
    // What `opencode auth login` with ChatGPT's device code ends with, given before: still fronted.
    expect(
      gatewayPlanFor(
        login({ provider: 'opencode', kind: 'auth-json', credential: OPENCODE_SIGN_IN }),
        quietCache()
      )
    ).not.toBeNull();
  });
});

describe('each login', () => {
  it('a Claude API key: the gateway adds x-api-key, the CLI uses ANTHROPIC_API_KEY', async () => {
    const plan = gatewayPlanFor(
      login({ kind: 'api-key', credential: 'sk-ant-api03-REAL' }),
      quietCache()
    )!;
    expect(plan.route.provider).toBe('anthropic');
    expect(await plan.route.credential()).toEqual({
      header: 'x-api-key',
      value: 'sk-ant-api03-REAL',
    });
    expect(plan.env(ENDPOINT, TOKEN)).toMatchObject({
      ANTHROPIC_BASE_URL: ENDPOINT,
      ANTHROPIC_API_KEY: TOKEN,
      CLAUDE_CODE_OAUTH_TOKEN: '',
      CLAUDE_CODE_USE_VERTEX: '',
    });
  });

  it('a Claude setup-token: the gateway adds a bearer, the CLI uses ANTHROPIC_AUTH_TOKEN', async () => {
    const plan = gatewayPlanFor(
      login({ kind: 'setup-token', credential: 'sk-ant-oat01-REAL' }),
      quietCache()
    )!;
    expect(await plan.route.credential()).toEqual({
      header: 'authorization',
      value: 'Bearer sk-ant-oat01-REAL',
    });
    expect(plan.env(ENDPOINT, TOKEN)).toMatchObject({
      ANTHROPIC_BASE_URL: ENDPOINT,
      ANTHROPIC_AUTH_TOKEN: TOKEN,
      ANTHROPIC_API_KEY: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
    });
  });

  it('a Claude Vertex login: Google tokens from the gateway, the token in the base URL, no key file', async () => {
    const plan = gatewayPlanFor(login({ kind: 'vertex', credential: VERTEX }), quietCache())!;
    expect(plan.route).toMatchObject({
      provider: 'vertex',
      upstream: 'https://aiplatform.googleapis.com',
      vertex: { project: 'example-project', region: 'global' },
    });
    expect(await plan.route.credential()).toEqual({
      header: 'authorization',
      value: 'Bearer ya29.T',
    });
    expect(plan.env(ENDPOINT, TOKEN)).toEqual({
      ANTHROPIC_API_KEY: '',
      ANTHROPIC_AUTH_TOKEN: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      GOOGLE_APPLICATION_CREDENTIALS: '',
      CLAUDE_CODE_USE_VERTEX: '1',
      CLAUDE_CODE_SKIP_VERTEX_AUTH: '1',
      ANTHROPIC_VERTEX_PROJECT_ID: 'example-project',
      CLOUD_ML_REGION: 'global',
      ANTHROPIC_VERTEX_BASE_URL: `${ENDPOINT}/t/${TOKEN}/v1`,
    });
  });

  it('a Codex API key: a provider on the gateway in its configuration, the token in OPENAI_API_KEY', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'codex', kind: 'api-key', credential: 'sk-proj-REAL' }),
      quietCache()
    )!;
    expect(plan.route.provider).toBe('openai');
    expect(await plan.route.credential()).toEqual({
      header: 'authorization',
      value: 'Bearer sk-proj-REAL',
    });
    expect(plan.env(ENDPOINT, TOKEN)).toEqual({ OPENAI_API_KEY: TOKEN, CODEX_API_KEY: '' });
    expect(plan.codexConfig!(ENDPOINT)).toBe(
      'model_provider = "switch_gateway"\n' +
        `model_providers.switch_gateway = { name = "Switch provider gateway", base_url = "${ENDPOINT}/v1", env_key = "OPENAI_API_KEY", wire_api = "responses" }\n`
    );
  });

  it('a Codex ChatGPT sign-in: the ChatGPT backend, with its access token and account', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'codex', kind: 'auth-json', credential: CODEX_SIGN_IN }),
      quietCache()
    )!;
    expect(plan.route.provider).toBe('chatgpt');
    expect(plan.route.upstream).toBe('https://chatgpt.com');
    expect(plan.route.rejected).toBeTypeOf('function');
    const credential = await plan.route.credential();
    expect(credential.value).toBe(`Bearer ${JSON.parse(CODEX_SIGN_IN).tokens.access_token}`);
    expect(credential.extra).toEqual({ 'chatgpt-account-id': 'acct-fake-0001' });
    expect(plan.env(ENDPOINT, TOKEN)).toEqual({ OPENAI_API_KEY: TOKEN, CODEX_API_KEY: '' });
    expect(plan.codexConfig!(ENDPOINT)).toContain(`base_url = "${ENDPOINT}/backend-api/codex"`);
  });

  it('an OpenCode ChatGPT sign-in: the ChatGPT backend, and OpenCode signed in to ChatGPT with the agent’s token at the gateway', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'opencode', kind: 'auth-json', credential: OPENCODE_SIGN_IN }),
      quietCache()
    )!;
    expect(plan.route.provider).toBe('chatgpt');
    expect(plan.route.upstream).toBe('https://chatgpt.com');
    expect(plan.route.rejected).toBeTypeOf('function');
    const credential = await plan.route.credential();
    expect(credential.value).toBe(`Bearer ${JSON.parse(OPENCODE_SIGN_IN).openai.access}`);
    expect(credential.extra).toEqual({ 'chatgpt-account-id': 'acct-fake-0001' });
    expect(plan.codexConfig).toBeUndefined();
    const env = plan.env(ENDPOINT, TOKEN);
    expect(JSON.parse(env.OPENCODE_CONFIG_CONTENT!)).toEqual({
      provider: { openai: { options: { baseURL: `${ENDPOINT}/backend-api/codex` } } },
      disabled_providers: ['opencode'],
    });
    const auth = JSON.parse(env.OPENCODE_AUTH_CONTENT!).openai;
    expect(auth).toMatchObject({ type: 'oauth', access: TOKEN, refresh: 'switch-gateway' });
    // Never renewed by OpenCode itself: it would call OpenAI with a placeholder.
    expect(auth.expires).toBeGreaterThan(Date.parse('2099-01-01'));
    const isToken = (value: string) => value.startsWith('swpg_');
    expect(isOpenCodeGatewayAuth(env.OPENCODE_AUTH_CONTENT!, isToken)).toBe(true);
    expect(isOpenCodeGatewayAuth(OPENCODE_SIGN_IN, isToken)).toBe(false);
  });

  it('an OpenCode Go key: opencode.ai, with OpenCode given the gateway as its opencode-go base URL and the agent’s token as its key', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'opencode', kind: 'api-key', credential: 'oc_sk_REAL' }),
      quietCache()
    )!;
    expect(plan.route.provider).toBe('opencode-go');
    expect(plan.route.upstream).toBe('https://opencode.ai');
    expect(plan.route.rejected).toBeUndefined();
    expect((await plan.route.credential()).value).toBe('oc_sk_REAL');
    expect(plan.codexConfig).toBeUndefined();
    const env = plan.env(ENDPOINT, TOKEN);
    expect(JSON.parse(env.OPENCODE_CONFIG_CONTENT!)).toEqual({
      provider: { 'opencode-go': { options: { baseURL: ENDPOINT } } },
      disabled_providers: ['opencode'],
    });
    expect(JSON.parse(env.OPENCODE_AUTH_CONTENT!)).toEqual({
      'opencode-go': { type: 'api', key: TOKEN },
    });
    expect(JSON.stringify(env)).not.toContain('oc_sk_REAL');
    const isToken = (value: string) => value.startsWith('swpg_');
    expect(isOpenCodeGatewayAuth(env.OPENCODE_AUTH_CONTENT!, isToken)).toBe(true);
    // The real key, or anything around the token beyond what the gateway gives, never crosses.
    expect(
      isOpenCodeGatewayAuth(
        JSON.stringify({ 'opencode-go': { type: 'api', key: 'oc_sk_REAL' } }),
        isToken
      )
    ).toBe(false);
    expect(
      isOpenCodeGatewayAuth(
        JSON.stringify({
          'opencode-go': { type: 'api', key: TOKEN },
          openai: { type: 'api', key: 'sk-x' },
        }),
        isToken
      )
    ).toBe(false);
  });

  it('a Goose model key: the gateway calls Anthropic or OpenAI, Goose is pointed at the gateway with the token', async () => {
    const anthropic = gatewayPlanFor(
      login({
        provider: 'goose',
        kind: 'model-key',
        credential: modelKeyLoginCredential({
          provider: 'anthropic',
          key: 'sk-ant-api03-REAL',
          model: 'claude-sonnet-5',
        }),
      }),
      quietCache()
    )!;
    expect(anthropic.route.provider).toBe('anthropic');
    expect(await anthropic.route.credential()).toEqual({
      header: 'x-api-key',
      value: 'sk-ant-api03-REAL',
    });
    expect(anthropic.env(ENDPOINT, TOKEN)).toEqual({
      GOOSE_PROVIDER: 'anthropic',
      GOOSE_MODEL: 'claude-sonnet-5',
      GOOSE_DISABLE_KEYRING: '1',
      ANTHROPIC_API_KEY: TOKEN,
      ANTHROPIC_HOST: ENDPOINT,
    });
    const openai = gatewayPlanFor(
      login({
        provider: 'goose',
        kind: 'model-key',
        credential: modelKeyLoginCredential({
          provider: 'openai',
          key: 'sk-proj-REAL',
          model: 'gpt-5',
        }),
      }),
      quietCache()
    )!;
    expect(openai.route.provider).toBe('openai');
    expect(await openai.route.credential()).toEqual({
      header: 'authorization',
      value: 'Bearer sk-proj-REAL',
    });
    expect(openai.env(ENDPOINT, TOKEN)).toMatchObject({
      GOOSE_PROVIDER: 'openai',
      OPENAI_API_KEY: TOKEN,
      OPENAI_HOST: ENDPOINT,
      OPENAI_BASE_PATH: 'v1/chat/completions',
    });
    expect(JSON.stringify(openai.env(ENDPOINT, TOKEN))).not.toContain('REAL');
  });

  it('a Qwen Code model key: its own endpoint variable on the gateway, the token as its key', () => {
    const plan = gatewayPlanFor(
      login({
        provider: 'qwen',
        kind: 'model-key',
        credential: modelKeyLoginCredential({ provider: 'openai', key: 'sk-proj-REAL' }),
      }),
      quietCache()
    )!;
    expect(plan.env(ENDPOINT, TOKEN)).toEqual({
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: TOKEN,
      OPENAI_BASE_URL: `${ENDPOINT}/v1`,
    });
  });

  it('a Pi model key: the gateway calls Anthropic or OpenAI, and Pi gets the gateway as that provider’s base URL through the Switch extension', async () => {
    const piLogin = (provider: 'anthropic' | 'openai', key: string) =>
      login({
        provider: 'pi',
        kind: 'model-key',
        credential: modelKeyLoginCredential({ provider, key, model: 'some-model' }),
      });
    const anthropic = gatewayPlanFor(piLogin('anthropic', 'sk-ant-api03-REAL'), quietCache())!;
    expect(await anthropic.route.credential()).toEqual({
      header: 'x-api-key',
      value: 'sk-ant-api03-REAL',
    });
    expect(anthropic.env(ENDPOINT, TOKEN)).toMatchObject({
      ANTHROPIC_API_KEY: TOKEN,
      OPENAI_API_KEY: '',
      SWITCH_PI_ANTHROPIC_BASE_URL: ENDPOINT,
      SWITCH_PI_OPENAI_BASE_URL: '',
      SWITCH_PI_LOGIN_MODEL: 'anthropic/some-model',
    });
    const openai = gatewayPlanFor(piLogin('openai', 'sk-proj-REAL'), quietCache())!;
    expect(openai.route.provider).toBe('openai');
    expect(openai.env(ENDPOINT, TOKEN)).toMatchObject({
      OPENAI_API_KEY: TOKEN,
      SWITCH_PI_OPENAI_BASE_URL: `${ENDPOINT}/v1`,
    });
    for (const plan of [anthropic, openai])
      expect(JSON.stringify(plan.env(ENDPOINT, TOKEN))).not.toContain('REAL');
  });

  it('a model key the gateway does not front: another model provider, an endpoint of its own, a CLI it cannot point', () => {
    const modelKey = (provider: string, fields: Record<string, string>) =>
      login({
        provider,
        kind: 'model-key',
        credential: modelKeyLoginCredential({ key: 'k', model: 'm', ...fields } as never),
      });
    expect(gatewayPlanFor(modelKey('goose', { provider: 'google' }), quietCache())).toBeNull();
    expect(
      gatewayPlanFor(
        modelKey('goose', { provider: 'openai', baseUrl: 'https://llm.example.test/v1' }),
        quietCache()
      )
    ).toBeNull();
    expect(
      gatewayPlanFor(
        modelKey('pi', { provider: 'amazon-bedrock', region: 'eu-central-1' }),
        quietCache()
      )
    ).toBeNull();
  });

  it('a login the gateway can’t front is not gateway-backed', () => {
    expect(
      gatewayPlanFor(login({ provider: 'cursor', kind: 'api-key', credential: 'k' }), quietCache())
    ).toBeNull();
    // A Codex sign-in file holding no ChatGPT sign-in: an API key, another issuer, not JSON.
    const issuer = JSON.parse(CODEX_SIGN_IN);
    issuer.tokens.oauth_provenance = { issuer: 'https://login.example.com', client_id: 'x' };
    for (const credential of [
      '{}',
      JSON.stringify({ OPENAI_API_KEY: 'sk-proj-x', tokens: null }),
      JSON.stringify(issuer),
      'not json',
    ])
      expect(
        gatewayPlanFor(login({ provider: 'codex', kind: 'auth-json', credential }), quietCache())
      ).toBeNull();
    expect(
      gatewayPlanFor(
        login({ provider: 'antigravity', kind: 'auth-json', credential: '{}' }),
        quietCache()
      )
    ).toBeNull();
    // An OpenCode sign-in file with an API key in it, or a console login, isn't a ChatGPT sign-in.
    for (const credential of [
      JSON.stringify({ openai: { type: 'api', key: 'sk-proj-x' } }),
      JSON.stringify({ format: 'switch-opencode-console-v1' }),
    ])
      expect(
        gatewayPlanFor(login({ provider: 'opencode', kind: 'auth-json', credential }), quietCache())
      ).toBeNull();
  });
});

describe('Vertex token cache', () => {
  it('shares one minter per login revision, and drops older revisions', () => {
    let made = 0;
    const cache = new VertexTokenCache(() => {
      made += 1;
      return new VertexTokens({
        type: 'authorized_user',
        client_id: 'c',
        client_secret: 's',
        refresh_token: 'r',
      } as never);
    });
    const one = login({ kind: 'vertex', credential: VERTEX, revision: '1' });
    expect(cache.for(one)).toBe(cache.for(one));
    expect(made).toBe(1);
    const two = login({ kind: 'vertex', credential: VERTEX, revision: '2' });
    const second = cache.for(two);
    expect(made).toBe(2);
    expect(cache.for(two)).toBe(second);
    cache.forget('claude');
    cache.for(two);
    expect(made).toBe(3);
  });

  it('uses the regional Vertex host outside global', () => {
    expect(vertexUpstream('example-project', 'us-east5')).toBe(
      'https://us-east5-aiplatform.googleapis.com'
    );
    expect(vertexUpstream('example-project', 'global')).toBe('https://aiplatform.googleapis.com');
  });

  it('a region with no Vertex host of its own is not fronted', () => {
    expect(vertexUpstream('example-project', 'attacker.example#')).toBeNull();
    expect(vertexUpstream('example-project', 'evil')).toBeNull();
    const odd = JSON.parse(VERTEX) as Record<string, unknown>;
    odd.region = 'evil';
    expect(
      gatewayPlanFor(login({ kind: 'vertex', credential: JSON.stringify(odd) }), quietCache())
    ).toBeNull();
  });
});

describe("each box provider's logins", () => {
  /** A login of `kind` for `provider` that the gateway would front, if it fronts that kind at all. */
  function sample(provider: string, kind: GivenLogin['kind']): GivenLogin {
    const credential =
      kind === 'model-key'
        ? modelKeyLoginCredential({ provider: 'anthropic', key: 'given-key', model: 'm' })
        : kind === 'vertex'
          ? VERTEX
          : kind === 'auth-json'
            ? provider === 'opencode'
              ? OPENCODE_SIGN_IN
              : CODEX_SIGN_IN
            : 'given-credential';
    return login({ provider, kind, credential });
  }

  it("are fronted by the gateway where the runtime's box says so, and only there", () => {
    for (const { id, box } of PROVIDER_RUNTIMES)
      for (const kind of GIVEN_LOGIN_KINDS) {
        const plan = gatewayPlanFor(sample(id, kind), quietCache());
        if (box?.login === 'gateway' && box.loginKinds.includes(kind))
          expect(plan, `${id} ${kind}`).not.toBeNull();
        if (box?.login !== 'gateway') expect(plan, `${id} ${kind}`).toBeNull();
      }
  });
});
