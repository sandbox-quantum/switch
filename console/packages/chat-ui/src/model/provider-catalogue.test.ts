import { describe, expect, it } from 'vitest';
import { PROVIDER_RUNTIMES } from '../../../agent-providers/src/providers/registry';
import { FLAGGED_LOGIN_KINDS as RUNTIME_FLAGGED_LOGIN_KINDS } from '../../../agent-providers/src/providers/support';
import {
  browserCodePrompt,
  BROWSER_SIGN_IN_UPDATE_NOTE,
  browserSignInKind,
  browserSignInOffer,
  CLOUD_SIGN_IN_GIVES_LOGIN,
  cloudSupportOn,
  FLAGGED_LOGIN_KINDS,
  fixedVertexRegion,
  keptOffCloud,
  keptOnCloudDevice,
  loginHint,
  modelKeyOn,
  machineProviderOptions,
  providerLoginKinds,
  providerReportSettled,
  providerSupportFromServer,
  supportOf,
  supportWithFlag,
} from './provider-catalogue';
import { REGISTERED_SUPPORT, registeredSupport as s } from './registered-provider-support.testing';

describe('providerLoginKinds', () => {
  it('offers a browser what can be pasted or picked, a sign-in file among them', () => {
    const browser = (provider: string) =>
      providerLoginKinds(s(provider), false).map((kind) => kind.value);
    // Amazon Bedrock, and Antigravity's Gemini API key, only where
    // `additional_agent_providers` is on (`supportWithFlag`).
    expect(browser('claude')).toEqual(['setup-token', 'api-key', 'vertex', 'bedrock']);
    expect(browser('codex')).toEqual(['api-key', 'auth-json']);
    expect(browser('cursor')).toEqual(['api-key']);
    expect(browser('opencode')).toEqual(['api-key', 'auth-json', 'model-key']);
    expect(browser('antigravity')).toEqual(['auth-json', 'vertex', 'api-key']);
    // A model provider's key, or an OpenCode Go key.
    expect(browser('pi')).toEqual(['model-key', 'api-key']);
    expect(browser('droid')).toEqual(['api-key']);
    expect(browser('kiro')).toEqual(['api-key']);
    // A model provider's key, kept in a Hermes profile of the agent's own.
    expect(browser('hermes')).toEqual(['model-key']);
    expect(browser('copilot')).toEqual(['api-key']);
    // A Cline API key, or a model provider's key.
    expect(browser('cline')).toEqual(['api-key', 'model-key']);
  });

  it("offers Console this computer's sign-in where a browser picks the file", () => {
    expect(providerLoginKinds(s('codex'), true)).toEqual([
      { value: 'api-key', label: 'API key' },
      { value: 'this-computer', label: "This computer's sign-in" },
    ]);
    expect(providerLoginKinds(s('opencode'), true)).toEqual([
      { value: 'api-key', label: 'OpenCode Go API key' },
      { value: 'this-computer', label: "This computer's sign-in" },
      { value: 'model-key', label: 'Model provider key' },
    ]);
  });
});

describe("Antigravity's Gemini API key", () => {
  const kinds = (on: boolean, cloud: boolean) =>
    providerLoginKinds(supportWithFlag(s('antigravity'), on), false, cloud);

  it('is offered, here and on Switch Cloud, only where additional_agent_providers is on', () => {
    expect(kinds(true, false)).toContainEqual({ value: 'api-key', label: 'Gemini API key' });
    expect(kinds(true, true)).toEqual([
      { value: 'vertex', label: 'Vertex AI' },
      { value: 'api-key', label: 'Gemini API key' },
    ]);
    expect(kinds(false, false).map((kind) => kind.value)).toEqual(['auth-json', 'vertex']);
    expect(kinds(false, true).map((kind) => kind.value)).toEqual(['vertex']);
  });

  it('says where the key comes from, and that a Google sign-in on the machine wins', () => {
    const hint = loginHint('antigravity', 'Antigravity', 'api-key', 'key');
    expect(hint).toContain('Google AI Studio');
    expect(hint).toContain('Google sign-in');
  });
});

describe('a provider whose support is its own', () => {
  const NEWCLI = {
    id: 'newcli',
    loginKinds: ['api-key', 'auth-json'],
    localSignIn: false,
    modelKey: null,
    browserSignIn: { account: 'New' },
    cloud: { login: 'kept', browserSignIn: false, loginKinds: [], modelProviders: [] },
  } as const;

  it('is offered what its support says, by the same names', () => {
    expect(providerLoginKinds(NEWCLI, false).map((kind) => kind.label)).toEqual([
      'API key',
      'Sign-in file',
    ]);
    expect(browserSignInKind(NEWCLI, false)?.value).toBe('browser');
    expect(browserSignInKind(NEWCLI, true)).toBeNull();
  });

  it("is not offered this computer's sign-in in Console where it can't send it", () => {
    expect(providerLoginKinds(NEWCLI, true).map((kind) => kind.value)).toEqual(['api-key']);
  });

  it('is read from the server as it serves it', () => {
    expect(
      providerSupportFromServer({
        id: 'newcli',
        login_kinds: ['api-key', 'auth-json'],
        local_sign_in: false,
        model_key: null,
        browser_sign_in: { account: 'New' },
        cloud: { login: 'kept', browser_sign_in: false, login_kinds: [] },
      })
    ).toEqual(NEWCLI);
  });

  it('is none where the list does not name it', () => {
    expect(supportOf([NEWCLI], 'other')).toEqual({
      id: 'other',
      loginKinds: [],
      localSignIn: false,
      modelKey: null,
      browserSignIn: null,
      cloud: null,
    });
    expect(supportOf([NEWCLI], 'newcli')).toBe(NEWCLI);
  });
});

describe('providerLoginKinds on a Switch Cloud box', () => {
  it("never offers Codex's own sign-in, only an OpenAI API key", () => {
    for (const thisComputer of [true, false])
      expect(providerLoginKinds(s('codex'), thisComputer, true)).toEqual([
        { value: 'api-key', label: 'API key' },
      ]);
  });

  it('offers Cursor, beside the browser sign-in the box keeps, an API key its agents hold', () => {
    for (const thisComputer of [true, false])
      expect(providerLoginKinds(s('cursor'), thisComputer, true)).toEqual([
        { value: 'api-key', label: 'API key' },
      ]);
  });

  it('offers Antigravity, beside the sign-in the box keeps, a Vertex AI login and a Gemini API key its gateway fronts', () => {
    for (const thisComputer of [true, false])
      expect(providerLoginKinds(s('antigravity'), thisComputer, true)).toEqual([
        { value: 'vertex', label: 'Vertex AI' },
        { value: 'api-key', label: 'Gemini API key' },
      ]);
  });

  it('offers OpenCode an OpenCode Go API key, and a model provider key its gateway fronts', () => {
    for (const thisComputer of [true, false])
      expect(providerLoginKinds(s('opencode'), thisComputer, true)).toEqual([
        { value: 'api-key', label: 'OpenCode Go API key' },
        { value: 'model-key', label: 'Model provider key' },
      ]);
    // Its Vertex AI login only on a box, and only flagged with the rest.
    expect(modelKeyOn(s('opencode'), true)?.providers).toEqual([
      'anthropic',
      'openrouter',
      'amazon-bedrock',
      'vertex',
    ]);
    expect(modelKeyOn(s('opencode'), false)?.providers).toEqual([
      'anthropic',
      'openrouter',
      'amazon-bedrock',
    ]);
    const off = supportWithFlag(s('opencode'), false);
    expect(providerLoginKinds(off, false, true)).toEqual([
      { value: 'api-key', label: 'OpenCode Go API key' },
    ]);
    expect(off.modelKey).toBeNull();
    expect(off.cloud?.modelProviders).toEqual([]);
  });

  it('offers no provider a sign-in file there: a box signs in through a browser or is given a key', () => {
    for (const { id: provider } of REGISTERED_SUPPORT)
      for (const thisComputer of [true, false])
        for (const antigravityVertex of [true, false])
          expect(
            providerLoginKinds(
              cloudSupportOn(s(provider), { antigravityVertex }),
              thisComputer,
              true
            ).map((kind) => kind.value),
            provider
          ).not.toContain('auth-json');
  });

  it('offers a provider kept off Switch Cloud nothing there', () => {
    for (const thisComputer of [true, false])
      expect(providerLoginKinds(s('kiro'), thisComputer, true)).toEqual([]);
  });

  it("leaves every other provider's logins as they are", () => {
    for (const provider of ['claude', 'hermes'])
      for (const thisComputer of [true, false])
        expect(providerLoginKinds(s(provider), thisComputer, true)).toEqual(
          providerLoginKinds(s(provider), thisComputer)
        );
  });
});

describe('cloudSupportOn', () => {
  const box = (antigravityVertex: boolean | null | undefined) => ({ antigravityVertex });

  it('offers Antigravity no Vertex AI login or Gemini API key on a box whose controller does not run them', () => {
    for (const unsaid of [false, null, undefined]) {
      const here = cloudSupportOn(s('antigravity'), box(unsaid));
      expect(providerLoginKinds(here, false, true)).toEqual([]);
      expect(here.cloud?.modelProviders).toEqual([]);
      expect(here.cloud?.browserSignIn).toBe(true);
    }
  });

  it("leaves Antigravity's support whole on a box that runs it", () => {
    expect(cloudSupportOn(s('antigravity'), box(true))).toEqual(s('antigravity'));
  });

  it("leaves Antigravity's logins on a machine of the person's own as they are", () => {
    expect(providerLoginKinds(cloudSupportOn(s('antigravity'), box(false)), false, false)).toEqual(
      providerLoginKinds(s('antigravity'), false, false)
    );
  });

  it("leaves every other provider's support as it is", () => {
    for (const provider of ['claude', 'codex', 'cursor', 'opencode', 'pi'])
      expect(cloudSupportOn(s(provider), box(false))).toBe(s(provider));
  });
});

describe('fixedVertexRegion', () => {
  it('holds Antigravity on a box to location global, and says why', () => {
    expect(fixedVertexRegion('antigravity', true)).toEqual({
      region: 'global',
      why: expect.stringContaining('location global only'),
    });
  });

  it("leaves the region open on a machine of the person's own, and to Claude Code", () => {
    expect(fixedVertexRegion('antigravity', false)).toBeNull();
    expect(fixedVertexRegion('claude', true)).toBeNull();
    expect(fixedVertexRegion('claude', false)).toBeNull();
  });
});

describe('a flagged provider given only its own API key', () => {
  it('is offered that key on a device and on a Switch Cloud box, by its own name, and no browser but Copilot’s', () => {
    for (const cloud of [false, true]) {
      expect(providerLoginKinds(s('copilot'), true, cloud)).toEqual([
        { value: 'api-key', label: 'GitHub token' },
      ]);
      expect(providerLoginKinds(s('droid'), false, cloud)).toEqual([
        { value: 'api-key', label: 'Factory API key' },
      ]);
      // Junie and Cline take a model provider's key on a box too, through its gateway.
      expect(providerLoginKinds(s('junie'), false, cloud).map((kind) => kind.value)).toEqual([
        'api-key',
        'model-key',
      ]);
      expect(providerLoginKinds(s('cline'), false, cloud).map((kind) => kind.value)).toEqual([
        'api-key',
        'model-key',
      ]);
      for (const provider of ['droid', 'junie'])
        expect(browserSignInKind(s(provider), cloud), provider).toBeNull();
      // Cline signs in to ChatGPT through a browser on a box alone.
      expect(browserSignInKind(s('cline'), cloud)?.value ?? null).toBe(cloud ? 'browser' : null);
      // Copilot signs in through GitHub's device flow, on a machine of your own and on a box.
      expect(browserSignInKind(s('copilot'), cloud)?.value).toBe('browser');
    }
  });

  it('is told where its key comes from', () => {
    expect(loginHint('copilot', 'GitHub Copilot', 'api-key', 'key')).toContain(
      'Copilot Requests permission'
    );
    // GitHub's own OAuth tokens work too; a classic token doesn't.
    expect(loginHint('copilot', 'GitHub Copilot', 'api-key', 'key')).toContain('(gho_…)');
    expect(loginHint('copilot', 'GitHub Copilot', 'api-key', 'key')).toContain(
      'A classic token (ghp_…) is refused.'
    );
    expect(loginHint('droid', 'Factory Droid', 'api-key', 'key')).toContain('Factory API key');
    expect(loginHint('cline', 'Cline CLI', 'api-key', 'key')).toContain('Cline API key');
    // A blank model on Bedrock runs the region's Claude model, as the form's hint says, not Cline's default.
    expect(loginHint('cline', 'Cline CLI', 'model-key', 'key')).toContain(
      'Amazon Bedrock then uses its region’s Claude model'
    );
    expect(loginHint('cline', 'Cline CLI', 'model-key', 'key')).toContain(
      'Cline runs a model it does not list on its default instead'
    );
    expect(loginHint('junie', 'Junie', 'api-key', 'key')).toContain('junie.jetbrains.com/cli');
    expect(loginHint('junie', 'Junie', 'api-key', 'key')).toContain('JetBrains service account');
    // Where the form takes an endpoint (a machine of your own), Cline says what to name with one.
    expect(loginHint('cline', 'Cline CLI', 'model-key', 'key', true)).toContain(
      'name the model as that endpoint serves it'
    );
    expect(loginHint('cline', 'Cline CLI', 'model-key', 'key', false)).not.toContain('endpoint');
  });

  it('is removed from a Switch Cloud device like any given login, not signed out there', () => {
    for (const provider of ['copilot', 'droid', 'cline', 'junie'])
      expect(keptOnCloudDevice(s(provider)), provider).toBe(false);
    for (const provider of ['cursor', 'antigravity'])
      expect(keptOnCloudDevice(s(provider)), provider).toBe(true);
  });
});

describe('modelKeyOn', () => {
  it('offers a CLI its model providers on a device, and on a box only those the box takes, with no endpoint', () => {
    expect(modelKeyOn(s('goose'), false)).toEqual(s('goose').modelKey);
    // On a box, the model providers its gateway fronts for each CLI (the verified matrix).
    const fronted = [
      'anthropic',
      'openai',
      'google',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ];
    const withVertex = [
      'anthropic',
      'openai',
      'google',
      'vertex',
      'amazon-bedrock',
      'xai',
      'openrouter',
      'groq',
    ];
    expect(modelKeyOn(s('goose'), true)).toEqual({
      providers: fronted,
      model: 'required',
      baseUrl: false,
    });
    expect(modelKeyOn(s('qwen'), true)?.providers).toEqual(fronted);
    expect(modelKeyOn(s('cline'), true)?.providers).toEqual(fronted);
    expect(modelKeyOn(s('pi'), true)).toEqual({
      providers: withVertex,
      model: 'optional',
      baseUrl: false,
    });
    expect(modelKeyOn(s('junie'), true)?.providers).toEqual(withVertex);
    // Claude Code takes no model key, though it signs in with the box's model logins.
    expect(modelKeyOn(s('claude'), true)).toBeNull();
    expect(providerLoginKinds(s('goose'), false, true).map((kind) => kind.value)).toEqual([
      'model-key',
    ]);
    expect(providerLoginKinds(s('pi'), false, true)).toEqual([
      { value: 'model-key', label: 'Model provider key' },
      { value: 'api-key', label: 'OpenCode Go API key' },
    ]);
  });
});

describe('loginHint', () => {
  it('says where each Vertex AI login is read from', () => {
    expect(loginHint('claude', 'Claude Code', 'vertex', 'key')).toContain('roles/aiplatform.user');
    const agy = loginHint('antigravity', 'Antigravity', 'vertex', 'key');
    expect(agy).toContain('Antigravity signs in to Google Vertex AI with a service account key');
    expect(agy).toContain('at location global, us or eu (on Switch Cloud, global only)');
    expect(loginHint('claude', 'Claude Code', 'vertex', 'key')).not.toContain('global, us or eu');
    expect(loginHint('claude', 'Claude Code', 'vertex', 'this-computer')).toContain(
      'made on this computer'
    );
    const file = loginHint('claude', 'Claude Code', 'vertex', 'sign-in-file');
    expect(file).toContain('application_default_credentials.json');
    expect(file).toContain('%APPDATA%\\gcloud');
  });

  it("asks Codex for an OpenAI API key, by OpenAI's name", () => {
    expect(loginHint('codex', 'Codex', 'api-key', 'key')).toBe('Paste an OpenAI API key.');
    // A person's own key or a team service account's, which Cursor reads the same way.
    expect(loginHint('cursor', 'Cursor CLI', 'api-key', 'key')).toContain('service account');
  });

  it('says Codex device code sign-in must be turned on in ChatGPT first', () => {
    expect(loginHint('codex', 'Codex', 'browser', 'key')).toContain(
      'Device code sign-in must be turned on first: in your ChatGPT security settings, or by your workspace admin.'
    );
  });

  it('asks Grok Build for an xAI API key, or a Cursor one for the older CLI', () => {
    // So named where the server's grok_build is on: the web's label, and Console's name.
    for (const name of ['Grok Build (formerly Cursor)', 'Grok Build']) {
      const hint = loginHint('cursor', name, 'api-key', 'key');
      expect(hint).toContain('xAI API key');
      expect(hint).toContain('Cursor API key');
      expect(loginHint('cursor', name, 'browser', 'key')).toMatch(
        /^Sign in with your Grok or Cursor account/
      );
    }
    expect(loginHint('cursor', 'Cursor', 'browser', 'key')).toMatch(
      /^Sign in with your Cursor account/
    );
  });

  it('asks OpenCode for an OpenCode Go API key', () => {
    expect(loginHint('opencode', 'OpenCode', 'api-key', 'key')).toContain('OpenCode Go API key');
  });

  it('asks Kiro for a Kiro API key, saying only paid plans have one', () => {
    expect(providerLoginKinds(s('kiro'), true)).toEqual([
      { value: 'api-key', label: 'Kiro API key' },
    ]);
    const hint = loginHint('kiro', 'Kiro CLI', 'api-key', 'key');
    expect(hint).toContain('app.kiro.dev');
    expect(hint).toContain('Only paid Kiro plans');
    expect(hint).toContain('kiro-cli logout');
  });

  it('asks DeepSeek Harness for a DeepSeek API key or a model provider key, which beats a saved one', () => {
    expect(providerLoginKinds(s('deepseek-harness'), true)).toEqual([
      { value: 'api-key', label: 'DeepSeek API key' },
      { value: 'model-key', label: 'Model provider key' },
    ]);
    // On Switch Cloud the box's gateway holds either.
    expect(providerLoginKinds(s('deepseek-harness'), false, true)).toEqual([
      { value: 'api-key', label: 'DeepSeek API key' },
      { value: 'model-key', label: 'Model provider key' },
    ]);
    const hint = loginHint('deepseek-harness', 'DeepSeek Harness', 'api-key', 'key');
    expect(hint).toContain('platform.deepseek.com');
    // A key given through Switch wins over one saved in dsh (its sessions read none).
    expect(hint).not.toContain('used instead of this one');
    expect(loginHint('deepseek-harness', 'DeepSeek Harness', 'model-key', 'key')).toContain(
      'instead of DeepSeek’s own'
    );
  });

  it("names each provider's own sign-in file", () => {
    expect(loginHint('antigravity', 'Antigravity', 'auth-json', 'key')).toContain('acp_token.json');
    expect(loginHint('muse', 'Muse Code', 'auth-json', 'key')).toContain(
      'Meta account (`muse login`): `~/.config/muse/auth.json`'
    );
  });

  it('names what Muse Code signs in with: a Meta account, or a Meta API key in META_API_KEY', () => {
    expect(providerLoginKinds(s('muse'), false)).toEqual([
      { value: 'api-key', label: 'Meta API key' },
      { value: 'auth-json', label: 'Sign-in file' },
    ]);
    const key = loginHint('muse', 'Muse Code', 'api-key', 'key');
    expect(key).toContain('Meta API key');
    expect(key).toContain('META_API_KEY');
    expect(key).not.toContain('Muse Code API key');
    const browser = loginHint('muse', 'Muse Code', 'browser', 'key');
    expect(browser).toContain('Meta account');
    expect(browser).not.toContain('Muse Code account');
  });

  it('asks for a ChatGPT sign-in file made for the machine, not one used elsewhere', () => {
    const codex = loginHint('codex', 'Codex', 'auth-json', 'key');
    expect(codex).toContain('`codex login` with `CODEX_HOME` set to a new, empty folder');
    expect(codex).toContain('Don’t pick a sign-in file Codex uses anywhere else');
    expect(codex).toContain('sign each other out');
    const opencode = loginHint('opencode', 'OpenCode', 'auth-json', 'key');
    expect(opencode).toContain('`opencode auth login` with `XDG_DATA_HOME` set to a new');
    expect(opencode).toContain('Don’t pick a sign-in file OpenCode uses anywhere else');
  });

  it("warns that this computer's ChatGPT sign-in, sent to a machine, is shared with it", () => {
    for (const [id, name] of [
      ['codex', 'Codex'],
      ['opencode', 'OpenCode'],
    ]) {
      const hint = loginHint(id, name, 'this-computer', 'key');
      expect(hint).toContain(
        `The ${name} sign-in on this computer is sent, sealed for the machine.`
      );
      expect(hint).toContain('either can sign the other out when it renews');
      expect(hint).toContain(`Sign ${name} in on the machine itself to avoid that.`);
    }
    expect(loginHint('antigravity', 'Antigravity', 'this-computer', 'key')).toBe(
      'The Antigravity sign-in on this computer is sent, sealed for the machine.'
    );
  });

  it("says Antigravity's sign-in file is an older install's, which agy does not read", () => {
    const hint = loginHint('antigravity', 'Antigravity', 'auth-json', 'key');
    expect(hint).toContain('antigravity-acp --login');
    expect(hint).toContain('agy CLI does not read one');
    expect(hint).not.toContain('when Switch Console signs it in');
  });

  it("tells Qwen Code's key form where a Qwen subscription signs in, and where Qwen models are when it takes an endpoint", () => {
    const onBox = loginHint('qwen', 'Qwen Code', 'model-key', 'key', false);
    expect(onBox).toContain(
      'A Qwen Plus or Pro subscription signs in through Qwen OAuth in qwen itself instead, not here; Qwen OAuth’s free tier has ended.'
    );
    expect(onBox).not.toContain('cannot be used');
    expect(onBox).not.toContain('dashscope');
    const withEndpoint = loginHint('qwen', 'Qwen Code', 'model-key', 'key', true);
    expect(withEndpoint).toContain('Alibaba Cloud Model Studio or QwenCloud');
    expect(withEndpoint).toContain('https://dashscope-intl.aliyuncs.com/compatible-mode/v1');
    // Only Qwen names services of its own.
    expect(loginHint('goose', 'Goose', 'model-key', 'key', true)).toBe(
      loginHint('goose', 'Goose', 'model-key', 'key', false)
    );
  });
});

describe('keptOffCloud', () => {
  it('names the providers no cloud box runs, and none a box does', () => {
    expect(keptOffCloud(s('kiro'))).toBe(true);
    for (const id of ['pi', 'claude', 'codex', 'mistral-vibe', 'deepseek-harness', 'hermes'])
      expect(keptOffCloud(s(id)), id).toBe(false);
  });
});

describe('machineProviderOptions', () => {
  it('lists every provider offered, saying which the machine has not reported', () => {
    expect(
      machineProviderOptions(
        [
          { id: 'claude', name: 'Claude Code' },
          { id: 'antigravity', name: 'Antigravity' },
        ],
        [{ provider: 'claude', ready: false, problem: 'not installed' }],
        false
      )
    ).toEqual([
      { id: 'claude', name: 'Claude Code', ready: false, problem: 'not installed' },
      { id: 'antigravity', name: 'Antigravity', ready: false, problem: 'not checked yet' },
    ]);
  });

  it('says a provider the machine left out of a settled report is not available there', () => {
    expect(
      machineProviderOptions(
        [
          { id: 'claude', name: 'Claude Code' },
          { id: 'opencode', name: 'OpenCode' },
        ],
        [{ provider: 'claude', ready: false, problem: 'not signed in' }],
        true
      )
    ).toEqual([
      { id: 'claude', name: 'Claude Code', ready: false, problem: 'not signed in' },
      { id: 'opencode', name: 'OpenCode', ready: false, problem: 'not available' },
    ]);
  });
});

describe('providerReportSettled', () => {
  const connected = '2026-11-26T10:00:00Z';

  it('waits a minute after the machine connects for the checks it starts with', () => {
    expect(providerReportSettled(connected, '2026-11-26T10:00:30Z')).toBe(false);
    expect(providerReportSettled(connected, '2026-11-26T10:01:00Z')).toBe(true);
  });

  it('is not settled while either time is unknown', () => {
    expect(providerReportSettled(null, '2026-11-26T10:05:00Z')).toBe(false);
    expect(providerReportSettled(connected, null)).toBe(false);
  });
});

describe('browserSignInOffer', () => {
  it('offers a browser sign-in only where the machine says it can', () => {
    expect(browserSignInOffer(s('claude'), false, true)).toEqual({
      kind: { value: 'browser', label: 'Sign in with browser' },
      note: null,
    });
    expect(browserSignInOffer(s('codex'), true, true).kind?.value).toBe('browser');
  });

  it('says to update a machine too old for it, in place of offering it', () => {
    for (const cloud of [false, true])
      expect(browserSignInOffer(s('codex'), cloud, false)).toEqual({
        kind: null,
        note: BROWSER_SIGN_IN_UPDATE_NOTE,
      });
  });

  it('says nothing for a provider never signed in through a browser', () => {
    expect(browserSignInOffer(s('pi'), false, false)).toEqual({ kind: null, note: null });
    expect(browserSignInOffer(s('pi'), false, true)).toEqual({ kind: null, note: null });
  });
});

describe('browserSignInKind', () => {
  it('signs each of the five providers in on a machine of your own, and all but OpenCode on a cloud device', () => {
    expect(browserSignInKind(s('claude'), false)).toEqual({
      value: 'browser',
      label: 'Sign in with browser',
    });
    for (const provider of ['claude', 'codex', 'cursor', 'antigravity', 'opencode'])
      expect(browserSignInKind(s(provider), false)?.value).toBe('browser');
    for (const provider of ['claude', 'codex', 'cursor', 'antigravity'])
      expect(browserSignInKind(s(provider), true)?.value).toBe('browser');
    // OpenCode signs in with an OpenCode Go key there.
    expect(browserSignInKind(s('opencode'), true)).toBeNull();
    // Pi's ChatGPT sign-in only on a cloud device, whose gateway keeps it.
    expect(browserSignInKind(s('pi'), false)).toBeNull();
    expect(browserSignInKind(s('pi'), true)?.value).toBe('browser');
    expect(s('pi').browserSignIn).toEqual({ account: 'ChatGPT', cloudOnly: true });
    expect(loginHint('pi', 'Pi', 'browser', 'key')).toContain('ChatGPT subscription');
    expect(loginHint('pi', 'Pi', 'api-key', 'key')).toContain('OpenCode Go');
  });

  it('signs Kiro in by device flow on a machine of your own, never on Switch Cloud', () => {
    expect(browserSignInKind(s('kiro'), false)?.value).toBe('browser');
    expect(browserSignInKind(s('kiro'), true)).toBeNull();
    expect(loginHint('kiro', 'Kiro CLI', 'browser', 'key')).toContain('AWS Builder ID');
  });

  it('says what each browser sign-in asks, and what to paste back', () => {
    expect(loginHint('opencode', 'OpenCode', 'browser', 'key')).toContain('ChatGPT');
    expect(loginHint('cursor', 'Cursor', 'browser', 'key')).toContain('notices by itself');
    expect(loginHint('antigravity', 'Antigravity', 'browser', 'key')).toContain('Google');
    expect(loginHint('copilot', 'GitHub Copilot', 'browser', 'key')).toContain('GitHub account');
    expect(browserCodePrompt('antigravity')).toContain('full address');
    expect(browserCodePrompt('claude')).not.toContain('address');
  });
});

describe('a login new on Switch Cloud for a provider every server offers', () => {
  it("is offered on a box only with additional_agent_providers on: Cursor's API key", () => {
    expect(supportWithFlag(s('cursor'), true).cloud?.loginKinds).toEqual(['api-key']);
    expect(supportWithFlag(s('cursor'), false).cloud?.loginKinds).toEqual([]);
    // On a machine of the person's own, a Cursor API key is offered either way.
    expect(supportWithFlag(s('cursor'), false).loginKinds).toEqual(['api-key']);
  });

  it('is each flagged login, as agent-providers names them', () => {
    expect(FLAGGED_LOGIN_KINDS).toEqual(RUNTIME_FLAGGED_LOGIN_KINDS);
  });
});

describe("Copilot's device sign-in on a Switch Cloud box", () => {
  it('is offered there, and ends in a login given through Switch, not one the box keeps', () => {
    expect(browserSignInKind(s('copilot'), true)?.value).toBe('browser');
    expect(keptOnCloudDevice(s('copilot'))).toBe(false);
  });

  it('is each kept provider whose box sign-in gives a login, as agent-providers names them', () => {
    expect([...CLOUD_SIGN_IN_GIVES_LOGIN].sort()).toEqual(
      PROVIDER_RUNTIMES.filter((runtime) => runtime.box?.browserSignInLogin !== undefined)
        .map(({ id }) => id)
        .sort()
    );
  });
});

describe("Qwen Code's subscription sign-in", () => {
  it('is offered on a Switch Cloud box only, kept there, and says which plan it uses', () => {
    expect(browserSignInKind(s('qwen'), true)?.value).toBe('browser');
    expect(browserSignInKind(s('qwen'), false)).toBeNull();
    expect(keptOnCloudDevice(s('qwen'))).toBe(true);
    expect(loginHint('qwen', 'Qwen Code', 'browser', 'key')).toContain('Plus or Pro subscription');
    // Its model provider keys are still offered there, through the gateway.
    expect(providerLoginKinds(s('qwen'), false, true).map((kind) => kind.value)).toEqual([
      'model-key',
    ]);
  });
});
