import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { PROVIDER_RUNTIMES } from '../src/providers/registry';

// The scheduled CI lanes name the providers past the first five in several
// files, which nothing else ties together: a provider added to one and not
// the others would simply never run.
const PACKAGE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const REPO = path.resolve(PACKAGE, '../../..');
const read = (file: string) => readFileSync(path.join(REPO, file), 'utf8');

const LANE_PROVIDERS = [
  'copilot',
  'pi',
  'droid',
  'qwen',
  'cline',
  'goose',
  'junie',
  'mistral-vibe',
  'kiro',
  'deepseek-harness',
  'hermes',
  'muse',
].sort();

const secretOf = (provider: string) => `PROVIDER_ENV_${provider.toUpperCase().replace(/-/g, '_')}`;

describe('the scheduled provider lanes', () => {
  it('cover every provider runtime past the first five', () => {
    const firstFive = new Set(['claude', 'codex', 'opencode', 'antigravity', 'cursor']);
    expect(
      PROVIDER_RUNTIMES.map((runtime) => runtime.id)
        .filter((id) => !firstFive.has(id))
        .sort()
    ).toEqual(LANE_PROVIDERS);
  });

  it('have a conformance suite and a pinned install for each provider', () => {
    const install = read('console/packages/agent-providers/scripts/install-pinned-cli.sh');
    const pinned = [...install.matchAll(/^ {2}([a-z-]+)\)$/gm)].map((match) => match[1]).sort();
    expect(pinned).toEqual(LANE_PROVIDERS);
    for (const provider of LANE_PROVIDERS) {
      expect(
        existsSync(path.join(PACKAGE, 'src', provider, `${provider}.integration.test.ts`))
      ).toBe(true);
    }
  });

  it('run the same providers in the conformance workflow and the scheduled e2e lanes', () => {
    const conformance = read('.github/workflows/provider-conformance.yml');
    const listed = /PROVIDERS="([^"]+)"/.exec(conformance)?.[1]?.split(' ').sort();
    expect(listed).toEqual(LANE_PROVIDERS);

    const scheduled = read('.github/workflows/e2e-scheduled.yml');
    const matrix = /agent_type: \[([^\]]+)\]/.exec(scheduled)?.[1]?.split(', ').sort();
    expect(matrix).toEqual(LANE_PROVIDERS);
    const reported = /for provider in ([a-z -]+); do/.exec(scheduled)?.[1]?.split(' ').sort();
    expect(reported).toEqual(LANE_PROVIDERS);
  });

  it("read each provider's own secret wherever a lane signs it in", () => {
    const conformance = read('.github/workflows/provider-conformance.yml');
    const e2e = read('.github/workflows/e2e.yml');
    for (const provider of LANE_PROVIDERS) {
      const secret = secretOf(provider);
      expect(conformance).toContain(
        `HAS_${provider.replace(/-/g, '_')}: \${{ secrets.${secret} != '' }}`
      );
      expect(conformance).toContain(secret);
      // Once to see whether it is set, once to write the controller's file.
      const line = `inputs.agent_type == '${provider}' && secrets.${secret} ||`;
      expect(e2e.split(line)).toHaveLength(3);
      expect(e2e).toMatch(new RegExp(`^ {10}- ${provider}$`, 'm'));
    }
  });
});
