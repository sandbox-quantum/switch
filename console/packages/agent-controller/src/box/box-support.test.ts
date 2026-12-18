import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  ANTIGRAVITY_GATEWAY_CHECKED_WITH,
  keepsSignInFiles,
  PROVIDER_RUNTIMES,
  QWEN_KEPT_SUBSCRIPTION_ENV,
} from '@switch-console/agent-providers';
import {
  BROWSER_SIGN_IN_PROVIDERS,
  KEPT_LOGIN_FILES,
} from '@switch-console/plugins/browser-sign-in';
import { describe, expect, it } from 'vitest';
import { BOX_PROVIDERS } from '../providers';

/**
 * What a runtime says Switch can do for a provider (`browserSignIn`, `box`),
 * held to the code that does it, which lives beside the controller rather
 * than in the runtime.
 */
describe("each runtime's sign-ins", () => {
  it('a browser sign-in is offered where browser-sign-in.ts can run it, and only there', () => {
    expect(
      PROVIDER_RUNTIMES.filter(
        (runtime) => runtime.browserSignIn !== null || runtime.box?.browserSignIn === true
      )
        .map((runtime) => runtime.id)
        .sort()
    ).toEqual([...BROWSER_SIGN_IN_PROVIDERS].sort());
  });

  it('a box keeps a browser sign-in where KEPT_LOGIN_FILES names its files, and only there', () => {
    expect(
      PROVIDER_RUNTIMES.filter((runtime) => keepsSignInFiles(runtime.box))
        .map((runtime) => runtime.id)
        .sort()
    ).toEqual(Object.keys(KEPT_LOGIN_FILES).sort());
  });
});

const REPO = join(__dirname, '../../../../..');
const read = (path: string) => readFileSync(join(REPO, path), 'utf8');

/**
 * The box image installs every provider a box offers (`BOX_PROVIDERS`), at
 * the version Install puts on a device, with its self-update off. The
 * command each is run by, and where its plugin pins it, are named here.
 */
const IMAGE: Record<string, { binary: string; arg?: string; pin?: [string, string] }> = {
  claude: { binary: 'claude' },
  codex: { binary: 'codex' },
  opencode: { binary: 'opencode' },
  cursor: { binary: 'agent' },
  antigravity: { binary: 'agy' },
  copilot: { binary: 'copilot', arg: 'COPILOT_VERSION', pin: ['copilot', 'COPILOT_VERSION'] },
  droid: { binary: 'droid', arg: 'DROID_VERSION', pin: ['droid', 'DROID_VERSION'] },
  cline: { binary: 'cline', arg: 'CLINE_VERSION', pin: ['cline', 'CLINE_VERSION'] },
  junie: { binary: 'junie', arg: 'JUNIE_BUILD', pin: ['junie', 'JUNIE_BUILD'] },
  qwen: { binary: 'qwen', arg: 'QWEN_VERSION', pin: ['qwen', 'QWEN_VERSION'] },
  goose: { binary: 'goose', arg: 'GOOSE_VERSION', pin: ['goose', 'GOOSE_VERSION'] },
  // In the image ahead of its Switch Cloud login: Pi reads no endpoint from
  // its environment, so the gateway can't front its key yet.
  pi: { binary: 'pi', arg: 'PI_VERSION', pin: ['pi', 'PI_VERSION'] },
  muse: { binary: 'muse', arg: 'MUSE_VERSION', pin: ['muse', 'MUSE_VERSION'] },
};

describe('the box image', () => {
  const dockerfile = read('deploy/hosted/box/image/Dockerfile');
  const env = dockerfile.slice(dockerfile.lastIndexOf('\nENV '));

  it('installs and runs every provider a box offers, at the version its plugin pins', () => {
    for (const id of BOX_PROVIDERS) expect(IMAGE[id], `${id} is not in the image`).toBeDefined();
    for (const [id, { binary, arg, pin }] of Object.entries(IMAGE)) {
      expect(dockerfile, id).toMatch(new RegExp(`/bin/${binary}"? --version`));
      if (!arg || !pin) continue;
      const pinned = read(`console/packages/plugins/src/agents/impl/${pin[0]}/index.ts`).match(
        new RegExp(`export const ${pin[1]} = '([^']+)'`)
      )?.[1];
      expect(pinned, id).toBeDefined();
      expect(dockerfile, id).toContain(`ARG ${arg}=${pinned}\n`);
    }
  });

  it('installs the agy Antigravity’s gateway models were checked with: a new agy needs them checked again', () => {
    expect(dockerfile).toContain(`ARG AGY_VERSION=${ANTIGRAVITY_GATEWAY_CHECKED_WITH}\n`);
  });

  it('turns off the self-update of every provider a box offers, as its sessions do', () => {
    for (const runtime of PROVIDER_RUNTIMES.filter((each) => BOX_PROVIDERS.includes(each.id)))
      for (const [name, value] of Object.entries(runtime.selfUpdateOffEnv))
        expect(env, runtime.id).toMatch(new RegExp(`\\b${name}=${value}\\b`));
  });

  it("keeps Qwen Code's usage statistics and models.dev catalogue off, which the egress would refuse", () => {
    // Qwen 0.29.7 otherwise calls Alibaba's RUM host and models.dev beside its
    // model endpoint; with this set it calls only the endpoint.
    expect(env).toMatch(/\bQWEN_USAGE_STATISTICS_ENABLED=false\b/);
  });

  it('lets Qwen Code run on the subscription sign-in the box keeps, where it is given no key', () => {
    expect(env).toMatch(new RegExp(`\\b${QWEN_KEPT_SUBSCRIPTION_ENV}=1\\b`));
  });

  it('leaves off Kiro and Mistral Vibe, until their terms allow it, and DeepSeek Harness, a 0.x preview', () => {
    for (const id of ['kiro', 'mistral-vibe', 'deepseek-harness']) {
      expect(BOX_PROVIDERS, id).not.toContain(id);
      expect(IMAGE[id], id).toBeUndefined();
    }
    expect(dockerfile).not.toMatch(/kiro-cli|vibe-acp|@deepseek-ai\/dsh/);
  });
});
