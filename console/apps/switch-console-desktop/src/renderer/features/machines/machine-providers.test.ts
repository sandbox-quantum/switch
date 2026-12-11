import { boxModelLogins } from '@switch-console/chat-ui/model/box-model-logins';
import { describe, expect, it, vi } from 'vitest';
import { allFeatureFlagsOff, type FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import type {
  MachineDetail,
  MachineProviderDetail,
} from '@shared/core/managed-agents/managed-agents';

vi.mock('@renderer/lib/ipc', () => ({ rpc: {}, events: { on: () => () => {} } }));
vi.mock('@renderer/features/locations/components/add-agent-modal/give-machine-login', () => ({
  GiveMachineLogin: () => null,
  GiveBoxModelLoginForm: () => null,
  machineLoginKinds: () => ({ kinds: [{ value: 'model-key', label: 'Model provider key' }] }),
}));

const { providerRow } = await import('./machine-providers');

const on: FeatureFlags = { ...allFeatureFlagsOff(), additional_agent_providers: true };

const box = {
  id: 'box-1',
  name: 'Switch Cloud',
  kind: 'ec2',
  state: 'online',
  providers: [],
  acceptsLogins: true,
  browserSignIn: true,
  modelLogins: true,
  cloud: true,
  workspacesDir: null,
  os: 'linux',
  local: null,
} as unknown as MachineDetail;

function goose(extra: Partial<MachineProviderDetail> = {}): MachineProviderDetail {
  return {
    provider: 'goose',
    ready: true,
    problem: null,
    detail: null,
    loginHelps: true,
    version: '1.62.0',
    authSource: 'sealed',
    checkedAt: null,
    ...extra,
  };
}

const anthropic = boxModelLogins([{ provider: 'model:anthropic', revision: 1, updatedAt: null }]);
const now = new Date('2026-12-11T12:00:00Z');

describe("a provider's row on a Switch Cloud box with model logins", () => {
  it('says it uses the box’s login, and can still be given its own', () => {
    const row = providerRow(goose(), box, now, [], on, anthropic);
    expect(row.source).toBe("Uses the box's Anthropic login");
    expect(row.canGive).toBe(true);
    expect(row.canRemove).toBe(false);
  });

  it('says its own login, which comes first, and offers no Sign in over it', () => {
    const row = providerRow(goose(), box, now, ['goose'], on, anthropic);
    expect(row.source).toBe('Sent from Switch Console');
    expect(row.canGive).toBe(false);
    expect(row.canRemove).toBe(true);
  });

  it('reads as before with no box login that fits, or none offered', () => {
    expect(providerRow(goose(), box, now, [], on, []).source).toBe('Sent from Switch Console');
    expect(providerRow(goose(), box, now, [], on, []).canGive).toBe(false);
    // Claude Code signs in with the box's Anthropic, Vertex AI or Bedrock login, not Groq.
    const groqOnly = boxModelLogins([{ provider: 'model:groq', revision: 1, updatedAt: null }]);
    const claude = providerRow(goose({ provider: 'claude' }), box, now, [], on, groqOnly);
    expect(claude.source).not.toContain('Uses the box');
  });

  it('says nothing of a box login for a provider not signed in yet, or signed in on the box itself', () => {
    expect(
      providerRow(goose({ ready: false, problem: 'not signed in' }), box, now, [], on, anthropic)
        .source
    ).toBeNull();
    expect(providerRow(goose({ authSource: 'local' }), box, now, [], on, anthropic).source).toBe(
      'On the device'
    );
  });
});
