/**
 * A rule an `agent-rule` link suggested, as the agent's settings in Switch
 * Console show it: a draft on top of the saved policy until Save or Discard,
 * gone once the settings close without either or the window leaves them
 * before they show it, never left by a link the person declined to follow at
 * the prompt about unsaved changes, and refused where the server says the
 * person looking may not let more in.
 */
import { ownerOnlyPolicy } from '@switch-console/chat-ui/model/owner-policy';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { AgentAddressing } from '@shared/core/switch-servers/switch-servers';

const workspaces = vi.hoisted(() => ({
  getAddressingPolicy: vi.fn(),
  updateAddressingPolicy: vi.fn(),
  listRooms: vi.fn(),
  listRoomGroups: vi.fn(),
  listExternalUsers: vi.fn(),
  listAgents: vi.fn(),
  listBridges: vi.fn(),
}));

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const managedAgents = vi.hoisted(() => ({ list: vi.fn() }));

// `viewState` because navigating saves the navigation snapshot a second later
// (`snapshot-registry`), which can land while this file is still running.
vi.mock('@renderer/lib/ipc', () => ({
  events: { on: () => () => {} },
  rpc: { workspaces, managedAgents, viewState: { save: () => Promise.resolve() } },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { activeServerId: 'srv-1', servers: [] },
}));
vi.mock('@renderer/features/switch-servers/use-my-identities', () => ({
  useMyIdentities: () => ({ identities: [] }),
}));
vi.mock('@renderer/lib/layout/navigation-provider', () => ({
  useNavigate: () => ({ navigate: () => {} }),
}));

import { openConsoleLink } from '@renderer/features/deeplinks/open-console-link';
import { AddressingPolicyRow } from '@renderer/features/locations/components/settings-view/sections/addressing-policy-settings-section';
import { suggestRule, takeSuggestedRule } from '@renderer/features/managed-agents/rule-suggestions';
import { appState } from '@renderer/lib/stores/app-state';

const SAVED = ownerOnlyPolicy();
const SUGGESTION = {
  users: [],
  usernames: ['alice'],
  agents: [],
  rooms: [],
  anyone: false,
  roomGroups: [],
};

let host: HTMLDivElement;
let root: Root;
let client: QueryClient;

beforeEach(() => {
  host = document.createElement('div');
  document.body.appendChild(host);
  root = createRoot(host);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  answer({ policy: SAVED, canWiden: true });
  workspaces.updateAddressingPolicy.mockResolvedValue(undefined);
  workspaces.listRooms.mockResolvedValue([]);
  workspaces.listRoomGroups.mockResolvedValue([]);
  workspaces.listExternalUsers.mockResolvedValue([{ id: 'ext-1', username: 'alice' }]);
  workspaces.listAgents.mockResolvedValue([{ id: 'agent-1', name: 'reviewer' }]);
  workspaces.listBridges.mockResolvedValue([]);
  managedAgents.list.mockResolvedValue([{ agentId: 'agent-1', name: 'reviewer' }]);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  takeSuggestedRule('srv-1', 'agent-1');
  appState.navigation.setLeaveGuard(null);
  vi.clearAllMocks();
});

function answer(addressing: AgentAddressing) {
  workspaces.getAddressingPolicy.mockResolvedValue(addressing);
}

async function settle() {
  for (let i = 0; i < 3; i++) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
}

const row = (
  <AddressingPolicyRow
    workspaceId="ws-1"
    serverId="srv-1"
    agentId="agent-1"
    agentName="reviewer"
    showName={false}
  />
);

function withQueries(node: React.ReactNode) {
  return <QueryClientProvider client={client}>{node}</QueryClientProvider>;
}

async function show(tree: React.ReactNode) {
  await act(async () => root.render(tree));
  await settle();
}

const open = () => show(withQueries(row));
const close = () => show(withQueries(null));

/** Move the window onto the agent's settings, as following its link does. */
const toSettings = () =>
  act(() =>
    appState.navigation.navigate('managedAgent', {
      serverId: 'srv-1',
      agentId: 'agent-1',
      name: 'reviewer',
      section: 'settings',
    })
  );
const elsewhere = () =>
  act(() => appState.navigation.navigate('serverAgents', { serverId: 'srv-1' }));

/**
 * Follow a link suggesting alice from elsewhere, with unsaved changes there:
 * `leave` is the person's answer to the prompt about them.
 */
async function followFromUnsavedChanges(leave: boolean) {
  elsewhere();
  appState.navigation.setLeaveGuard(() => Promise.resolve(leave));
  await act(async () =>
    openConsoleLink('switchdash://open/agent-rule/agent-1?allow_username=alice')
  );
  appState.navigation.setLeaveGuard(null);
}

function draft(): HTMLElement | null {
  return host.querySelector('[role="region"][aria-label="Suggested rule"]');
}

/** The first element on the page whose own text starts with `text`. */
function textStarting(text: string): Element {
  const found = [...host.querySelectorAll('span, li')].find((el) =>
    el.textContent?.trim().startsWith(text)
  );
  expect(found, `no element reading ${text}`).toBeDefined();
  return found as Element;
}

/** Whether `later` comes after `earlier` on the page. */
function follows(earlier: Element, later: Element): boolean {
  return (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;
}

const OWNER_ONLY_WIDENS = 'Only its owner can let more people or agents talk to this agent.';

function button(label: string): HTMLButtonElement {
  const found = [...(draft()?.querySelectorAll('button') ?? [])].find(
    (b) => b.textContent?.trim() === label
  );
  expect(found, `no ${label} button on the draft`).toBeDefined();
  return found as HTMLButtonElement;
}

it('shows the rule a link suggested as a draft on the saved policy', async () => {
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  await open();

  expect(draft()?.textContent).toContain('This link suggests letting alice talk to it in any room');
  expect(workspaces.updateAddressingPolicy).not.toHaveBeenCalled();
});

it("shows the draft under the setting's title and hint, above its rules", async () => {
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  await open();

  const shown = draft() as HTMLElement;
  expect(follows(textStarting('Who can talk to your agent'), shown)).toBe(true);
  expect(follows(textStarting('Rules say exactly who can talk to it'), shown)).toBe(true);
  expect(follows(shown, textStarting('Rule 1'))).toBe(true);
});

it('shows it under StrictMode, which mounts the settings twice', async () => {
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  // At the root: React mounts twice only what is placed inside StrictMode, so
  // one nested under a provider placed outside it would change nothing.
  await show(<StrictMode>{withQueries(row)}</StrictMode>);

  expect(draft()).not.toBeNull();
});

it('shows a rule a link suggests while the settings are already open', async () => {
  toSettings();
  await open();
  expect(draft()).toBeNull();

  await act(async () => suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation));
  toSettings();
  await settle();

  expect(draft()).not.toBeNull();
});

it('saves the saved policy with the rule added, and the draft is gone for good', async () => {
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  await open();

  await act(async () => button('Save').click());
  await settle();

  expect(workspaces.updateAddressingPolicy).toHaveBeenCalledWith({
    workspaceId: 'ws-1',
    agentId: 'agent-1',
    policy: {
      rules: [
        ...SAVED.rules,
        {
          rooms: '*',
          room_groups: '*',
          users: ['ext-1'],
          agents: [],
          owner: false,
          owner_agents: false,
        },
      ],
    },
  });
  expect(draft()).toBeNull();

  await close();
  await open();
  expect(draft()).toBeNull();
});

it('discards the draft without saving, and it does not come back', async () => {
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  await open();

  await act(async () => button('Discard').click());
  await settle();

  expect(draft()).toBeNull();
  expect(workspaces.updateAddressingPolicy).not.toHaveBeenCalled();

  await close();
  await open();
  expect(draft()).toBeNull();
});

it('does not bring the draft back after leaving the settings without saving or discarding', async () => {
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  await open();
  expect(draft()).not.toBeNull();

  await close();
  await open();

  expect(draft()).toBeNull();
  expect(workspaces.updateAddressingPolicy).not.toHaveBeenCalled();
});

it('does not show a rule whose link was left while the agent’s page was still loading', async () => {
  // The link leaves the rule waiting and opens the settings, which have not
  // shown yet when the person goes elsewhere.
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  toSettings();
  elsewhere();

  toSettings();
  await open();

  expect(draft()).toBeNull();
});

it('shows the newer of two links followed while the agent’s page was loading', async () => {
  suggestRule('srv-1', 'agent-1', { ...SUGGESTION, usernames: ['bob'] }, appState.navigation);
  toSettings();
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  toSettings();
  await open();

  expect(draft()?.textContent).toContain('This link suggests letting alice talk to it in any room');
});

it('leaves no rule behind when the person stays at the prompt about unsaved changes', async () => {
  await followFromUnsavedChanges(false);

  // Straight to the settings, with nothing else in between.
  toSettings();
  await open();

  expect(draft()).toBeNull();
});

it('shows the rule once the person agrees at that prompt to leave their changes', async () => {
  await followFromUnsavedChanges(true);
  await open();

  expect(draft()?.textContent).toContain('This link suggests letting alice talk to it in any room');
});

it('refuses the rule where the server says the person looking may not let more in', async () => {
  answer({ policy: SAVED, canWiden: false });
  suggestRule('srv-1', 'agent-1', SUGGESTION, appState.navigation);
  await open();

  expect(draft()).toBeNull();
  const alert = host.querySelector('[role="alert"]') as HTMLElement;
  expect(alert.textContent).toContain(OWNER_ONLY_WIDENS);
  expect(host.textContent?.split(OWNER_ONLY_WIDENS)).toHaveLength(2);
  expect(follows(textStarting('Who can talk to your agent'), alert)).toBe(true);
});
