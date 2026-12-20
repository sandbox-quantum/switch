// @vitest-environment jsdom
import { boxLoginRemoval, boxModelLogins } from '@switch-console/chat-ui/model/box-model-logins';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { allFeatureFlagsOff, type FeatureFlags } from '@shared/core/feature-flags/feature-flags';
import type {
  MachineDetail,
  MachineProviderDetail,
} from '@shared/core/managed-agents/managed-agents';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const recheckMachineProvider = vi.hoisted(() => vi.fn(async () => ({ operationId: 'op-1' })));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: {
    managedAgents: {
      machineGivenLogins: async () => [],
      machineListedLogins: async () => [],
      recheckMachineProvider,
      machineRecheckOutcome: async () => ({ state: 'pending' }),
    },
  },
}));
vi.mock('@renderer/features/locations/components/add-agent-modal/give-machine-login', () => ({
  GiveMachineLogin: () => null,
  GiveBoxModelLoginForm: () => null,
  machineLoginKinds: () => ({ kinds: [{ value: 'model-key', label: 'Model provider key' }] }),
}));
vi.mock('@renderer/lib/components/agent-icon', () => ({ AgentIcon: () => null }));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({ useFeatureFlags: () => ({}) }));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: () => {} }),
}));

const { MachineProviders, boxLoginCandidates, providerRow } = await import('./machine-providers');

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
    const row = providerRow(goose({ boxModelLogin: 'anthropic' }), box, now, [], on, anthropic);
    // Short enough for its column, said in full on hover.
    expect(row.source).toBe("Box's Anthropic login");
    expect(row.sourceDetail).toBe("Uses the box's Anthropic login");
    expect(row.canGive).toBe(true);
    expect(row.givesOwnLogin).toBe(true);
    expect(row.canRemove).toBe(false);
  });

  it('says its own login, which comes first, and offers no Sign in over it', () => {
    const row = providerRow(goose(), box, now, ['goose'], on, anthropic);
    expect(row.source).toBe('Sent from Switch Console');
    expect(row.canGive).toBe(false);
    expect(row.canRemove).toBe(true);
    // Removed, the box's login that fits takes over.
    expect(row.takeover).toBe('anthropic');
    expect(providerRow(goose(), box, now, ['goose'], on, []).takeover).toBeNull();
  });

  it('reads as before with no box login that fits, or none offered', () => {
    expect(providerRow(goose(), box, now, [], on, []).source).toBe('Sent from Switch Console');
    expect(providerRow(goose(), box, now, [], on, []).canGive).toBe(false);
    expect(providerRow(goose(), box, now, [], on, []).givesOwnLogin).toBe(false);
    // Claude Code signs in with the box's Anthropic, Vertex AI or Bedrock login, not Groq.
    const groqOnly = boxModelLogins([{ provider: 'model:groq', revision: 1, updatedAt: null }]);
    const claude = providerRow(goose({ provider: 'claude' }), box, now, [], on, groqOnly);
    expect(claude.source).not.toContain('Box');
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

  const both = boxModelLogins([
    { provider: 'model:anthropic', revision: 1, updatedAt: null },
    { provider: 'model:amazon-bedrock', revision: 1, updatedAt: null },
  ]);
  // The box refused its Anthropic login: Goose runs on Bedrock, Claude Code has no other.
  const onBedrock = goose({ boxModelLogin: 'amazon-bedrock' });
  const refused = goose({
    provider: 'claude',
    ready: false,
    problem: 'login expired',
    detail: "The box's Anthropic login didn't work: invalid x-api-key",
    boxModelLogin: 'anthropic',
  });

  it('says the box login the box reported, past a refused first one', () => {
    expect(providerRow(onBedrock, box, now, [], on, both).source).toBe(
      "Box's Amazon Bedrock login"
    );
    const claude = providerRow(refused, box, now, [], on, both);
    expect(claude.source).toBeNull();
    expect(claude.signIn.detail).toBe("The box's Anthropic login didn't work: invalid x-api-key");
    // Until the box has said, the first that fits.
    expect(
      providerRow(goose({ ready: false, problem: 'not signed in' }), box, now, [], on, both).source
    ).toBeNull();
    expect(providerRow(goose(), box, now, [], on, both).source).toBe('Sent from Switch Console');
  });

  it('offers no Remove for Antigravity on the box’s Vertex AI login, only for a sign-in the box keeps', () => {
    const vertex = boxModelLogins([{ provider: 'model:vertex', revision: 1, updatedAt: null }]);
    const onVertex = { ...box, antigravityVertex: true } as MachineDetail;
    const antigravity = (extra: Partial<MachineProviderDetail>) =>
      providerRow(goose({ provider: 'antigravity', ...extra }), onVertex, now, [], on, vertex);
    const onBoxLogin = antigravity({ boxModelLogin: 'vertex' });
    expect(onBoxLogin.source).toBe("Box's Vertex AI login");
    expect(onBoxLogin.canRemove).toBe(false);
    expect(antigravity({ authSource: 'local' }).canRemove).toBe(true);
    expect(antigravity({ authSource: 'local' }).removesGivenOnly).toBe(false);
  });

  it('says a Remove beside a sign-in the box keeps takes back only the login Switch gave', () => {
    const onVertex = { ...box, antigravityVertex: true } as MachineDetail;
    const kept = goose({ provider: 'antigravity', authSource: 'local' });
    const beside = providerRow(kept, onVertex, now, ['antigravity'], on, []);
    expect(beside.canRemove).toBe(true);
    expect(beside.removesGivenOnly).toBe(true);
    // Running on the login Switch gave, Remove takes away what its agents use.
    const onGiven = providerRow(
      goose({ provider: 'antigravity', authSource: 'sealed' }),
      onVertex,
      now,
      ['antigravity'],
      on,
      []
    );
    expect(onGiven.removesGivenOnly).toBe(false);
  });

  it('names on removal the providers the box reported using that login', () => {
    const machine = { ...box, providers: [onBedrock, refused] } as MachineDetail;
    const candidates = boxLoginCandidates(machine, on, []);
    expect(boxLoginRemoval('amazon-bedrock', candidates, both).signedOut).toEqual(['Goose']);
    expect(boxLoginRemoval('amazon-bedrock', candidates, both).moved).toEqual([]);
    const anthropicRemoval = boxLoginRemoval('anthropic', candidates, both);
    expect(anthropicRemoval.signedOut).not.toContain('Goose');
    expect(anthropicRemoval.moved.map((each) => each.name)).not.toContain('Goose');
    expect([...anthropicRemoval.signedOut, ...anthropicRemoval.moved.map((m) => m.name)]).toContain(
      'Claude Code'
    );
  });
});

function provider(patch: Partial<MachineProviderDetail>): MachineProviderDetail {
  return {
    provider: 'claude',
    ready: true,
    problem: null,
    detail: null,
    loginHelps: true,
    version: '2.1.0',
    authSource: 'local',
    checkedAt: '2026-01-01T00:00:00Z',
    ...patch,
  };
}

const machine = {
  id: 'laptop',
  name: 'laptop',
  kind: 'daemon',
  state: 'online',
  providers: [
    provider({}),
    provider({
      provider: 'kiro',
      ready: false,
      problem: 'not installed',
      version: null,
      authSource: null,
    }),
  ],
  acceptsLogins: false,
  browserSignIn: false,
  cloud: false,
  workspacesDir: null,
  os: null,
  local: null,
  lastSeenAt: null,
} as unknown as MachineDetail;

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
});

describe('MachineProviders', () => {
  it('offers Recheck on a provider reported not installed, and asks the machine to check it', async () => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    await act(async () =>
      root!.render(
        createElement(
          QueryClientProvider,
          { client: new QueryClient() },
          createElement(MachineProviders, { serverId: 's', machine })
        )
      )
    );
    const recheck = container.querySelector<HTMLButtonElement>(
      'button[aria-label="Recheck AWS Kiro on laptop"]'
    );
    expect(recheck).not.toBeNull();
    expect(recheck!.closest('tr')?.textContent).toContain('Not installed');
    await act(async () => recheck!.click());
    expect(recheckMachineProvider).toHaveBeenCalledWith({
      serverId: 's',
      machineId: 'laptop',
      provider: 'kiro',
    });
  });
});
