import {
  BROWSER_SIGN_IN_PROVIDERS,
  KEPT_LOGIN_FILES,
} from '@switch-console/plugins/browser-sign-in';
import { describe, expect, it } from 'vitest';
import { BOX_BROWSER_SIGN_IN, SIGN_IN_PROXY_HOSTS } from './box/gateway-logins';
import { isKeptLoginProvider } from './box/kept-logins';
import { launcherOrderSchema } from './box/launcher-protocol';
import { BOX_PROVIDERS, PROVIDERS } from './providers';

/**
 * What the five GA providers can do on a machine and on a box, as it was
 * before the per-provider lists became capability fields on the runtime
 * registry. The expected values are the old ones: the refactor must leave
 * each as it was.
 */
describe('the GA five, as before provider capabilities became data', () => {
  it('a box offers the same providers, and those put on Switch Cloud since', () => {
    // Cline, Copilot, Droid, Junie and Mistral Vibe run on a box with their own API key, kept
    // there, and DeepSeek Harness with its own through the gateway; Goose, Qwen Code, Pi and
    // Hermes with a model provider's key, through the gateway.
    expect([...BOX_PROVIDERS].sort()).toEqual([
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
  });

  it('a box signs the same providers in through a browser', () => {
    expect([...BOX_BROWSER_SIGN_IN].sort()).toEqual([
      'antigravity',
      'claude',
      // Flagged since: their ChatGPT sign-in, through Codex's.
      'cline',
      'codex',
      // Flagged providers since: Copilot by GitHub's device flow, Qwen Code by its subscription's.
      'copilot',
      'cursor',
      'muse',
      'pi',
      'qwen',
    ]);
  });

  it('a box asks its proxy for the same sign-in hosts', () => {
    expect({ ...SIGN_IN_PROXY_HOSTS }).toEqual({
      claude: 'platform.claude.com',
      codex: 'auth.openai.com',
      opencode: 'auth.openai.com',
      cursor: 'api2.cursor.sh',
      antigravity: 'oauth2.googleapis.com',
      copilot: 'github.com',
      muse: 'auth.meta.com',
      qwen: 'auth.qwen.ai',
      // Flagged since: their ChatGPT sign-in, through Codex's.
      pi: 'auth.openai.com',
      cline: 'auth.openai.com',
    });
  });

  it('a box keeps the same providers’ logins itself, and the launcher takes only theirs', () => {
    expect(PROVIDERS.filter(isKeptLoginProvider).sort()).toEqual([
      'antigravity',
      'cursor',
      'muse',
      'qwen',
    ]);
    expect(Object.keys(KEPT_LOGIN_FILES).sort()).toEqual(['antigravity', 'cursor', 'muse', 'qwen']);
    const takes = (kind: 'keep-login' | 'forget-login') =>
      PROVIDERS.filter(
        (provider) =>
          launcherOrderSchema.safeParse({
            kind,
            id: 1,
            provider,
            ...(kind === 'keep-login' ? { files: {} } : {}),
          }).success
      ).sort();
    expect(takes('keep-login')).toEqual(['antigravity', 'cursor', 'muse', 'qwen']);
    expect(takes('forget-login')).toEqual(['antigravity', 'cursor', 'muse', 'qwen']);
  });

  it('a machine signs the same providers in through a browser, and Copilot and Kiro by their device flows', () => {
    const ga = ['claude', 'codex', 'opencode', 'antigravity', 'cursor'];
    expect(BROWSER_SIGN_IN_PROVIDERS.filter((id) => ga.includes(id)).sort()).toEqual([
      'antigravity',
      'claude',
      'codex',
      'cursor',
      'opencode',
    ]);
    // Flagged providers signed in through a browser since (Pi and Cline on a box alone).
    expect(BROWSER_SIGN_IN_PROVIDERS.filter((id) => !ga.includes(id)).sort()).toEqual([
      'cline',
      'copilot',
      'kiro',
      'muse',
      'pi',
      // On a Switch Cloud box only (`keepLoginFiles`).
      'qwen',
    ]);
  });
});
