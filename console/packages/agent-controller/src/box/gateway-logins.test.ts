import {
  ANTIGRAVITY_GATEWAY_MODELS,
  ANTIGRAVITY_GATEWAY_TIERS,
  bedrockLoginCredential,
  boxLoginMode,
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
import { credentialsCrossing } from './launcher-runner';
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

/** A throwaway service account's shape: nothing in it signs anything. */
const SERVICE_ACCOUNT = JSON.stringify({
  type: 'service_account',
  client_email: 'switch-test@example-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
});

const VERTEX_MODEL_KEY = modelKeyLoginCredential({
  provider: 'vertex',
  key: SERVICE_ACCOUNT,
  project: 'example-project',
  region: 'europe-west1',
  model: 'gemini-2.5-pro',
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
    [
      'an Antigravity Vertex login',
      login({ provider: 'antigravity', kind: 'vertex', credential: VERTEX }),
    ],
    ['a Codex API key', login({ provider: 'codex', kind: 'api-key', credential: 'sk-proj-REAL' })],
    [
      'a Codex ChatGPT sign-in',
      login({ provider: 'codex', kind: 'auth-json', credential: CODEX_SIGN_IN }),
    ],
    [
      'an OpenCode ChatGPT sign-in',
      login({ provider: 'opencode', kind: 'auth-json', credential: OPENCODE_SIGN_IN }),
    ],
    ['a Muse API key', login({ provider: 'muse', kind: 'api-key', credential: 'LLM-REAL-MUSE' })],
    [
      'a Pi ChatGPT sign-in',
      login({ provider: 'pi', kind: 'auth-json', credential: CODEX_SIGN_IN }),
    ],
    [
      'a Cline ChatGPT sign-in',
      login({ provider: 'cline', kind: 'auth-json', credential: CODEX_SIGN_IN }),
    ],
    ['a Pi OpenCode Go key', login({ provider: 'pi', kind: 'api-key', credential: 'oc-REAL' })],
    [
      'an Antigravity Gemini API key',
      login({ provider: 'antigravity', kind: 'api-key', credential: 'AIza-REAL' }),
    ],
    [
      'a DeepSeek API key',
      login({ provider: 'deepseek-harness', kind: 'api-key', credential: 'sk-REAL-DEEPSEEK' }),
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
  it('is offered for the providers whose box says so; the gateway fronts the logins four of them end with', () => {
    // OpenCode is given an OpenCode Go key on a box instead; Copilot's device
    // sign-in ends in a token its agents hold (`kept-logins.ts`).
    expect([...BOX_BROWSER_SIGN_IN].sort()).toEqual([
      'antigravity',
      'claude',
      'cline',
      'codex',
      'copilot',
      'cursor',
      'muse',
      'pi',
      'qwen',
    ]);
    // What Pi's and Cline's sign-in ends with: Codex's ChatGPT sign-in.
    for (const provider of ['pi', 'cline'])
      expect(
        gatewayPlanFor(
          login({ provider, kind: 'auth-json', credential: CODEX_SIGN_IN }),
          quietCache()
        )
      ).not.toBeNull();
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
  it('a Muse API key: the gateway holds META_API_KEY and points muse serve at the gateway', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'muse', kind: 'api-key', credential: 'LLM-REAL-MUSE' }),
      quietCache()
    )!;
    expect(plan).not.toBeNull();
    expect(plan.route.provider).toBe('muse');
    expect(plan.route.upstream).toBe('https://api.meta.ai');
    expect(await plan.route.credential()).toEqual({
      header: 'authorization',
      value: 'LLM-REAL-MUSE',
    });
    expect(plan.env(ENDPOINT, TOKEN)).toEqual({
      META_API_KEY: TOKEN,
      SWITCH_MUSE_BASE_URL: `${ENDPOINT}/v1`,
    });
  });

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
    expect(plan.route.anthropicBetas).toBeUndefined();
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
    // Anthropic takes the setup token only with this flag, which Claude Code
    // sends for CLAUDE_CODE_OAUTH_TOKEN but not for ANTHROPIC_AUTH_TOKEN.
    expect(plan.route.anthropicBetas).toEqual(['oauth-2025-04-20']);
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
      CLAUDE_CODE_USE_BEDROCK: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
      CLAUDE_CODE_USE_VERTEX: '1',
      CLAUDE_CODE_SKIP_VERTEX_AUTH: '1',
      ANTHROPIC_VERTEX_PROJECT_ID: 'example-project',
      CLOUD_ML_REGION: 'global',
      ANTHROPIC_VERTEX_BASE_URL: `${ENDPOINT}/t/${TOKEN}/v1`,
    });
  });

  it('an Antigravity Vertex login: agy in its gateway mode, on Switch’s models, Google tokens from the gateway', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'antigravity', kind: 'vertex', credential: VERTEX }),
      quietCache()
    )!;
    expect(plan.route).toMatchObject({
      provider: 'vertex',
      upstream: 'https://aiplatform.googleapis.com',
      vertex: { project: 'example-project', region: 'global' },
    });
    expect(await plan.route.credential()).toEqual({
      header: 'authorization',
      value: 'Bearer ya29.T',
    });
    const env = plan.env(ENDPOINT, TOKEN);
    expect(env).toEqual({
      GEMINI_API_KEY: '',
      AGY_ADC_AUTH: '',
      GOOGLE_APPLICATION_CREDENTIALS: '',
      AGY_LLM_GATEWAY_URL: ENDPOINT,
      AGY_LLM_GATEWAY_API_KEY: TOKEN,
      AGY_LLM_GATEWAY_WIRE_PROTOCOL: 'genai',
      AGY_LLM_GATEWAY_MODELS: ANTIGRAVITY_GATEWAY_MODELS.join(','),
      AGY_LLM_GATEWAY_TIER_FLASH_LITE: ANTIGRAVITY_GATEWAY_TIERS.flashLite,
      AGY_LLM_GATEWAY_TIER_FLASH: ANTIGRAVITY_GATEWAY_TIERS.flash,
      AGY_LLM_GATEWAY_TIER_PRO: ANTIGRAVITY_GATEWAY_TIERS.pro,
    });
    // Only a gateway token crosses into the agents' container.
    expect(credentialsCrossing(env)).toEqual([]);
    expect(
      credentialsCrossing({ ...env, AGY_LLM_GATEWAY_API_KEY: 'ya29.a-real-google-token' })
    ).toEqual(['AGY_LLM_GATEWAY_API_KEY']);
    // Nothing in it depends on the project, so a login on another project swaps in place.
    expect(plan.shape).toBeUndefined();
  });

  it('an Antigravity Vertex login outside global is not fronted: Vertex serves its models only there', () => {
    for (const region of ['us-east5', 'europe-west1', 'us-central1']) {
      const regional = JSON.parse(VERTEX) as Record<string, unknown>;
      regional.region = region;
      const given = login({
        provider: 'antigravity',
        kind: 'vertex',
        credential: JSON.stringify(regional),
      });
      expect(gatewayPlanFor(given, quietCache()), region).toBeNull();
      // Claude Code's is, on the region's own host.
      expect(gatewayPlanFor({ ...given, provider: 'claude' }, quietCache()), region).not.toBeNull();
    }
  });

  it('an Antigravity Gemini API key: agy in the same gateway mode, the key with the gateway for the Gemini API', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'antigravity', kind: 'api-key', credential: 'AIza-given' }),
      quietCache()
    )!;
    expect(plan.route).toMatchObject({
      provider: 'gemini',
      upstream: 'https://generativelanguage.googleapis.com',
    });
    expect(plan.route.vertex).toBeUndefined();
    // The bare key: each Gemini route says which header it goes in.
    expect(await plan.route.credential()).toEqual({ header: 'authorization', value: 'AIza-given' });
    const env = plan.env(ENDPOINT, TOKEN);
    const vertex = gatewayPlanFor(
      login({ provider: 'antigravity', kind: 'vertex', credential: VERTEX }),
      quietCache()
    )!;
    // The environment of its Vertex AI login: the same models, tiers and wire protocol.
    expect(env).toEqual(vertex.env(ENDPOINT, TOKEN));
    expect(env.AGY_LLM_GATEWAY_API_KEY).toBe(TOKEN);
    expect(env.GEMINI_API_KEY).toBe('');
    expect(credentialsCrossing(env)).toEqual([]);
  });

  it('a Pi ChatGPT sign-in: the ChatGPT backend as Codex’s, Pi’s ChatGPT provider at the gateway with the token in its base URL', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'pi', kind: 'auth-json', credential: CODEX_SIGN_IN }),
      quietCache()
    )!;
    expect(plan.route).toMatchObject({ provider: 'chatgpt', upstream: 'https://chatgpt.com' });
    expect(plan.route.rejected).toBeTypeOf('function');
    const env = plan.env(ENDPOINT, TOKEN);
    expect(env).toMatchObject({
      SWITCH_PI_OPENAI_CODEX_BASE_URL: `${ENDPOINT}/t/${TOKEN}/backend-api`,
      SWITCH_PI_LOGIN_PROVIDER: 'openai-codex',
      SWITCH_PI_LOGIN_MODEL: '',
      OPENCODE_API_KEY: '',
      ANTHROPIC_API_KEY: '',
      OPENAI_API_KEY: '',
    });
    // Every other provider's base URL blank, so none of them takes the call.
    expect(env.SWITCH_PI_OPENAI_BASE_URL).toBe('');
    expect(credentialsCrossing(env)).toEqual([]);
  });

  it('a Cline ChatGPT sign-in: the ChatGPT backend as Codex’s, Cline’s openai-codex provider at the gateway, the token as its key', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'cline', kind: 'auth-json', credential: CODEX_SIGN_IN }),
      quietCache()
    )!;
    expect(plan.route).toMatchObject({ provider: 'chatgpt', upstream: 'https://chatgpt.com' });
    const env = plan.env(ENDPOINT, TOKEN);
    expect(env).toMatchObject({
      CLINE_API_KEY: TOKEN,
      CLINE_PROVIDER: 'openai-codex',
      CLINE_MODEL: '',
    });
    // Its settings name no sign-in of Cline's own, so Cline never renews one.
    expect(JSON.parse(env.SWITCH_CLINE_PROVIDER_SETTINGS!)).toEqual({
      provider: 'openai-codex',
      baseUrl: `${ENDPOINT}/backend-api/codex`,
    });
    expect(credentialsCrossing(env)).toEqual([]);
  });

  it('a ChatGPT sign-in file holding anything else is not fronted for Pi or Cline', () => {
    const notChatgpt = JSON.stringify({ OPENAI_API_KEY: 'sk-REAL' });
    for (const provider of ['pi', 'cline'])
      expect(
        gatewayPlanFor(
          login({ provider, kind: 'auth-json', credential: notChatgpt }),
          quietCache()
        ),
        provider
      ).toBeNull();
  });

  it('a Pi OpenCode Go key: opencode.ai, with Pi’s opencode-go provider at the gateway and the token as its key', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'pi', kind: 'api-key', credential: 'oc-given' }),
      quietCache()
    )!;
    expect(plan.route).toMatchObject({ provider: 'opencode-go', upstream: 'https://opencode.ai' });
    expect(await plan.route.credential()).toEqual({ header: 'authorization', value: 'oc-given' });
    const env = plan.env(ENDPOINT, TOKEN);
    expect(env).toMatchObject({
      SWITCH_PI_OPENCODE_GO_BASE_URL: ENDPOINT,
      OPENCODE_API_KEY: TOKEN,
      SWITCH_PI_LOGIN_PROVIDER: 'opencode-go',
      SWITCH_PI_LOGIN_MODEL: 'opencode-go/kimi-k3.1-pro',
      SWITCH_PI_OPENAI_CODEX_BASE_URL: '',
    });
    expect(credentialsCrossing(env)).toEqual([]);
  });

  it('a DeepSeek API key: DeepSeek’s API with the key, dsh pointed at the gateway as DeepSeek', async () => {
    const plan = gatewayPlanFor(
      login({ provider: 'deepseek-harness', kind: 'api-key', credential: 'sk-REAL' }),
      quietCache()
    )!;
    expect(plan.route.provider).toBe('deepseek');
    expect(plan.route.upstream).toBe('https://api.deepseek.com');
    expect((await plan.route.credential()).value).toBe('sk-REAL');
    expect(plan.env(ENDPOINT, TOKEN)).toMatchObject({
      DEEPSEEK_API_KEY: TOKEN,
      DEEPSEEK_BASE_URL: `${ENDPOINT}/anthropic`,
      DEEPSEEK_SEARCH_BASE_URL: `${ENDPOINT}/anthropic/v1`,
      SWITCH_DSH_LOGIN_ROUTE: '',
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

  it('a Qwen Code model key: its own endpoint variable on the gateway, the token as its key, its auth type and a model', () => {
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
      GEMINI_API_KEY: '',
      OPENAI_API_KEY: TOKEN,
      OPENAI_BASE_URL: `${ENDPOINT}/v1`,
      // Without a model Qwen won't take the key from its environment.
      OPENAI_MODEL: 'gpt-5',
      SWITCH_QWEN_AUTH_TYPE: 'openai',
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
    // Vertex AI: Goose calls the region's host itself; Qwen and Cline would need a token exchange.
    for (const cli of ['goose', 'qwen', 'cline'])
      expect(
        gatewayPlanFor(
          login({ provider: cli, kind: 'model-key', credential: VERTEX_MODEL_KEY }),
          quietCache()
        ),
        cli
      ).toBeNull();
    expect(
      gatewayPlanFor(
        modelKey('goose', { provider: 'openai', baseUrl: 'https://llm.example.test/v1' }),
        quietCache()
      )
    ).toBeNull();
    // Qwen reaches Bedrock only through Mantle, which doesn't run in every region.
    expect(
      gatewayPlanFor(
        modelKey('qwen', { provider: 'amazon-bedrock', region: 'eu-central-2' }),
        quietCache()
      )
    ).toBeNull();
    // A region Bedrock doesn't run in.
    expect(
      gatewayPlanFor(
        modelKey('pi', { provider: 'amazon-bedrock', region: 'eu-nowhere-9' }),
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

  it('keeps Antigravity’s and Claude Code’s apart: withdrawing one forgets only its tokens', () => {
    const made: string[] = [];
    const cache = new VertexTokenCache((given) => {
      made.push(given.provider);
      return new VertexTokens({
        type: 'authorized_user',
        client_id: 'c',
        client_secret: 's',
        refresh_token: 'r',
      } as never);
    });
    const claude = login({ kind: 'vertex', credential: VERTEX });
    const antigravity = login({ provider: 'antigravity', kind: 'vertex', credential: VERTEX });
    const claudeTokens = cache.for(claude);
    const antigravityTokens = cache.for(antigravity);
    expect(antigravityTokens).not.toBe(claudeTokens);
    cache.forget('antigravity');
    expect(cache.for(claude)).toBe(claudeTokens);
    expect(cache.for(antigravity)).not.toBe(antigravityTokens);
    expect(made).toEqual(['claude', 'antigravity', 'antigravity']);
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
        : kind === 'bedrock'
          ? bedrockLoginCredential({ key: 'given-key', region: 'eu-central-1' })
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
        const fronted =
          box !== null && box.loginKinds.includes(kind) && boxLoginMode(box, kind) === 'gateway';
        if (fronted) expect(plan, `${id} ${kind}`).not.toBeNull();
        if (!box || boxLoginMode(box, kind) !== 'gateway') expect(plan, `${id} ${kind}`).toBeNull();
      }
  });
});

describe('a model provider key on a box, for every CLI and model provider it fronts', () => {
  const KEY_OF = (provider: string) => `${provider}-KEY-REAL-not-a-secret`;
  const ROOT = '/data/agents/agent-1/state';

  /** A model key login for `cli` on `provider` the way the form makes it, with its own fake key. */
  function modelKeyFor(cli: string, provider: string): GivenLogin {
    const credential =
      provider === 'vertex'
        ? VERTEX_MODEL_KEY
        : modelKeyLoginCredential({
            provider,
            key: KEY_OF(provider),
            model: provider === 'amazon-bedrock' ? 'eu.anthropic.claude-sonnet-5' : 'some-model',
            ...(provider === 'amazon-bedrock' ? { region: 'eu-west-1' } : {}),
          });
    return login({ provider: cli, kind: 'model-key', credential });
  }

  const cases = PROVIDER_RUNTIMES.flatMap(({ id, box }) =>
    box && box.loginKinds.includes('model-key')
      ? box.modelProviders.map((provider) => [id, provider] as const)
      : []
  );

  it('covers the verified matrix', () => {
    expect(cases.map(([cli, provider]) => `${cli}:${provider}`).sort()).toEqual(
      [
        ...['anthropic', 'openai', 'google', 'amazon-bedrock', 'xai', 'openrouter', 'groq'].flatMap(
          (provider) => ['goose', 'qwen', 'cline'].map((cli) => `${cli}:${provider}`)
        ),
        ...[
          'anthropic',
          'openai',
          'google',
          'vertex',
          'amazon-bedrock',
          'xai',
          'openrouter',
          'groq',
        ].flatMap((provider) => ['pi', 'junie'].map((cli) => `${cli}:${provider}`)),
        ...['anthropic', 'openrouter', 'amazon-bedrock', 'vertex'].map(
          (provider) => `opencode:${provider}`
        ),
        ...['anthropic', 'openai', 'amazon-bedrock'].flatMap((provider) =>
          ['mistral-vibe', 'deepseek-harness', 'hermes'].map((cli) => `${cli}:${provider}`)
        ),
      ].sort()
    );
  });

  it.each(cases)(
    '%s on %s: the gateway adds the key; the env and files hold the token, never the key',
    async (cli, provider) => {
      const plan = gatewayPlanFor(modelKeyFor(cli, provider), quietCache())!;
      expect(plan, `${cli} ${provider}`).not.toBeNull();
      const env = plan.env(ENDPOINT, TOKEN, ROOT);
      const text = JSON.stringify(env);
      expect(text).not.toContain('REAL');
      expect(text).not.toContain('PRIVATE KEY');
      expect(text).toContain(TOKEN);
      expect(text).toContain(ENDPOINT);
      const credential = await plan.route.credential();
      if (provider === 'vertex') expect(credential.value).toBe('Bearer ya29.T');
      else expect(credential.value).toContain(KEY_OF(provider));
    }
  );

  it.each(cases)(
    '%s on %s: crosses into a split box’s agents container (no credential but the token)',
    (cli, provider) => {
      const plan = gatewayPlanFor(modelKeyFor(cli, provider), quietCache())!;
      expect(credentialsCrossing(plan.env(ENDPOINT, TOKEN, ROOT))).toEqual([]);
      // A real key in any of them would be refused.
      expect(
        credentialsCrossing({ ...plan.env(ENDPOINT, TOKEN, ROOT), AWS_REGION: 'AKIA-REAL' })
      ).toEqual(['AWS_REGION']);
    }
  );

  it('routes each model provider to its own upstream, bound to its region and project', () => {
    const route = (cli: string, provider: string) =>
      gatewayPlanFor(modelKeyFor(cli, provider), quietCache())!.route;
    expect(route('goose', 'google').provider).toBe('gemini');
    expect(route('goose', 'xai').upstream).toBe('https://api.x.ai');
    expect(route('goose', 'groq').upstream).toBe('https://api.groq.com');
    expect(route('cline', 'openrouter').upstream).toBe('https://openrouter.ai');
    expect(route('pi', 'amazon-bedrock')).toMatchObject({
      provider: 'bedrock',
      upstream: 'https://bedrock-runtime.eu-west-1.amazonaws.com',
      bedrock: { region: 'eu-west-1' },
    });
    // Qwen has no Bedrock client: Mantle's Anthropic API, in the same region.
    expect(route('qwen', 'amazon-bedrock')).toMatchObject({
      provider: 'bedrock-mantle',
      upstream: 'https://bedrock-mantle.eu-west-1.api.aws',
      bedrock: { region: 'eu-west-1' },
    });
    expect(route('opencode', 'amazon-bedrock')).toMatchObject({
      provider: 'bedrock',
      upstream: 'https://bedrock-runtime.eu-west-1.amazonaws.com',
    });
    expect(route('opencode', 'anthropic')).toMatchObject({
      provider: 'anthropic',
      upstream: 'https://api.anthropic.com',
    });
    expect(route('opencode', 'vertex')).toMatchObject({
      provider: 'vertex',
      vertex: { project: 'example-project', region: 'europe-west1' },
    });
    // Junie re-picks its tools after a steer: Bedrock drops a thinking block
    // bound to the old list rather than refusing the rest of the conversation.
    expect(route('junie', 'amazon-bedrock')).toMatchObject({
      provider: 'bedrock',
      upstream: 'https://bedrock-runtime.eu-west-1.amazonaws.com',
      bedrock: { region: 'eu-west-1', dropMismatchedThinking: true },
    });
    expect(route('pi', 'amazon-bedrock').bedrock).not.toHaveProperty('dropMismatchedThinking');
    expect(route('junie', 'vertex')).toMatchObject({
      provider: 'vertex',
      upstream: 'https://europe-west1-aiplatform.googleapis.com',
      vertex: { project: 'example-project', region: 'europe-west1' },
    });
  });

  it('points each CLI at the gateway as the matrix says', () => {
    const env = (cli: string, provider: string) =>
      gatewayPlanFor(modelKeyFor(cli, provider), quietCache())!.env(ENDPOINT, TOKEN, ROOT);
    // Goose: Gemini is its `google` provider; Groq goes through its OpenAI provider.
    expect(env('goose', 'google')).toMatchObject({
      GOOSE_PROVIDER: 'google',
      GOOGLE_API_KEY: TOKEN,
      GOOGLE_HOST: ENDPOINT,
    });
    expect(env('goose', 'groq')).toMatchObject({
      GOOSE_PROVIDER: 'openai',
      OPENAI_API_KEY: TOKEN,
      OPENAI_HOST: ENDPOINT,
      OPENAI_BASE_PATH: 'openai/v1/chat/completions',
    });
    expect(env('goose', 'xai')).toMatchObject({ XAI_HOST: `${ENDPOINT}/v1`, XAI_API_KEY: TOKEN });
    expect(env('goose', 'amazon-bedrock')).toMatchObject({
      GOOSE_PROVIDER: 'aws_bedrock',
      AWS_BEARER_TOKEN_BEDROCK: TOKEN,
      AWS_REGION: 'eu-west-1',
      AWS_ENDPOINT_URL_BEDROCK_RUNTIME: ENDPOINT,
    });
    // Pi: each through its own provider, at the base URL its SDK takes.
    expect(env('pi', 'google')).toMatchObject({
      SWITCH_PI_GOOGLE_BASE_URL: `${ENDPOINT}/v1beta`,
      GEMINI_API_KEY: TOKEN,
      SWITCH_PI_LOGIN_MODEL: 'google/some-model',
    });
    expect(env('pi', 'vertex')).toMatchObject({
      SWITCH_PI_GOOGLE_VERTEX_BASE_URL: ENDPOINT,
      GOOGLE_CLOUD_API_KEY: TOKEN,
      GOOGLE_CLOUD_PROJECT: 'example-project',
      GOOGLE_CLOUD_LOCATION: 'europe-west1',
      SWITCH_PI_LOGIN_MODEL: 'google-vertex/gemini-2.5-pro',
      SWITCH_PI_LOGIN_PROVIDER: 'google-vertex',
    });
    expect(env('pi', 'amazon-bedrock')).toMatchObject({
      SWITCH_PI_AMAZON_BEDROCK_BASE_URL: ENDPOINT,
      AWS_BEARER_TOKEN_BEDROCK: TOKEN,
      AWS_BEDROCK_FORCE_HTTP1: '1',
    });
    expect(env('pi', 'groq')).toMatchObject({ SWITCH_PI_GROQ_BASE_URL: `${ENDPOINT}/openai/v1` });
    expect(env('pi', 'openrouter')).toMatchObject({
      SWITCH_PI_OPENROUTER_BASE_URL: `${ENDPOINT}/api/v1`,
    });
    // Qwen: OpenAI-compatible at each path, Gemini through its own client, Bedrock as Mantle.
    expect(env('qwen', 'groq')).toMatchObject({
      OPENAI_API_KEY: TOKEN,
      OPENAI_BASE_URL: `${ENDPOINT}/openai/v1`,
      OPENAI_MODEL: 'some-model',
      ANTHROPIC_API_KEY: '',
    });
    expect(env('qwen', 'google')).toMatchObject({
      GEMINI_API_KEY: TOKEN,
      GOOGLE_GEMINI_BASE_URL: ENDPOINT,
      GEMINI_MODEL: 'some-model',
    });
    expect(env('qwen', 'amazon-bedrock')).toMatchObject({
      ANTHROPIC_API_KEY: TOKEN,
      ANTHROPIC_BASE_URL: `${ENDPOINT}/anthropic`,
      ANTHROPIC_MODEL: 'anthropic.claude-sonnet-5',
    });
    // With no model, a Claude model Mantle serves: none of the 5.5 models is there.
    expect(
      gatewayPlanFor(
        login({
          provider: 'qwen',
          kind: 'model-key',
          credential: modelKeyLoginCredential({
            provider: 'amazon-bedrock',
            key: KEY_OF('amazon-bedrock'),
            region: 'eu-west-1',
          }),
        }),
        quietCache()
      )!.env(ENDPOINT, TOKEN, ROOT).ANTHROPIC_MODEL
    ).toBe('anthropic.claude-sonnet-5');
    // Cline: its provider settings, which hold the gateway and never a key.
    const cline = env('cline', 'amazon-bedrock');
    expect(cline).toMatchObject({ CLINE_PROVIDER: 'bedrock', CLINE_API_KEY: TOKEN });
    expect(JSON.parse(cline.SWITCH_CLINE_PROVIDER_SETTINGS!)).toEqual({
      provider: 'bedrock',
      model: 'eu.anthropic.claude-sonnet-5',
      aws: { authentication: 'api-key', region: 'eu-west-1', endpoint: ENDPOINT },
    });
    expect(JSON.parse(env('cline', 'groq').SWITCH_CLINE_PROVIDER_SETTINGS!)).toMatchObject({
      provider: 'groq',
      baseUrl: `${ENDPOINT}/openai/v1`,
    });
    // Junie: a model profile at the gateway in the agent's own home, never a built-in provider's key.
    const junie = env('junie', 'anthropic');
    expect(junie).toMatchObject({
      JUNIE_API_KEY: '',
      JUNIE_HOME: `${ROOT}/junie-home`,
      JUNIE_LITELLM_API_KEY: TOKEN,
      JUNIE_MODEL: 'custom:switch',
    });
    // No built-in provider's key (`JUNIE_<PROVIDER>_API_KEY`): only the one the profile names.
    expect(Object.keys(junie).filter((name) => /^JUNIE_[A-Z]+_API_KEY$/.test(name))).toEqual([
      'JUNIE_LITELLM_API_KEY',
    ]);
    expect(junie.JUNIE_LLM_PROVIDER).toBeUndefined();
    expect(JSON.parse(junie.SWITCH_JUNIE_MODEL_PROFILE!)).toMatchObject({
      apiType: 'Anthropic',
      baseUrl: `${ENDPOINT}/v1/messages`,
      apiKey: '${JUNIE_LITELLM_API_KEY}',
    });
    expect(JSON.parse(env('junie', 'vertex').SWITCH_JUNIE_MODEL_PROFILE!)).toMatchObject({
      apiType: 'Google',
      baseUrl: `${ENDPOINT}/t/${TOKEN}/v1/projects/example-project/locations/europe-west1/publishers/google/models/gemini-2.5-pro:generateContent`,
    });
    // DeepSeek Harness: its route to the model provider at the gateway, the token as that provider's key.
    const dsh = env('deepseek-harness', 'amazon-bedrock');
    expect(dsh).toMatchObject({
      AWS_BEARER_TOKEN_BEDROCK: TOKEN,
      AWS_REGION: 'eu-west-1',
      AWS_BEDROCK_FORCE_HTTP1: '1',
      DEEPSEEK_API_KEY: '',
      DEEPSEEK_BASE_URL: '',
    });
    expect(JSON.parse(dsh.SWITCH_DSH_LOGIN_ROUTE!)).toEqual({
      provider: 'amazon-bedrock',
      model: 'eu.anthropic.claude-sonnet-5',
      baseUrl: ENDPOINT,
    });
    expect(JSON.parse(env('deepseek-harness', 'openai').SWITCH_DSH_LOGIN_ROUTE!)).toEqual({
      provider: 'openai',
      model: 'some-model',
      baseUrl: `${ENDPOINT}/v1`,
    });
    // Hermes: its route (written into a profile of the agent's own as it starts), the token as its key.
    const hermes = env('hermes', 'amazon-bedrock');
    expect(hermes).toMatchObject({
      AWS_BEARER_TOKEN_BEDROCK: TOKEN,
      AWS_REGION: 'eu-west-1',
      AWS_ENDPOINT_URL_BEDROCK_RUNTIME: ENDPOINT,
      AWS_EC2_METADATA_DISABLED: 'true',
      ANTHROPIC_API_KEY: '',
      // A Hermes home of the agent's own, so a daemon of its own.
      SWITCH_HERMES_HOME: `${ROOT}/hermes-home`,
    });
    expect(JSON.parse(hermes.SWITCH_HERMES_LOGIN!)).toEqual({
      provider: 'bedrock',
      model: 'eu.anthropic.claude-sonnet-5',
      key: 'AWS_BEARER_TOKEN_BEDROCK',
      region: 'eu-west-1',
    });
    expect(JSON.parse(env('hermes', 'anthropic').SWITCH_HERMES_LOGIN!)).toEqual({
      provider: 'anthropic',
      model: 'some-model',
      key: 'ANTHROPIC_API_KEY',
      baseUrl: `${ENDPOINT}/anthropic`,
    });
    expect(JSON.parse(env('hermes', 'openai').SWITCH_HERMES_LOGIN!)).toMatchObject({
      provider: 'openai-api',
      baseUrl: `${ENDPOINT}/v1`,
    });
    // Mistral Vibe: a provider of its config at the gateway, its one model active, the token as its key.
    const vibe = env('mistral-vibe', 'amazon-bedrock');
    expect(vibe).toMatchObject({
      AWS_BEARER_TOKEN_BEDROCK: TOKEN,
      MISTRAL_API_KEY: '',
      VIBE_ACTIVE_MODEL: 'switch',
    });
    expect(JSON.parse(vibe.VIBE_PROVIDERS!)).toEqual([
      {
        name: 'switch',
        api_base: `${ENDPOINT}/anthropic`,
        api_key_env_var: 'AWS_BEARER_TOKEN_BEDROCK',
        api_style: 'bedrock-anthropic',
        backend: 'generic',
        region: 'eu-west-1',
      },
    ]);
    expect(JSON.parse(vibe.VIBE_MODELS!)).toEqual([
      { name: 'eu.anthropic.claude-sonnet-5', provider: 'switch', alias: 'switch' },
    ]);
    expect(JSON.parse(env('mistral-vibe', 'openai').VIBE_PROVIDERS!)).toMatchObject([
      { api_base: `${ENDPOINT}/v1`, api_key_env_var: 'OPENAI_API_KEY', api_style: 'openai' },
    ]);
    expect(JSON.parse(env('mistral-vibe', 'anthropic').VIBE_PROVIDERS!)).toMatchObject([
      { api_base: ENDPOINT, api_key_env_var: 'ANTHROPIC_API_KEY', api_style: 'anthropic' },
    ]);
    expect(JSON.parse(env('junie', 'amazon-bedrock').SWITCH_JUNIE_BEDROCK_PROXY!)).toMatchObject({
      kind: 'Bedrock',
      'api-url': ENDPOINT,
      headers: [`Authorization: Bearer ${TOKEN}`],
    });
  });

  it('points OpenCode at the gateway through its own provider, signed in with the token inline', () => {
    const env = (provider: string) =>
      gatewayPlanFor(modelKeyFor('opencode', provider), quietCache())!.env(ENDPOINT, TOKEN, ROOT);
    const config = (provider: string) =>
      JSON.parse(env(provider).OPENCODE_CONFIG_CONTENT!) as Record<string, unknown>;
    const auth = (provider: string) => JSON.parse(env(provider).OPENCODE_AUTH_CONTENT!) as unknown;
    expect(auth('anthropic')).toEqual({ anthropic: { type: 'api', key: TOKEN } });
    expect(config('anthropic')).toEqual({
      model: 'anthropic/some-model',
      small_model: 'anthropic/some-model',
      provider: { anthropic: { options: { baseURL: `${ENDPOINT}/v1` } } },
      disabled_providers: ['opencode'],
    });
    expect(config('openrouter')).toMatchObject({
      provider: { openrouter: { options: { baseURL: `${ENDPOINT}/api/v1` } } },
    });
    expect(auth('amazon-bedrock')).toEqual({ 'amazon-bedrock': { type: 'api', key: TOKEN } });
    expect(config('amazon-bedrock')).toMatchObject({
      model: 'amazon-bedrock/eu.anthropic.claude-sonnet-5',
      provider: { 'amazon-bedrock': { options: { region: 'eu-west-1', endpoint: ENDPOINT } } },
    });
    expect(env('amazon-bedrock').AWS_EC2_METADATA_DISABLED).toBe('true');
    // Vertex AI: Gemini through its express mode, which the gateway sends to the login's project.
    expect(auth('vertex')).toEqual({ 'google-vertex': { type: 'api', key: TOKEN } });
    expect(config('vertex')).toMatchObject({
      model: 'google-vertex/gemini-2.5-pro',
      provider: { 'google-vertex': { options: { baseURL: `${ENDPOINT}/v1/publishers/google` } } },
    });
  });

  it('lets OpenCode’s inline sign-in cross only as the gateway gives it', () => {
    const env = gatewayPlanFor(modelKeyFor('opencode', 'anthropic'), quietCache())!.env(
      ENDPOINT,
      TOKEN,
      ROOT
    );
    const crossing = (value: unknown) =>
      credentialsCrossing({ ...env, OPENCODE_AUTH_CONTENT: JSON.stringify(value) });
    expect(credentialsCrossing(env)).toEqual([]);
    for (const refused of [
      { anthropic: { type: 'api', key: 'sk-ant-api03-REAL' } },
      { anthropic: { type: 'api', key: TOKEN }, openrouter: { type: 'api', key: TOKEN } },
      { 'google-vertex-anthropic': { type: 'api', key: TOKEN } },
      { anthropic: { type: 'api', key: TOKEN, extra: 'x' } },
    ])
      expect(crossing(refused), JSON.stringify(refused)).toEqual(['OPENCODE_AUTH_CONTENT']);
  });

  it('keeps each CLI’s vendor key kept on the box, and fronts its model key', () => {
    for (const cli of ['cline', 'junie', 'mistral-vibe']) {
      expect(
        gatewayPlanFor(
          login({ provider: cli, kind: 'api-key', credential: 'vendor' }),
          quietCache()
        )
      ).toBeNull();
      expect(gatewayPlanFor(modelKeyFor(cli, 'anthropic'), quietCache())).not.toBeNull();
    }
  });

  it('gives another environment a new shape, and a new key in the same shape none', () => {
    const shape = (credential: string) =>
      gatewayPlanFor(login({ provider: 'goose', kind: 'model-key', credential }), quietCache())!
        .shape;
    const a = modelKeyLoginCredential({ provider: 'xai', key: 'one', model: 'grok-4' });
    const b = modelKeyLoginCredential({ provider: 'xai', key: 'two', model: 'grok-4' });
    const c = modelKeyLoginCredential({ provider: 'groq', key: 'two', model: 'grok-4' });
    expect(shape(a)).toBe(shape(b));
    expect(shape(a)).not.toBe(shape(c));
  });
});

describe('Claude Code on Amazon Bedrock on a box', () => {
  const bedrock = (fields: { region: string; model?: string }) =>
    login({
      kind: 'bedrock',
      credential: bedrockLoginCredential({ key: 'ABSK-REAL-not-a-secret', ...fields }),
    });

  it('runs Claude Code in its Bedrock mode at the gateway, the token in the path, the key with the gateway', async () => {
    const plan = gatewayPlanFor(
      bedrock({ region: 'eu-central-1', model: 'eu.anthropic.claude-sonnet-5' }),
      quietCache()
    )!;
    expect(plan.route).toMatchObject({
      provider: 'bedrock',
      upstream: 'https://bedrock-runtime.eu-central-1.amazonaws.com',
      bedrock: { region: 'eu-central-1' },
    });
    expect(await plan.route.credential()).toMatchObject({ value: 'ABSK-REAL-not-a-secret' });
    const env = plan.env(ENDPOINT, TOKEN);
    expect(env).toMatchObject({
      CLAUDE_CODE_USE_BEDROCK: '1',
      CLAUDE_CODE_SKIP_BEDROCK_AUTH: '1',
      AWS_REGION: 'eu-central-1',
      ANTHROPIC_BEDROCK_BASE_URL: `${ENDPOINT}/t/${TOKEN}`,
      ANTHROPIC_MODEL: 'eu.anthropic.claude-sonnet-5',
      ANTHROPIC_BEDROCK_REGION_PREFIX: 'eu',
      ANTHROPIC_API_KEY: '',
      CLAUDE_CODE_OAUTH_TOKEN: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    expect(JSON.stringify(env)).not.toContain('REAL');
    expect(credentialsCrossing(env)).toEqual([]);
  });

  it('runs on the region’s Claude inference profile when the login names no model', () => {
    const env = (region: string) =>
      gatewayPlanFor(bedrock({ region }), quietCache())!.env(ENDPOINT, TOKEN).ANTHROPIC_MODEL;
    expect(env('eu-west-1')).toBe('eu.anthropic.claude-opus-5-5');
    expect(env('us-east-2')).toBe('us.anthropic.claude-opus-5-5');
    expect(env('ap-northeast-1')).toBe('jp.anthropic.claude-opus-5-5');
    expect(env('ap-southeast-2')).toBe('au.anthropic.claude-opus-5-5');
    expect(env('ap-south-1')).toBe('global.anthropic.claude-opus-5-5');
    expect(
      gatewayPlanFor(bedrock({ region: 'ap-southeast-4' }), quietCache())!.env(ENDPOINT, TOKEN)
        .ANTHROPIC_BEDROCK_REGION_PREFIX
    ).toBe('au');
  });

  it('is not fronted in a region Bedrock doesn’t run in', () => {
    expect(gatewayPlanFor(bedrock({ region: 'eu-nowhere-9' }), quietCache())).toBeNull();
  });

  const PROFILE_ARN =
    'arn:aws:bedrock:eu-west-1:111122223333:application-inference-profile/abc123def456';

  it('binds the route to an application inference profile ARN in the key’s region', () => {
    const plan = gatewayPlanFor(
      bedrock({ region: 'eu-west-1', model: PROFILE_ARN }),
      quietCache()
    )!;
    expect(plan.route.bedrock).toEqual({ region: 'eu-west-1', profileArn: PROFILE_ARN });
    expect(plan.env(ENDPOINT, TOKEN).ANTHROPIC_MODEL).toBe(PROFILE_ARN);
    // A plain model id binds no ARN.
    expect(
      gatewayPlanFor(
        bedrock({ region: 'eu-west-1', model: 'eu.anthropic.claude-sonnet-5' }),
        quietCache()
      )!.route.bedrock
    ).toEqual({ region: 'eu-west-1' });
  });

  it('is not fronted for an ARN in another region, or any ARN that isn’t an application inference profile', () => {
    for (const model of [
      'arn:aws:bedrock:us-east-1:111122223333:application-inference-profile/abc123def456',
      'arn:aws:bedrock:eu-west-1:111122223333:inference-profile/eu.anthropic.claude-sonnet-5',
      'arn:aws:bedrock:eu-west-1::foundation-model/anthropic.claude-sonnet-5',
      'arn:aws:bedrock:eu-west-1:111122223333:provisioned-model/abc',
      'arn:aws-us-gov:bedrock:eu-west-1:111122223333:application-inference-profile/abc',
      `${PROFILE_ARN}/x`,
    ])
      expect(
        gatewayPlanFor(bedrock({ region: 'eu-west-1', model }), quietCache()),
        model
      ).toBeNull();
  });

  it('binds a model key’s application inference profile ARN the same way, for a CLI with a Bedrock client', () => {
    const goose = (model: string) =>
      login({
        provider: 'goose',
        kind: 'model-key',
        credential: modelKeyLoginCredential({
          provider: 'amazon-bedrock',
          key: 'k',
          region: 'eu-west-1',
          model,
        }),
      });
    expect(gatewayPlanFor(goose(PROFILE_ARN), quietCache())!.route.bedrock).toEqual({
      region: 'eu-west-1',
      profileArn: PROFILE_ARN,
    });
    expect(
      gatewayPlanFor(goose(PROFILE_ARN.replace('eu-west-1', 'eu-central-1')), quietCache())
    ).toBeNull();
  });
});

describe('Goose on a Bedrock model it calls on Mantle', () => {
  const bedrock = (provider: string, model: string) =>
    login({
      provider,
      kind: 'model-key',
      credential: modelKeyLoginCredential({
        provider: 'amazon-bedrock',
        key: 'k',
        region: 'eu-west-1',
        model,
      }),
    });

  it('is not fronted: Goose would call Mantle past the gateway', () => {
    for (const model of ['openai.gpt-5.5', 'gpt-5.4-high', 'google.gemma-4-31b'])
      expect(gatewayPlanFor(bedrock('goose', model), quietCache()), model).toBeNull();
    expect(
      gatewayPlanFor(bedrock('goose', 'eu.anthropic.claude-sonnet-5'), quietCache())
    ).not.toBeNull();
  });

  it('is still fronted for a CLI that calls it through the runtime', () => {
    expect(gatewayPlanFor(bedrock('pi', 'openai.gpt-5.5'), quietCache())).not.toBeNull();
  });
});
