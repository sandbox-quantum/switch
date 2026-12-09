import { describe, expect, it } from 'vitest';
import { signsInThroughVertex } from '../vertex-login';
import { PROVIDER_RUNTIMES, type ProviderRuntime } from './registry';
import { supportWire } from './support';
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
    }
  });
});
