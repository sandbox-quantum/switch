import { describe, expect, it } from 'vitest';
import { modelKeyLoginCredential } from '../model-key-login';
import { signsInThroughVertex } from '../vertex-login';
import { PROVIDER_RUNTIMES, type ProviderRuntime } from './registry';
import { GIVEN_LOGIN_VARIABLES, type GivenLoginCredential, supportWire } from './support';
import registered from './support.json';

describe("each provider's capabilities", () => {
  it('are the ones support.json names, which switch-core holds its own to', () => {
    const served = (runtime: ProviderRuntime) => ({
      ...supportWire(runtime),
      supports_auto_mode: runtime.supportsAutoMode,
      new_agent_auto_mode: runtime.newAgentAutoMode,
      new_agent_auto_approve: runtime.newAgentAutoApprove,
    });
    expect(Object.fromEntries(PROVIDER_RUNTIMES.map((r) => [r.id, served(r)]))).toEqual(registered);
  });

  it('agree with one another', () => {
    for (const runtime of PROVIDER_RUNTIMES) {
      const { id, loginKinds, loginEnvironment, localSignIn, browserSignIn, box } = runtime;
      // A login it can be given is one its sessions can be handed.
      expect(loginEnvironment !== null, id).toBe(loginKinds.length > 0);
      // This computer's sign-in is sent as its sign-in file.
      if (localSignIn) expect(loginKinds, id).toContain('auth-json');
      expect(loginKinds.includes('vertex'), id).toBe(signsInThroughVertex(id));
      if (box?.browserSignIn) expect(browserSignIn, id).not.toBeNull();
      for (const kind of box?.loginKinds ?? []) expect(loginKinds, id).toContain(kind);
      // Only a provider with no auto mode starts new agents with bypass on.
      if (runtime.newAgentAutoApprove) expect(runtime.supportsAutoMode, id).toBe(false);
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
});
