import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ManagedAgentView, OwnedMachine } from '@shared/core/managed-agents/managed-agents';
import { AgentPlacementModal, providerChange } from './agent-placement-modal';

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const update = vi.hoisted(() => vi.fn(async () => {}));
const owned = vi.hoisted(() => ({ machines: [] as OwnedMachine[] }));

vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { managedAgents: { update } },
}));
vi.mock('@renderer/lib/hooks/useFeatureFlags', () => ({ useFeatureFlags: () => ({}) }));
vi.mock('@renderer/lib/components/agent-icon', () => ({ AgentIcon: () => null }));
vi.mock('@renderer/features/managed-agents/use-managed-agents', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useOwnedMachines: () => ({ data: owned.machines, error: null }),
}));

function device(id: string, patch: Partial<OwnedMachine> = {}): OwnedMachine {
  return {
    id,
    name: id,
    kind: 'daemon',
    state: 'online',
    providers: [{ provider: 'claude', ready: true, problem: null }],
    acceptsLogins: false,
    browserSignIn: false,
    cloud: false,
    workspacesDir: null,
    os: null,
    lastSeenAt: null,
    local: null,
    ...patch,
  } as OwnedMachine;
}

const agent = {
  serverId: 's',
  agentId: 'a',
  name: 'helper',
  displayName: 'Helper',
  definition: { provider: 'claude', directory: '/work' },
  machine: { id: 'current', name: 'Current' },
  status: null,
} as unknown as ManagedAgentView;

let root: Root | null = null;
let container: HTMLDivElement | null = null;

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  root = null;
  container = null;
  update.mockClear();
});

async function render(machines: OwnedMachine[], onSuccess = vi.fn()) {
  owned.machines = machines;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () =>
    root!.render(
      createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        createElement(
          Dialog,
          { open: true },
          createElement(
            DialogContent,
            null,
            createElement(AgentPlacementModal, { agent, onSuccess, onClose: vi.fn() })
          )
        )
      )
    )
  );
  return document.body;
}

function row(view: HTMLElement, name: string): HTMLElement {
  const found = [...view.querySelectorAll<HTMLElement>('[role="radio"]')].find((each) =>
    each.textContent?.includes(name)
  );
  if (!found) throw new Error(`no row for ${name}`);
  return found;
}

async function pressConfirm() {
  await act(async () => {
    document.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', ctrlKey: true, bubbles: true })
    );
  });
  await act(async () => await Promise.resolve());
}

describe('the device and AI provider wizard', () => {
  it('labels and draws each device by its kind', async () => {
    const view = await render([
      device('current'),
      device('box', { local: { kind: 'ssh-host', sshHost: 'box.example.com' } }),
      device('cloudy', { kind: 'ec2', cloud: true }),
      device('desk', { kind: 'console' }),
      device('plain'),
      device('mine', { kind: 'console', local: { kind: 'this-computer' } }),
    ]);
    const cases = [
      ['box', 'SSH host', 'lucide-server'],
      ['cloudy', 'Switch Cloud', 'lucide-cloud'],
      ['desk', 'Computer', 'lucide-monitor'],
      ['plain', 'Standalone machine', 'lucide-server'],
      ['This computer', null, 'lucide-laptop'],
    ] as const;
    for (const [name, label, icon] of cases) {
      const each = row(view, name);
      if (label) expect(each.textContent).toContain(label);
      expect(each.querySelector(`svg.${icon}`)).not.toBeNull();
    }
  });

  it('moves on the confirm hotkey once a device is picked and the provider step reached', async () => {
    const onSuccess = vi.fn();
    const view = await render([device('current'), device('target')], onSuccess);

    await act(async () => row(view, 'target').click());
    await pressConfirm();
    expect(update).not.toHaveBeenCalled();
    await pressConfirm();

    expect(update).toHaveBeenCalledTimes(1);
    expect(update).toHaveBeenCalledWith({
      serverId: 's',
      agentId: 'a',
      changes: { definition: {}, machineId: 'target' },
    });
    expect(onSuccess).toHaveBeenCalledTimes(1);
  });

  it('moves to a device without its provider by switching to one that runs there, in one save', async () => {
    const view = await render([
      device('current'),
      device('codex-only', {
        providers: [
          { provider: 'codex', ready: true, problem: null, detail: null, loginHelps: true },
        ],
      }),
    ] as OwnedMachine[]);

    await act(async () => row(view, 'codex-only').click());
    await pressConfirm();
    expect(row(view, 'Codex').getAttribute('aria-checked')).toBe('true');
    expect(view.textContent).toContain('starts its conversations afresh');
    await pressConfirm();

    expect(update).toHaveBeenCalledWith({
      serverId: 's',
      agentId: 'a',
      changes: {
        definition: providerChange('codex'),
        machineId: 'codex-only',
      },
    });
    expect(providerChange('codex')).toMatchObject({
      provider: 'codex',
      model: null,
      advancedConfig: {},
    });
  });

  it('switches the provider on the device it runs on', async () => {
    const view = await render([
      device('current', {
        providers: [
          { provider: 'claude', ready: true, problem: null, detail: null, loginHelps: true },
          { provider: 'codex', ready: true, problem: null, detail: null, loginHelps: true },
        ],
      }),
    ] as OwnedMachine[]);

    await pressConfirm();
    await act(async () => row(view, 'Codex').click());
    await pressConfirm();

    expect(update).toHaveBeenCalledWith({
      serverId: 's',
      agentId: 'a',
      changes: { definition: providerChange('codex') },
    });
  });
});
