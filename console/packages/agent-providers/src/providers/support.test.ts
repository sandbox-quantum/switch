import { describe, expect, it } from 'vitest';
import { bedrockLoginCredential } from '../bedrock-login';
import { modelKeyLoginCredential } from '../model-key-login';
import { vertexCredentialFixture } from '../testing/vertex-fixtures';
import { signsInThroughVertex } from '../vertex-login';
import { PROVIDER_RUNTIMES, type ProviderRuntime } from './registry';
import {
  FLAGGED_LOGIN_KINDS,
  flaggedLogin,
  GIVEN_LOGIN_VARIABLES,
  type GivenLoginCredential,
  keepsSignInFiles,
  loginVariables,
  supportWire,
} from './support';
import registered from './support.json';

describe("each provider's capabilities", () => {
  it('are the ones support.json names, which switch-core holds its own to', () => {
    const served = (runtime: ProviderRuntime) => ({
      ...supportWire(runtime),
      supports_auto_mode: runtime.supportsAutoMode,
      new_agent_auto_mode: runtime.newAgentAutoMode,
      new_agent_auto_approve: runtime.newAgentAutoApprove,
      new_agent_auto_approve_on_cloud: runtime.newAgentAutoApproveOnCloud,
      steers_mid_turn: runtime.steersMidTurn,
    });
    expect(Object.fromEntries(PROVIDER_RUNTIMES.map((r) => [r.id, served(r)]))).toEqual(registered);
  });

  it('say a provider steers exactly where its adapter does', () => {
    for (const runtime of PROVIDER_RUNTIMES) {
      const adapter = runtime.createAdapter({
        binaryPath: undefined,
        logger: undefined,
        skill: '',
        serviceSkills: [],
        agentSkills: [],
      });
      expect(runtime.steersMidTurn, runtime.id).toBe(adapter.capabilities.steering);
    }
  });

  it('agree with one another', () => {
    for (const runtime of PROVIDER_RUNTIMES) {
      const { id, loginKinds, loginEnvironment, localSignIn, browserSignIn, box } = runtime;
      // A login it can be given is one its sessions can be handed.
      expect(loginEnvironment !== null, id).toBe(loginKinds.length > 0);
      // This computer's sign-in is sent as its sign-in file.
      if (localSignIn) expect(loginKinds, id).toContain('auth-json');
      expect(loginKinds.includes('vertex'), id).toBe(signsInThroughVertex(id));
      // A browser sign-in a box offers is one a machine has, but one only a box
      // keeps (Qwen Code's: a machine of the person's own signs in in Qwen itself).
      if (box?.browserSignIn && !keepsSignInFiles(box)) expect(browserSignIn, id).not.toBeNull();
      for (const kind of box?.loginKinds ?? []) expect(loginKinds, id).toContain(kind);
      // The box asks its proxy for a sign-in host only before a browser sign-in.
      if (box?.browserSignIn) expect(box.signInProxyHost, id).not.toBeNull();
      // A box can sign a provider in only through a browser or a login it is given.
      if (box) expect(box.browserSignIn || box.loginKinds.length > 0, id).toBe(true);
      // Only a provider with no auto mode starts new agents with bypass on.
      if (runtime.newAgentAutoApprove || runtime.newAgentAutoApproveOnCloud)
        expect(runtime.supportsAutoMode, id).toBe(false);
      // A model provider key is taken exactly where it says how.
      expect(loginKinds.includes('model-key'), id).toBe(runtime.modelKey !== null);
    }
  });

  it('hand a key or setting over only in a variable withdrawing the login removes', () => {
    const GA_FILE_LOGINS = new Set(['codex', 'opencode', 'antigravity']);
    for (const runtime of PROVIDER_RUNTIMES) {
      if (!runtime.loginEnvironment || GA_FILE_LOGINS.has(runtime.id)) continue;
      const logins = runtime.loginKinds.flatMap((kind): GivenLoginCredential[] => {
        if (kind === 'api-key' || kind === 'setup-token')
          return [{ provider: runtime.id, kind, credential: 'placeholder' }];
        if (kind !== 'model-key') return [];
        return runtime.modelKey!.providers.map((provider) => ({
          provider: runtime.id,
          kind,
          credential: modelKeyLoginCredential({
            provider,
            key: 'placeholder',
            model: 'some-model',
            ...(provider === 'amazon-bedrock' ? { region: 'eu-central-1' } : {}),
            ...(runtime.modelKey!.baseUrl && (provider === 'openai' || provider === 'anthropic')
              ? { baseUrl: 'https://llm.example.test/v1' }
              : {}),
          }),
        }));
      });
      for (const login of logins)
        for (const name of Object.keys(runtime.loginEnvironment('/root', login)))
          expect(GIVEN_LOGIN_VARIABLES, `${runtime.id} ${login.kind}`).toContain(name);
    }
  });

  it("win over Claude Code's inherited token and base URL, for every login Switch gives it", () => {
    const claude = PROVIDER_RUNTIMES.find((runtime) => runtime.id === 'claude')!;
    const credential = (kind: string) =>
      kind === 'vertex'
        ? vertexCredentialFixture()
        : kind === 'bedrock'
          ? bedrockLoginCredential({ key: 'placeholder', region: 'eu-west-1' })
          : 'placeholder';
    for (const kind of claude.loginKinds) {
      const env = claude.loginEnvironment!('/root', {
        provider: 'claude',
        kind,
        credential: credential(kind),
      });
      // Blank is unset to Claude Code: ANTHROPIC_AUTH_TOKEN would beat the
      // given login, and ANTHROPIC_BASE_URL would be sent it.
      expect(env, kind).toMatchObject({ ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_BASE_URL: '' });
    }
  });

  it('win over an OPENCODE_API_KEY the sessions inherit, for every login Switch gives OpenCode', () => {
    const opencode = PROVIDER_RUNTIMES.find((runtime) => runtime.id === 'opencode')!;
    for (const kind of opencode.loginKinds) {
      const credential =
        kind === 'model-key'
          ? modelKeyLoginCredential({ provider: 'anthropic', key: 'given-key' })
          : '{}';
      expect(
        opencode.loginEnvironment!('/root', { provider: 'opencode', kind, credential }),
        kind
      ).toMatchObject({ OPENCODE_API_KEY: '' });
    }
    // Withdrawing the login takes the blank away with it.
    expect(GIVEN_LOGIN_VARIABLES).toContain('OPENCODE_API_KEY');
  });

  it('name the variables a given key goes in, for a key the agents hold on a box', () => {
    const variables = (id: string) =>
      loginVariables(PROVIDER_RUNTIMES.find((runtime) => runtime.id === id)!);
    expect(variables('claude').sort()).toEqual(['ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN']);
    expect(variables('cursor')).toEqual(['CURSOR_API_KEY']);
    expect(variables('copilot')).toEqual(['COPILOT_GITHUB_TOKEN']);
    expect(variables('droid')).toEqual(['FACTORY_API_KEY']);
    expect(variables('cline')).toEqual(['CLINE_API_KEY']);
    // A Junie API key, or a JetBrains service account given in its place.
    expect(variables('junie')).toEqual([
      'JUNIE_API_KEY',
      'JUNIE_SERVICE_ACCOUNT_ID',
      'JUNIE_SERVICE_ACCOUNT_SECRET',
      'JUNIE_WORKSPACE_ID',
    ]);
    expect(variables('kiro')).toEqual(['KIRO_API_KEY']);
    // A sign-in file goes in a folder, not a variable.
    expect(variables('codex')).toEqual([]);
  });

  it('mark as flagged only logins their provider takes, of a provider every server offers', () => {
    for (const [id, { everywhere = [], boxOnly = [] }] of Object.entries(FLAGGED_LOGIN_KINDS)) {
      const runtime = PROVIDER_RUNTIMES.find((each) => each.id === id)!;
      for (const kind of everywhere) {
        expect(runtime.loginKinds, `${id} ${kind}`).toContain(kind);
        expect(flaggedLogin({ provider: id, kind }), `${id} ${kind}`).toBe(true);
      }
      // A kind new on a box alone is one a box takes.
      for (const kind of boxOnly) {
        expect(runtime.box?.loginKinds, `${id} ${kind}`).toContain(kind);
        expect(flaggedLogin({ provider: id, kind }), `${id} ${kind}`).toBe(true);
      }
    }
    expect(flaggedLogin({ provider: 'antigravity', kind: 'api-key' })).toBe(true);
    expect(flaggedLogin({ provider: 'antigravity', kind: 'vertex' })).toBe(false);
    expect(flaggedLogin({ provider: 'cursor', kind: 'api-key' })).toBe(true);
    expect(flaggedLogin({ provider: 'cline', kind: 'api-key' })).toBe(false);
  });

  it("give Pi an OpenCode Go key in its opencode-go provider's variable, every other login blank", () => {
    const pi = PROVIDER_RUNTIMES.find((runtime) => runtime.id === 'pi')!;
    const env = pi.loginEnvironment!('/root', {
      provider: 'pi',
      kind: 'api-key',
      credential: 'oc-key',
    });
    expect(env).toMatchObject({
      OPENCODE_API_KEY: 'oc-key',
      SWITCH_PI_LOGIN_PROVIDER: 'opencode-go',
      // Selected once the extension has pointed the provider elsewhere.
      SWITCH_PI_LOGIN_MODEL: 'opencode-go/kimi-k3.1-pro',
      SWITCH_PI_OPENCODE_GO_BASE_URL: '',
      SWITCH_PI_OPENAI_CODEX_BASE_URL: '',
      ANTHROPIC_API_KEY: '',
      AWS_BEARER_TOKEN_BEDROCK: '',
    });
    // A model provider's key blanks the OpenCode Go key and the ChatGPT base URL in turn.
    const keyed = pi.loginEnvironment!('/root', {
      provider: 'pi',
      kind: 'model-key',
      credential: modelKeyLoginCredential({ provider: 'anthropic', key: 'k' }),
    });
    expect(keyed).toMatchObject({
      ANTHROPIC_API_KEY: 'k',
      OPENCODE_API_KEY: '',
      SWITCH_PI_OPENAI_CODEX_BASE_URL: '',
    });
  });

  it('offer a ChatGPT sign-in through a browser for Pi and Cline on a box alone', () => {
    for (const id of ['pi', 'cline']) {
      const runtime = PROVIDER_RUNTIMES.find((each) => each.id === id)!;
      expect(runtime.browserSignIn, id).toEqual({ account: 'ChatGPT', cloudOnly: true });
      expect(runtime.box?.browserSignIn, id).toBe(true);
      expect(runtime.box?.signInProxyHost, id).toBe('auth.openai.com');
      // A ChatGPT sign-in is never given on a machine of the person's own.
      expect(runtime.loginKinds, id).not.toContain('auth-json');
    }
    expect(
      supportWire(PROVIDER_RUNTIMES.find((each) => each.id === 'pi')!).browser_sign_in
    ).toEqual({ account: 'ChatGPT', cloud_only: true });
    expect(
      supportWire(PROVIDER_RUNTIMES.find((each) => each.id === 'codex')!).browser_sign_in
    ).toEqual({ account: 'ChatGPT' });
  });

  it('keep sign-in files on a box only for a kept browser sign-in', () => {
    expect(
      PROVIDER_RUNTIMES.filter((runtime) => keepsSignInFiles(runtime.box))
        .map(({ id }) => id)
        .sort()
    ).toEqual(['antigravity', 'cursor', 'muse', 'qwen']);
  });
});
