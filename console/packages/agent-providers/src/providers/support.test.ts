import { describe, expect, it } from 'vitest';
import { signsInThroughVertex } from '../vertex-login';
import { PROVIDER_RUNTIMES } from './registry';
import { keepsSignInFiles, loginVariables, supportWire } from './support';
import registered from './support.json';

describe("each provider's capabilities", () => {
  it('are the ones support.json names, which switch-core holds its own to', () => {
    expect(Object.fromEntries(PROVIDER_RUNTIMES.map((r) => [r.id, supportWire(r)]))).toEqual(
      registered
    );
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
      // The box asks its proxy for a sign-in host only before a browser sign-in.
      if (box?.browserSignIn) expect(box.signInProxyHost, id).not.toBeNull();
      // A box can sign a provider in only through a browser or a login it is given.
      if (box) expect(box.browserSignIn || box.loginKinds.length > 0, id).toBe(true);
    }
  });

  it('name the variables a given key goes in, for a key the agents hold on a box', () => {
    const variables = (id: string) =>
      loginVariables(PROVIDER_RUNTIMES.find((runtime) => runtime.id === id)!);
    expect(variables('claude').sort()).toEqual(['ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN']);
    expect(variables('cursor')).toEqual(['CURSOR_API_KEY']);
    expect(variables('copilot')).toEqual(['COPILOT_GITHUB_TOKEN']);
    expect(variables('droid')).toEqual(['FACTORY_API_KEY']);
    expect(variables('cline')).toEqual(['CLINE_API_KEY']);
    expect(variables('junie')).toEqual(['JUNIE_API_KEY']);
    // A sign-in file goes in a folder, not a variable.
    expect(variables('codex')).toEqual([]);
    expect(variables('kiro')).toEqual([]);
  });

  it('keep sign-in files on a box only for a kept browser sign-in', () => {
    expect(
      PROVIDER_RUNTIMES.filter((runtime) => keepsSignInFiles(runtime.box)).map(({ id }) => id)
    ).toEqual(['antigravity', 'cursor']);
  });
});
