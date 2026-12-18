import {
  generateSealingKeyPair,
  modelKeyLoginCredential,
  parseBedrockLogin,
  parseModelKeyLogin,
  parseVertexLogin,
  sealProviderLogin,
} from '@switch-console/agent-providers';
import { beforeEach, describe, expect, it } from 'vitest';
import { silentLogger } from '../log';
import { boxModelProvidersFor, modelProviderOf } from '../model-logins';
import type { SealedLoginResponse } from '../schemas';
import { type BoxModelLogin, type GivenLogin, SealedLogins } from '../sealed-logins';
import { ChosenBoxLoginRefused, ProviderStatuses } from '../status';
import { FakeLocator, FakeRuntime } from '../testing/fake-runtime';
import { BoxModelLogins, givenLoginFromBoxModelLogin } from './box-model-logins';
import { ChatgptTokenCache } from './chatgpt-tokens';
import { frontable } from './controller-box';
import { resolveGateway } from './gateway-agents';
import { gatewayPlanFor, VertexTokenCache } from './gateway-logins';
import { ProviderGateway } from './provider-gateway';

const NOW = Date.parse('2026-12-11T12:00:00Z');
const SERVICE_ACCOUNT = JSON.stringify({
  type: 'service_account',
  client_email: 'switch-test@example-project.iam.gserviceaccount.com',
  private_key: '-----BEGIN PRIVATE KEY-----\nplaceholder\n-----END PRIVATE KEY-----\n',
});

function boxLogin(
  provider: string,
  fields: Record<string, string> = {},
  revision = '1'
): BoxModelLogin {
  const credential = modelKeyLoginCredential({
    provider,
    key: provider === 'vertex' ? SERVICE_ACCOUNT : `${provider}-KEY-REAL`,
    ...(provider === 'vertex' ? { project: 'example-project', region: 'europe-west1' } : {}),
    ...(provider === 'amazon-bedrock' ? { region: 'eu-central-1' } : {}),
    ...fields,
  });
  const key = parseModelKeyLogin(credential);
  return {
    id: `model:${provider}`,
    modelProvider: key.provider,
    credential,
    key,
    revision,
    owner: 'ada',
  };
}

describe('which box model logins a provider can use', () => {
  it('follows each provider’s Cloud model providers, in its order', () => {
    expect(boxModelProvidersFor('claude')).toEqual(['anthropic', 'vertex', 'amazon-bedrock']);
    expect(boxModelProvidersFor('goose')).toContain('groq');
    expect(boxModelProvidersFor('goose')).not.toContain('vertex');
    expect(boxModelProvidersFor('junie')).toContain('vertex');
    expect(boxModelProvidersFor('cline')).not.toContain('vertex');
    expect(boxModelProvidersFor('antigravity')).toEqual(['vertex']);
    // A provider whose login the box keeps itself, or that takes no model key there.
    expect(boxModelProvidersFor('cursor')).toEqual([]);
    expect(boxModelProvidersFor('codex')).toEqual([]);
  });

  it('reads a box model login’s id', () => {
    expect(modelProviderOf('model:amazon-bedrock')).toBe('amazon-bedrock');
    expect(modelProviderOf('model:mistral')).toBeNull();
    expect(modelProviderOf('claude')).toBeNull();
  });
});

describe('a box model login as a provider signs in with it', () => {
  it('is a model key for a CLI that takes one, revisioned by the box login', () => {
    const login = givenLoginFromBoxModelLogin('cline', boxLogin('xai', { model: 'grok-4' }, '3'))!;
    expect(login).toMatchObject({
      provider: 'cline',
      kind: 'model-key',
      revision: 'model:xai#3',
      boxModelLogin: 'xai',
      owner: 'ada',
    });
    expect(parseModelKeyLogin(login.credential)).toMatchObject({
      provider: 'xai',
      model: 'grok-4',
    });
  });

  it('names a model for a CLI that will not start without one', () => {
    const login = givenLoginFromBoxModelLogin('goose', boxLogin('anthropic'))!;
    expect(parseModelKeyLogin(login.credential).model).toBe('claude-sonnet-5');
    expect(
      parseModelKeyLogin(givenLoginFromBoxModelLogin('pi', boxLogin('anthropic'))!.credential).model
    ).toBeUndefined();
  });

  it('is Claude Code’s own API key, Vertex AI or Bedrock login', () => {
    expect(givenLoginFromBoxModelLogin('claude', boxLogin('anthropic'))).toMatchObject({
      kind: 'api-key',
      credential: 'anthropic-KEY-REAL',
    });
    const vertex = givenLoginFromBoxModelLogin('claude', boxLogin('vertex'))!;
    expect(vertex.kind).toBe('vertex');
    expect(parseVertexLogin(vertex.credential)).toMatchObject({
      project: 'example-project',
      region: 'europe-west1',
    });
    const bedrock = givenLoginFromBoxModelLogin(
      'claude',
      boxLogin('amazon-bedrock', { model: 'eu.anthropic.claude-sonnet-5' })
    )!;
    expect(bedrock.kind).toBe('bedrock');
    expect(parseBedrockLogin(bedrock.credential)).toEqual({
      v: 1,
      key: 'amazon-bedrock-KEY-REAL',
      region: 'eu-central-1',
      model: 'eu.anthropic.claude-sonnet-5',
    });
  });

  it('is Antigravity’s own Vertex AI login, and none for another model provider', () => {
    const vertex = givenLoginFromBoxModelLogin('antigravity', boxLogin('vertex', {}, '2'))!;
    expect(vertex).toMatchObject({
      provider: 'antigravity',
      kind: 'vertex',
      revision: 'model:vertex#2',
      boxModelLogin: 'vertex',
    });
    expect(parseVertexLogin(vertex.credential)).toMatchObject({
      project: 'example-project',
      region: 'europe-west1',
      credentials: JSON.parse(SERVICE_ACCOUNT),
    });
    expect(givenLoginFromBoxModelLogin('antigravity', boxLogin('anthropic'))).toBeNull();
    expect(givenLoginFromBoxModelLogin('antigravity', boxLogin('google'))).toBeNull();
  });

  it('is none for a model provider the provider can’t use', () => {
    expect(givenLoginFromBoxModelLogin('claude', boxLogin('xai'))).toBeNull();
    expect(givenLoginFromBoxModelLogin('goose', boxLogin('vertex'))).toBeNull();
  });
});

describe('the box’s model logins', () => {
  let held: Partial<Record<string, BoxModelLogin>>;
  let fetches: string[];
  let enabled: boolean;
  let clock: number;

  function logins() {
    return new BoxModelLogins({
      fetch: async (id) => {
        fetches.push(id);
        const login = held[id];
        return login
          ? { login }
          : { problem: { code: 'provider_login_missing' as const, message: `No ${id} login.` } };
      },
      enabled: () => enabled,
      now: () => clock,
      ttlMs: 1000,
    });
  }

  beforeEach(() => {
    held = {};
    fetches = [];
    enabled = true;
    clock = NOW;
  });

  it('gives a provider the first of its model providers the box has a login for', async () => {
    held['model:openai'] = boxLogin('openai');
    held['model:groq'] = boxLogin('groq');
    expect((await logins().resolve('goose'))?.login.boxModelLogin).toBe('openai');
    expect(await logins().resolve('claude')).toBeNull();
  });

  it('gives an agent the one it picked first, where the box has it', async () => {
    held['model:openai'] = boxLogin('openai');
    held['model:groq'] = boxLogin('groq');
    const box = logins();
    expect((await box.resolve('goose', 'groq'))?.login.boxModelLogin).toBe('groq');
    // One the box doesn't have, or the provider can't use: the usual one.
    expect((await box.resolve('goose', 'xai'))?.login.boxModelLogin).toBe('openai');
    expect((await box.resolve('goose', 'vertex'))?.login.boxModelLogin).toBe('openai');
  });

  it('offers none while the server doesn’t, and asks Switch nothing', async () => {
    held['model:anthropic'] = boxLogin('anthropic');
    enabled = false;
    expect(await logins().resolve('claude')).toBeNull();
    expect(fetches).toEqual([]);
  });

  it('asks Switch again once a login is forgotten (given, replaced or removed), or has stood too long', async () => {
    held['model:anthropic'] = boxLogin('anthropic');
    const box = logins();
    await box.resolve('claude');
    await box.resolve('claude');
    expect(fetches).toEqual(['model:anthropic']);
    held['model:anthropic'] = undefined;
    box.forget('anthropic');
    expect(await box.resolve('claude')).toBeNull();
    clock += 1001;
    await box.resolve('claude');
    expect(fetches.filter((id) => id === 'model:anthropic')).toHaveLength(3);
  });

  it('passes over one its check refused for the next that fits, and gives it only when none does', async () => {
    held['model:anthropic'] = boxLogin('anthropic');
    held['model:amazon-bedrock'] = boxLogin('amazon-bedrock');
    const box = logins();
    const refused = (login: GivenLogin) => login.boxModelLogin === 'anthropic';
    expect((await box.resolve('claude', undefined, refused))?.login.boxModelLogin).toBe(
      'amazon-bedrock'
    );
    // Picked or not, a refused one comes after any that fits.
    expect((await box.resolve('claude', 'anthropic', refused))?.login.boxModelLogin).toBe(
      'amazon-bedrock'
    );
    held['model:amazon-bedrock'] = undefined;
    box.forget('amazon-bedrock');
    expect((await box.resolve('claude', undefined, refused))?.login.boxModelLogin).toBe(
      'anthropic'
    );
  });

  it('says why one can’t be opened, and tries the next', async () => {
    held['model:anthropic'] = boxLogin('anthropic');
    const box = new BoxModelLogins({
      fetch: async (id) =>
        id === 'model:anthropic'
          ? { problem: { code: 'internal' as const, message: 'sealed to another key' } }
          : held['model:vertex']
            ? { login: held['model:vertex'] }
            : { problem: { code: 'provider_login_missing' as const, message: 'none' } },
      enabled: () => true,
      now: () => NOW,
    });
    held['model:vertex'] = boxLogin('vertex');
    const resolved = await box.resolve('claude');
    expect(resolved?.login.boxModelLogin).toBe('vertex');
    expect(resolved?.problems).toEqual([{ code: 'internal', message: 'sealed to another key' }]);
  });
});

describe('a provider signing in with the box’s model login', () => {
  const keys = generateSealingKeyPair();
  let answers: Map<string, SealedLoginResponse>;
  let revision = 0;

  function give(id: string, kind: string, credential: string) {
    answers.set(id, {
      provider: id,
      revision: ++revision,
      sealed: sealProviderLogin({
        publicKey: keys.publicKey,
        controllerId: 'controller-1',
        provider: id,
        login: { kind: kind as never, credential },
      }),
    });
  }

  function statuses(
    options: { check?: (login: GivenLogin) => Promise<'ok' | 'rejected' | 'unreachable'> } = {}
  ) {
    const runtime = new FakeRuntime();
    runtime.readiness = { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    const sealed = new SealedLogins({
      client: { sealedLogin: async (id) => answers.get(id) ?? null },
      keys,
      controllerId: 'controller-1',
    });
    const box = new BoxModelLogins({
      fetch: (id) => sealed.fetchModelLogin(id),
      enabled: () => true,
      now: () => NOW,
      ttlMs: 0,
    });
    const providers = new ProviderStatuses({
      providers: ['claude', 'goose', 'cline'],
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed,
      boxModelLogins: box,
      ...(options.check ? { checkLogin: options.check } : {}),
      probeCwd: '/tmp',
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
    return { providers, box, runtime };
  }

  const key = (provider: string, fields: Record<string, string> = {}) =>
    modelKeyLoginCredential({ provider, key: `${provider}-KEY-REAL`, ...fields });

  beforeEach(() => {
    answers = new Map();
  });

  it('signs every provider that can use it in, and says so in its status', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    const { providers } = statuses();
    for (const provider of ['claude', 'goose', 'cline'])
      expect(await providers.check(provider, { verify: true }), provider).toMatchObject({
        auth: 'ok',
        auth_source: 'sealed',
        box_model_login: 'anthropic',
      });
    expect(await providers.givenLogin('claude')).toMatchObject({
      kind: 'api-key',
      boxModelLogin: 'anthropic',
    });
  });

  it('leaves a provider with a login of its own on it', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    give('goose', 'model-key', key('openai', { model: 'gpt-5' }));
    const { providers } = statuses();
    const status = await providers.check('goose', { verify: true });
    expect(status.auth).toBe('ok');
    expect(status.box_model_login).toBeUndefined();
    const login = await providers.givenLogin('goose', 'anthropic');
    expect(login?.boxModelLogin).toBeUndefined();
    expect(parseModelKeyLogin(login!.credential).provider).toBe('openai');
  });

  it('gives an agent the box login it picked, over the provider’s usual one', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    give('model:groq', 'model-key', key('groq', { model: 'llama-3.3-70b-versatile' }));
    const { providers } = statuses({ check: async () => 'ok' });
    expect((await providers.givenLogin('cline'))?.boxModelLogin).toBe('anthropic');
    expect((await providers.givenLogin('cline', 'groq'))?.boxModelLogin).toBe('groq');
    // A pick the box has no login for: the usual one.
    expect((await providers.givenLogin('cline', 'xai'))?.boxModelLogin).toBe('anthropic');
  });

  it('says a picked box login its model provider refuses failed, rather than giving the agent another', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    give('model:groq', 'model-key', key('groq', { model: 'llama-3.3-70b-versatile' }));
    const { providers } = statuses({
      check: async (login) => (login.revision.startsWith('model:groq') ? 'rejected' : 'ok'),
    });
    const refused = providers.givenLogin('cline', 'groq');
    await expect(refused).rejects.toBeInstanceOf(ChosenBoxLoginRefused);
    await expect(refused).rejects.toMatchObject({
      reason: 'provider_login_expired',
      message: expect.stringMatching(/^The box's Groq login didn't work: Groq didn't accept/),
    });
    // Agents that picked none still get the one that works.
    expect((await providers.givenLogin('cline'))?.boxModelLogin).toBe('anthropic');
  });

  it('asks again of a picked box login once the provider is checked for real, or an agent was refused', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    give('model:groq', 'model-key', key('groq', { model: 'llama-3.3-70b-versatile' }));
    let groq: 'ok' | 'rejected' = 'rejected';
    const { providers } = statuses({
      check: async (login) => (login.revision.startsWith('model:groq') ? groq : 'ok'),
    });
    await expect(providers.givenLogin('cline', 'groq')).rejects.toBeInstanceOf(
      ChosenBoxLoginRefused
    );
    // Its billing fixed at Groq: the refusal stands until a check asks again.
    groq = 'ok';
    await expect(providers.givenLogin('cline', 'groq')).rejects.toBeInstanceOf(
      ChosenBoxLoginRefused
    );
    await providers.check('cline', { verify: true });
    expect((await providers.givenLogin('cline', 'groq'))?.boxModelLogin).toBe('groq');
    // Revoked at Groq since: an agent's refusal has it asked again.
    groq = 'rejected';
    expect((await providers.givenLogin('cline', 'groq'))?.boxModelLogin).toBe('groq');
    providers.signInRefused('agent-1', 'cline', '2026-12-11T12:00:00Z');
    await expect(providers.givenLogin('cline', 'groq')).rejects.toBeInstanceOf(
      ChosenBoxLoginRefused
    );
  });

  it('passes over a box login its check refused, for the next one that fits', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    give('model:amazon-bedrock', 'model-key', key('amazon-bedrock', { region: 'eu-central-1' }));
    const checked: string[] = [];
    const { providers } = statuses({
      check: async (login) => {
        checked.push(login.revision);
        return login.revision.startsWith('model:anthropic') ? 'rejected' : 'ok';
      },
    });
    // One mistyped Anthropic key doesn't sign out what works on Bedrock.
    for (const provider of ['claude', 'cline'])
      expect(await providers.check(provider, { verify: true }), provider).toMatchObject({
        auth: 'ok',
        auth_source: 'sealed',
        box_model_login: 'amazon-bedrock',
      });
    expect(await providers.givenLogin('claude')).toMatchObject({
      kind: 'bedrock',
      boxModelLogin: 'amazon-bedrock',
    });
    // Later checks go straight to the one that works.
    checked.length = 0;
    expect((await providers.check('cline')).box_model_login).toBe('amazon-bedrock');
    expect(checked.every((revision) => revision.startsWith('model:amazon-bedrock'))).toBe(true);
    // An agent that picked the refused one is told it failed.
    await expect(providers.givenLogin('cline', 'anthropic')).rejects.toThrow(
      /^The box's Anthropic login didn't work/
    );
  });

  it('says a picked box login failed when it is the one the provider was refused on', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    const { providers } = statuses({ check: async () => 'rejected' });
    // Never accepted here, so not signed in rather than expired.
    expect((await providers.check('cline', { verify: true })).auth).toBe('missing');
    await expect(providers.givenLogin('cline', 'anthropic')).rejects.toThrow(
      /^The box's Anthropic login didn't work/
    );
    expect(await providers.givenLogin('cline')).toBeNull();
  });

  it('says the box’s login was refused, with the model provider’s name', async () => {
    give('model:xai', 'model-key', key('xai', { model: 'grok-4' }));
    const { providers } = statuses({ check: async () => 'rejected' });
    expect(await providers.check('goose', { verify: true })).toMatchObject({
      auth: 'missing',
      reason: 'provider_login_missing',
      auth_source: 'sealed',
      box_model_login: 'xai',
      auth_problem: expect.stringMatching(
        /^The box's xAI login didn't work: xAI didn't accept this key/
      ),
    });
    expect(await providers.givenLogin('goose')).toBeNull();
  });

  it('says a box login a provider refuses on its first check was not accepted, and why', async () => {
    // Cline on a box's Gemini login whose model it won't run: not "Sign-in expired".
    give('model:google', 'model-key', key('google', { model: 'gemini-2.5-flash' }));
    const { providers, runtime } = statuses({ check: async () => 'ok' });
    const why =
      "Cline doesn't run gemini-2.5-flash for gemini: it would use gemini-4-neon instead, so this login isn't used. Give it a model Cline lists for gemini.";
    runtime.loginReadiness = {
      status: 'unconfigured',
      message: why,
      models: [],
      loginHelps: false,
    };
    expect(await providers.check('cline', { verify: true })).toMatchObject({
      auth: 'missing',
      reason: 'provider_login_missing',
      auth_source: 'sealed',
      box_model_login: 'google',
      auth_problem: `The box's Google Gemini login didn't work: ${why}`,
    });
    expect(providers.loginProblem('cline')).toEqual({ code: 'login_rejected', message: why });
  });

  it('refuses a box model login sent to be checked that the box could not use, asking nothing', async () => {
    const checked: string[] = [];
    const { providers } = statuses({
      check: async (login) => {
        checked.push(login.provider);
        return 'ok';
      },
    });
    const candidate = (id: string, credential: string) =>
      sealProviderLogin({
        publicKey: keys.publicKey,
        controllerId: 'controller-1',
        provider: id,
        login: { kind: 'model-key', credential },
      });
    const refused = async (id: string, credential: string) =>
      providers.checkModelCandidate(id, candidate(id, credential));
    expect(
      await refused(
        'model:amazon-bedrock',
        key('amazon-bedrock', { region: 'us-gov-west-1', model: 'us.anthropic.claude-sonnet-5' })
      )
    ).toEqual({
      problem: {
        code: 'validation_error',
        message: "The box can't call Amazon Bedrock in us-gov-west-1.",
      },
    });
    expect(
      await refused(
        'model:anthropic',
        key('anthropic', { model: 'claude-sonnet-5', baseUrl: 'https://proxy.example/v1' })
      )
    ).toEqual({
      problem: {
        code: 'validation_error',
        message:
          "A box model login can't name an endpoint of its own: the box calls Anthropic itself.",
      },
    });
    expect(
      await refused(
        'model:vertex',
        modelKeyLoginCredential({
          provider: 'vertex',
          key: SERVICE_ACCOUNT,
          project: 'example-project',
          region: 'mars-central1',
        })
      )
    ).toMatchObject({ problem: { code: 'validation_error' } });
    expect(checked).toEqual([]);
    // One the box can use is put to the check.
    expect(
      await refused(
        'model:amazon-bedrock',
        key('amazon-bedrock', { region: 'eu-central-1', model: 'eu.anthropic.claude-sonnet-5' })
      )
    ).toEqual({ verdict: 'ok' });
    expect(checked).toEqual(['model:amazon-bedrock']);
  });

  it('moves every provider onto a new revision, and off a removed login at once', async () => {
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-sonnet-5' }));
    const { providers, box } = statuses();
    await providers.check('goose');
    const first = await providers.givenLogin('goose');
    give('model:anthropic', 'model-key', key('anthropic', { model: 'claude-opus-5' }));
    box.forget('anthropic');
    await providers.check('goose');
    const second = await providers.givenLogin('goose');
    expect(second?.revision).not.toBe(first?.revision);
    expect(parseModelKeyLogin(second!.credential).model).toBe('claude-opus-5');
    answers.delete('model:anthropic');
    box.forget('anthropic');
    const signedOut = await providers.check('goose');
    expect(signedOut.auth).not.toBe('ok');
    expect(signedOut.box_model_login).toBeUndefined();
    expect(await providers.givenLogin('goose')).toBeNull();
  });
});

describe('Antigravity on the box’s Vertex AI login', () => {
  const keys = generateSealingKeyPair();
  let answers: Map<string, SealedLoginResponse>;

  function giveBoxVertex(region: string) {
    answers.set('model:vertex', {
      provider: 'model:vertex',
      revision: 1,
      sealed: sealProviderLogin({
        publicKey: keys.publicKey,
        controllerId: 'controller-1',
        provider: 'model:vertex',
        login: {
          kind: 'model-key',
          credential: modelKeyLoginCredential({
            provider: 'vertex',
            key: SERVICE_ACCOUNT,
            project: 'example-project',
            region,
          }),
        },
      }),
    });
  }

  /** The box's statuses, Antigravity's own check (its kept Google sign-in) answering `own`. */
  function statuses(own: 'authenticated' | 'unauthenticated') {
    const runtime = new FakeRuntime();
    runtime.readiness =
      own === 'authenticated'
        ? { status: 'authenticated', message: 'Signed in to Antigravity.', models: [] }
        : { status: 'unauthenticated', message: 'Not signed in.', models: [] };
    const sealed = new SealedLogins({
      client: { sealedLogin: async (id) => answers.get(id) ?? null },
      keys,
      controllerId: 'controller-1',
    });
    const caches = {
      vertex: new VertexTokenCache(),
      chatgpt: new ChatgptTokenCache(() => {
        throw new Error('no ChatGPT sign-in here');
      }),
    };
    return new ProviderStatuses({
      providers: ['antigravity'],
      box: true,
      locator: new FakeLocator(),
      runtime,
      sealed,
      boxModelLogins: new BoxModelLogins({
        fetch: (id) => sealed.fetchModelLogin(id),
        enabled: () => true,
        now: () => NOW,
        ttlMs: 0,
      }),
      usable: (login) => frontable(login, caches),
      probeCwd: '/tmp',
      now: () => NOW,
      log: silentLogger,
      onChange: () => {},
    });
  }

  beforeEach(() => {
    answers = new Map();
  });

  it('signs Antigravity in with no login of its own, at global', async () => {
    giveBoxVertex('global');
    const providers = statuses('unauthenticated');
    expect(await providers.check('antigravity', { verify: true })).toMatchObject({
      auth: 'ok',
      auth_source: 'sealed',
      box_model_login: 'vertex',
    });
    expect(await providers.givenLogin('antigravity')).toMatchObject({
      kind: 'vertex',
      boxModelLogin: 'vertex',
    });
  });

  it('never takes a Google-signed-in Antigravity off its sign-in', async () => {
    giveBoxVertex('global');
    const providers = statuses('authenticated');
    const status = await providers.check('antigravity', { verify: true });
    expect(status).toMatchObject({ auth: 'ok', auth_source: 'local' });
    expect(status.box_model_login).toBeUndefined();
    expect(await providers.givenLogin('antigravity')).toBeNull();
  });

  it('says why a login outside global does not sign it in', async () => {
    giveBoxVertex('us-east5');
    const providers = statuses('unauthenticated');
    const status = await providers.check('antigravity', { verify: true });
    expect(status).toMatchObject({ auth: 'missing', box_model_login: 'vertex' });
    expect(status.auth_problem).toBe(
      "The box's Vertex AI login didn't work: Antigravity on Switch Cloud runs on Vertex AI only at location global. Give it a Vertex AI login at global, or sign it in with Google."
    );
    expect(await providers.givenLogin('antigravity')).toBeNull();
  });
});

describe('the gateway, for agents on a box model login', () => {
  const caches = () => ({
    vertex: new VertexTokenCache(),
    chatgpt: new ChatgptTokenCache(() => {
      throw new Error('no ChatGPT sign-in here');
    }),
  });

  function onBox(provider: string, credential: string, revision: string): GivenLogin {
    return {
      status: 'connected',
      provider,
      revision,
      kind: 'model-key',
      credential,
      boxModelLogin: parseModelKeyLogin(credential).provider,
    } as GivenLogin;
  }

  it('swaps a new key in the same shape inside the gateway, starts a new shape afresh, and withdraws a removed one at once', async () => {
    const gateway = new ProviderGateway({ log: silentLogger });
    const deps = { gateway, ...caches() };
    const one = onBox(
      'goose',
      modelKeyLoginCredential({ provider: 'xai', key: 'one', model: 'grok-4' }),
      'model:xai#1'
    );
    const given = resolveGateway('agent-1', undefined, one, null, deps);
    expect(given.change).toBe('given');
    // A new revision of the box login, same model provider and model: no restart.
    const two = onBox(
      'goose',
      modelKeyLoginCredential({ provider: 'xai', key: 'two', model: 'grok-4' }),
      'model:xai#2'
    );
    const swapped = resolveGateway('agent-1', undefined, two, given.record, deps);
    expect(swapped.change).toBe(false);
    expect(swapped.record?.token).toBe(given.record?.token);
    // Another model: a new environment, so the host starts again on it.
    const three = onBox(
      'goose',
      modelKeyLoginCredential({ provider: 'xai', key: 'two', model: 'grok-3-mini' }),
      'model:xai#3'
    );
    const changed = resolveGateway('agent-1', undefined, three, swapped.record, deps);
    expect(changed.change).toBe('login');
    expect(gateway.has('agent-1')).toBe(true);
    // Removed from the box: the agent's route goes at once.
    const removed = resolveGateway('agent-1', undefined, null, changed.record, deps);
    expect(removed.change).toBe('withdrawn');
    expect(gateway.has('agent-1')).toBe(false);
    expect(gatewayPlanFor(three, deps)).not.toBeNull();
  });
});
