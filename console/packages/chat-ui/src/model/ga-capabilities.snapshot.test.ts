import { describe, expect, it } from 'vitest';
import { browserSignInAccount, providerChoices } from './buddy-setup';
import {
  browserSignInKind,
  keptOnCloudDevice,
  machineProviderOptions,
  providerLoginKinds,
  supportWithFlag,
} from './provider-catalogue';
import { REGISTERED_SUPPORT, registeredSupport } from './registered-provider-support.testing';

/**
 * What both apps offer for the five GA providers, as it was before the
 * per-provider lists became capability fields the server serves and Console's
 * registry holds. The expected values are the old ones: the refactor must
 * leave each as it was.
 */

const GA = ['claude', 'codex', 'opencode', 'antigravity', 'cursor'] as const;
const NAMES: Record<string, string> = {
  claude: 'Claude Code',
  codex: 'Codex',
  opencode: 'OpenCode',
  antigravity: 'Antigravity',
  cursor: 'Cursor CLI',
  kiro: 'Kiro CLI',
};

const kinds = (provider: string, thisComputer: boolean, cloud: boolean) =>
  // As a server without `additional_agent_providers` offers them: as before.
  providerLoginKinds(supportWithFlag(registeredSupport(provider), false), thisComputer, cloud).map(
    (kind) => `${kind.value}: ${kind.label}`
  );

describe('the GA five, as before provider capabilities became data', () => {
  it('a machine is offered the same logins to be given', () => {
    expect(Object.fromEntries(GA.map((id) => [id, kinds(id, false, false)]))).toEqual({
      claude: ['setup-token: Setup token', 'api-key: API key', 'vertex: Vertex AI'],
      codex: ['api-key: API key', 'auth-json: Sign-in file'],
      opencode: ['api-key: OpenCode Go API key', 'auth-json: Sign-in file'],
      antigravity: ['auth-json: Sign-in file', 'vertex: Vertex AI'],
      cursor: ['api-key: API key'],
    });
  });

  it("Console offers this computer's sign-in where a machine takes a sign-in file", () => {
    expect(Object.fromEntries(GA.map((id) => [id, kinds(id, true, false)]))).toEqual({
      claude: ['setup-token: Setup token', 'api-key: API key', 'vertex: Vertex AI'],
      codex: ['api-key: API key', "this-computer: This computer's sign-in"],
      opencode: ['api-key: OpenCode Go API key', "this-computer: This computer's sign-in"],
      antigravity: ["this-computer: This computer's sign-in", 'vertex: Vertex AI'],
      cursor: ['api-key: API key'],
    });
  });

  it('a Switch Cloud box is offered the same, fewer, logins', () => {
    for (const thisComputer of [false, true])
      expect(Object.fromEntries(GA.map((id) => [id, kinds(id, thisComputer, true)]))).toEqual({
        claude: ['setup-token: Setup token', 'api-key: API key', 'vertex: Vertex AI'],
        codex: ['api-key: API key'],
        opencode: ['api-key: OpenCode Go API key'],
        // The one entry not as before: a box fronts Antigravity's Vertex AI login (`antigravity/gateway.ts`).
        antigravity: ['vertex: Vertex AI'],
        cursor: [],
      });
  });

  it('the same providers sign in through a browser, on a machine and on a box', () => {
    const browser = (cloud: boolean) =>
      GA.filter(
        (id) => browserSignInKind(registeredSupport(id), cloud)?.value === 'browser'
      ).sort();
    expect(browser(false)).toEqual(['antigravity', 'claude', 'codex', 'cursor', 'opencode']);
    expect(browser(true)).toEqual(['antigravity', 'claude', 'codex', 'cursor']);
  });

  it('a box keeps the same providers’ sign-in itself', () => {
    expect(GA.filter((id) => keptOnCloudDevice(registeredSupport(id))).sort()).toEqual([
      'antigravity',
      'cursor',
    ]);
  });

  it('a browser sign-in names the same account', () => {
    expect(
      Object.fromEntries(
        GA.map((id) => [id, browserSignInAccount(registeredSupport(id), NAMES[id]!)])
      )
    ).toEqual({
      claude: 'Claude',
      codex: 'ChatGPT',
      opencode: 'ChatGPT',
      antigravity: 'Google',
      cursor: 'Cursor',
    });
  });

  it('the same providers can be picked on a cloud box before it has reported', () => {
    const onEveryCloudBox = REGISTERED_SUPPORT.filter((each) => each.cloud !== null);
    // Cline, Copilot, Droid, Junie, Mistral Vibe and DeepSeek Harness were put on Switch Cloud
    // since, with their own API key, and Goose, Qwen Code, Pi and Hermes with a model provider's.
    expect(onEveryCloudBox.map((each) => each.id).sort()).toEqual([
      'antigravity',
      'claude',
      'cline',
      'codex',
      'copilot',
      'cursor',
      'deepseek-harness',
      'droid',
      'goose',
      'hermes',
      'junie',
      'mistral-vibe',
      'muse',
      'opencode',
      'pi',
      'qwen',
    ]);
    const choices = providerChoices({
      options: machineProviderOptions(
        [...GA, 'kiro'].map((id) => ({ id, name: NAMES[id]! })),
        [],
        false
      ),
      deviceName: 'Switch Cloud',
      cloud: true,
      started: false,
      logins: () => ({
        kinds: [{ value: 'browser', label: 'Sign in with browser' }],
        browserNote: null,
      }),
      support: registeredSupport,
    });
    expect(choices.filter((choice) => !choice.disabled).map((choice) => choice.id)).toEqual([
      ...GA,
    ]);
  });

  it('a provider put on Switch Cloud with its own key can be picked there before the box has reported', () => {
    const choices = providerChoices({
      options: machineProviderOptions(
        [
          { id: 'copilot', name: 'GitHub Copilot' },
          { id: 'kiro', name: 'Kiro CLI' },
        ],
        [],
        false
      ),
      deviceName: 'Switch Cloud',
      cloud: true,
      started: false,
      logins: (id) => ({
        kinds: providerLoginKinds(registeredSupport(id), false, true),
        browserNote: null,
      }),
      support: registeredSupport,
    });
    expect(choices.filter((choice) => !choice.disabled).map((choice) => choice.id)).toEqual([
      'copilot',
    ]);
  });
});
