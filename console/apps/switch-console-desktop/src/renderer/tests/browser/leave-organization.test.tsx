/**
 * Leaving an organization from Settings → Account: the organizations listed
 * with Leave, and the dialog that shows what leaving does before anything
 * changes. What it shows is the server's preview, never worked out here; the
 * deletion of agents, devices and a Cloud machine needs its own tick; a
 * refusal holds Leave shut; and a refusal or an unreachable directory at the
 * moment of leaving is said in the server's words. Once left, the window goes
 * to a workspace still open on the server, or to the first-run picker there.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

const listMyOrganizations = vi.hoisted(() => vi.fn());
const leavePreview = vi.hoisted(() => vi.fn());
const leaveOrganization = vi.hoisted(() => vi.fn());
const showModal = vi.hoisted(() => vi.fn());
const refreshWorkspaces = vi.hoisted(() => vi.fn(async () => {}));
const navigate = vi.hoisted(() => vi.fn());
const toastSuccess = vi.hoisted(() => vi.fn());
const workspaces = vi.hoisted(() => ({ list: [] as Array<Record<string, unknown>> }));
const SERVER = vi.hoisted(() => ({
  id: 'srv-1',
  name: 'Switch Cloud',
  url: 'https://switch.example.test',
}));

vi.mock('@renderer/lib/ipc', () => ({
  rpc: { switchServers: { listMyOrganizations, leavePreview, leaveOrganization } },
  events: { on: () => () => {}, emit: () => {} },
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({
  useShowModal: (id: string) => (args: unknown) => showModal(id, args),
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    refresh: refreshWorkspaces,
    get workspaces() {
      return workspaces.list;
    },
    onServer: (serverId: string) => workspaces.list.filter((w) => w.serverId === serverId),
  },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { serverById: (id: string) => (id === SERVER.id ? SERVER : null) },
}));
vi.mock('@renderer/features/switch-servers/switch-cloud-store', () => ({
  isSwitchCloudServer: () => true,
}));
vi.mock('@renderer/lib/stores/app-state', () => ({
  appState: { navigation: { navigate } },
}));
vi.mock('sonner', () => ({ toast: { success: toastSuccess } }));

import { Dialog, DialogContent } from '@switch-console/chat-ui/primitives/dialog';
import { onboardingStore } from '@renderer/features/onboarding/onboarding-store';
import { YourOrganizations } from '@renderer/features/settings/pages/your-organizations';
import { LeaveOrganizationModal } from '@renderer/features/switch-servers/leave-organization-modal';
import { RpcError, serializeRpcError } from '@shared/lib/ipc/rpc-error';
import '@renderer/index.css';

const PREVIEW = {
  organization: { id: 'org-acme', name: 'Acme' },
  linked: true,
  workspaces: [
    {
      id: 't1',
      name: 'Acme HQ',
      handedOverTo: { id: 'u2', name: 'Bo Admin', email: 'admin@example.test' },
    },
  ],
  belongings: {
    agents: ['notes-bot'],
    machines: 1,
    cloudBoxes: 1,
    serviceConnections: 0,
    roomsKept: 0,
    handedOver: { rooms: 2 },
  },
  refusal: null as string | null,
};

const NOTHING_OWNED = {
  ...PREVIEW,
  belongings: {
    agents: [],
    machines: 0,
    cloudBoxes: 0,
    serviceConnections: 0,
    roomsKept: 0,
    handedOver: {},
  },
};

function gatewayError(status: number, detail: string, code?: string): RpcError {
  return new RpcError(
    serializeRpcError(
      Object.assign(new Error(`Switch gateway returned ${status}`), {
        name: 'GatewayError',
        kind: 'http',
        status,
        detail,
        ...(code ? { code } : {}),
      })
    )
  );
}

function workspace(id: string, serverId: string, role: string | null) {
  return { id, serverId, name: id, tenantId: `tenant-${id}`, slug: id, role };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  listMyOrganizations.mockReset();
  leavePreview.mockReset();
  leaveOrganization.mockReset().mockResolvedValue({ warning: null });
  showModal.mockReset();
  refreshWorkspaces.mockClear();
  onboardingStore.reset();
  navigate.mockReset();
  toastSuccess.mockReset();
  workspaces.list = [];
});

afterEach(async () => {
  await act(async () => root?.unmount());
  // A first run opened here is saved for the next launch, which the next test file would be.
  onboardingStore.reset();
  container?.remove();
  container = null;
  root = null;
});

async function render(node: ReactNode): Promise<void> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  await act(async () =>
    root!.render(<QueryClientProvider client={client}>{node}</QueryClientProvider>)
  );
  await settle();
}

async function settle(): Promise<void> {
  for (let i = 0; i < 20; i++) await act(async () => await Promise.resolve());
}

async function renderDialog() {
  const onSuccess = vi.fn();
  const onClose = vi.fn();
  await render(
    <Dialog open>
      <DialogContent>
        <LeaveOrganizationModal
          serverId="srv-1"
          serverName="Switch Cloud"
          organization={{ id: 'org-acme', name: 'Acme' }}
          onSuccess={onSuccess}
          onClose={onClose}
        />
      </DialogContent>
    </Dialog>
  );
  return { onSuccess, onClose };
}

function button(name: string): HTMLButtonElement {
  const found = [
    ...document.querySelectorAll<HTMLButtonElement>('button:not([data-slot="dialog-close"])'),
  ].find((each) => each.textContent?.trim() === name || each.getAttribute('aria-label') === name);
  if (!found) throw new Error(`no button ${name}`);
  return found;
}

async function click(el: HTMLElement): Promise<void> {
  await act(async () => el.click());
  await settle();
}

function checkbox(): HTMLElement | null {
  return document.querySelector<HTMLElement>('[data-slot="checkbox"]');
}

function text(): string {
  return document.body.textContent ?? '';
}

describe('Your organizations', () => {
  it('lists each organization once with Leave, and opens the dialog for the one chosen', async () => {
    listMyOrganizations.mockResolvedValue({
      kind: 'listed',
      organizations: [
        { id: 'org-acme', name: 'Acme', inWorkspace: true },
        { id: 'org-old', name: 'Old Co', inWorkspace: false },
      ],
    });

    await render(<YourOrganizations server={SERVER as never} />);

    expect(listMyOrganizations).toHaveBeenCalledWith('srv-1');
    const rows = [...document.querySelectorAll('[data-testid="your-organizations"] li')];
    expect(rows.map((row) => row.querySelector('p')?.textContent)).toEqual(['Acme', 'Old Co']);
    expect(rows[1]?.textContent).toContain('In none of its workspaces');
    expect(rows[0]?.textContent).not.toContain('In none of its workspaces');

    await click(button('Leave Acme'));
    expect(showModal).toHaveBeenCalledWith('leaveOrganizationModal', {
      serverId: 'srv-1',
      serverName: 'Switch Cloud',
      organization: { id: 'org-acme', name: 'Acme' },
    });
  });

  it('draws nothing on a server older than organizations', async () => {
    listMyOrganizations.mockResolvedValue({ kind: 'unsupported' });
    await render(<YourOrganizations server={SERVER as never} />);
    expect(container?.textContent).toBe('');
  });

  it('says so when the list cannot be read, and asks again on Retry', async () => {
    listMyOrganizations
      .mockRejectedValueOnce(gatewayError(500, 'The server could not list your organizations.'))
      .mockResolvedValue({ kind: 'listed', organizations: [] });

    await render(<YourOrganizations server={SERVER as never} />);
    expect(document.querySelector('[role="alert"]')?.textContent).toContain(
      'The server could not list your organizations.'
    );

    await click(button('Retry'));
    expect(text()).toContain('You’re not in any organization on Switch Cloud.');
  });
});

describe('the Leave dialog', () => {
  it('shows the workspace, the heir, what is deleted and Switch Trust, and holds Leave until the deletion is ticked', async () => {
    leavePreview.mockResolvedValue({ kind: 'preview', preview: PREVIEW });
    await renderDialog();

    expect(leavePreview).toHaveBeenCalledWith({ serverId: 'srv-1', organizationId: 'org-acme' });
    const workspacesList = document.querySelector('[data-testid="leave-workspaces"]')?.textContent;
    expect(workspacesList).toContain('Acme HQ');
    expect(workspacesList).toContain('Bo Admin');
    expect(workspacesList).toContain('admin@example.test');
    expect(text()).toContain('2 rooms');
    expect(text()).toContain('You’re also removed from Acme in Switch Trust.');
    expect(text()).toContain('Also delete notes-bot, your device and your Cloud machine');
    expect(text()).toContain('Leaving deletes them.');

    expect(button('Leave').disabled).toBe(true);
    await click(checkbox()!);
    expect(button('Leave').disabled).toBe(false);
    expect(leaveOrganization).not.toHaveBeenCalled();
  });

  it('leaves with the deletion confirmed, and goes to the workspace still open on the server', async () => {
    leavePreview.mockResolvedValue({ kind: 'preview', preview: PREVIEW });
    workspaces.list = [
      workspace('ws-acme', 'srv-1', null),
      workspace('ws-globex', 'srv-1', 'member'),
    ];
    const { onSuccess } = await renderDialog();

    await click(checkbox()!);
    await click(button('Leave'));

    expect(leaveOrganization).toHaveBeenCalledWith({
      serverId: 'srv-1',
      organizationId: 'org-acme',
      deleteOwned: true,
    });
    expect(refreshWorkspaces).toHaveBeenCalled();
    expect(onSuccess).toHaveBeenCalledWith({ warning: null });
    expect(toastSuccess).toHaveBeenCalledWith('You left Acme');
    expect(navigate).toHaveBeenCalledWith('server', { serverId: 'srv-1' });
    expect(onboardingStore.inProgress).toBe(false);
  });

  it('offers no deletion when there is nothing to delete, and opens the first-run picker when no workspace is left', async () => {
    leavePreview.mockResolvedValue({
      kind: 'preview',
      preview: { ...NOTHING_OWNED, linked: false },
    });
    workspaces.list = [workspace('ws-acme', 'srv-1', null), workspace('ws-home', 'srv-2', 'admin')];
    await renderDialog();

    expect(checkbox()).toBeNull();
    expect(text()).not.toContain('Switch Trust');
    expect(button('Leave').disabled).toBe(false);
    await click(button('Leave'));

    expect(leaveOrganization).toHaveBeenCalledWith({
      serverId: 'srv-1',
      organizationId: 'org-acme',
      deleteOwned: false,
    });
    // On the server just left, with a way back to the workspace on the other one.
    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(onboardingStore.serverId).toBe('srv-1');
    expect(onboardingStore.fromApp).toEqual({ workspaceId: 'ws-home' });
    expect(navigate).toHaveBeenCalledWith('noServer');
  });

  /**
   * Opened "from the app" with nowhere to go back to, the picker offered Back
   * to the app, which landed on the workspace just left: refused on every
   * read, with no way out. With no workspace open anywhere it is a first run.
   */
  it('opens the picker as a first run, with no way back, after leaving the only organization', async () => {
    leavePreview.mockResolvedValue({ kind: 'preview', preview: NOTHING_OWNED });
    workspaces.list = [workspace('ws-acme', 'srv-1', null)];
    await renderDialog();

    await click(button('Leave'));

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(onboardingStore.serverId).toBe('srv-1');
    expect(onboardingStore.via).toBe('cloud');
    expect(onboardingStore.fromApp).toBeNull();
    expect(onboardingStore.inProgress).toBe(true);
    expect(navigate).toHaveBeenCalledWith('noServer');
  });

  it('says the rooms the person started stay, and who gets nothing when no admin is left', async () => {
    leavePreview.mockResolvedValue({
      kind: 'preview',
      preview: {
        ...NOTHING_OWNED,
        workspaces: [{ id: 't1', name: 'Acme HQ', handedOverTo: null }],
        belongings: { ...NOTHING_OWNED.belongings, roomsKept: 1, handedOver: { room: 1 } },
      },
    });
    await renderDialog();

    expect(text()).toContain(
      'Acme HQ: no admin is left there to receive what you own, so it stays yours.'
    );
    expect(text()).not.toContain('handed over');
    expect(text()).toContain(
      'A room you started stays as it is, with the people in it; the organization’s admins can manage it.'
    );
  });

  it('counts the rooms the person started when there are several, and names one deletion as it', async () => {
    leavePreview.mockResolvedValue({
      kind: 'preview',
      preview: {
        ...NOTHING_OWNED,
        belongings: { ...NOTHING_OWNED.belongings, agents: ['notes-bot'], roomsKept: 3 },
      },
    });
    await renderDialog();

    expect(text()).toContain(
      '3 rooms you started stay as they are, with the people in them; the organization’s admins can manage them.'
    );
    expect(text()).toContain('Also delete notes-bot');
    expect(text()).toContain('Leaving deletes it.');
  });

  it('shows the refusal and keeps Leave shut', async () => {
    leavePreview.mockResolvedValue({
      kind: 'preview',
      preview: { ...PREVIEW, refusal: 'Make someone else an Org Admin first.' },
    });
    await renderDialog();

    expect(document.querySelector('[data-testid="leave-refusal"]')?.textContent).toBe(
      'Make someone else an Org Admin first.'
    );
    expect(button('Leave').disabled).toBe(true);
    await click(checkbox()!);
    expect(button('Leave').disabled).toBe(true);
  });

  it('shows a refusal for owned agents in the server’s words, and asks for the preview again', async () => {
    leavePreview
      .mockResolvedValueOnce({ kind: 'preview', preview: NOTHING_OWNED })
      .mockResolvedValue({ kind: 'preview', preview: PREVIEW });
    leaveOrganization.mockRejectedValue(
      gatewayError(409, 'You own notes-bot. Confirm deleting it to leave.', 'owns_agents')
    );
    const { onSuccess } = await renderDialog();

    await click(button('Leave'));

    const alert = [...document.querySelectorAll('[role="alert"]')].map((a) => a.textContent);
    expect(alert).toContain('You own notes-bot. Confirm deleting it to leave. You can try again.');
    expect(onSuccess).not.toHaveBeenCalled();
    expect(leavePreview).toHaveBeenCalledTimes(2);
    // The fresh preview lists the agent, and Leave waits for its tick.
    expect(text()).toContain('Also delete notes-bot');
    expect(button('Leave').disabled).toBe(true);
  });

  it('says plainly that WorkOS could not be reached, unticks the deletion and reads the preview again', async () => {
    leavePreview.mockResolvedValue({ kind: 'preview', preview: PREVIEW });
    leaveOrganization.mockRejectedValue(
      gatewayError(503, 'Switch couldn’t reach WorkOS. Nothing was changed.')
    );
    const { onSuccess } = await renderDialog();

    await click(checkbox()!);
    await click(button('Leave'));

    expect(document.querySelector('[role="alert"]')?.textContent).toBe(
      'Switch couldn’t reach WorkOS. Nothing was changed. You can try again.'
    );
    expect(onSuccess).not.toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    // Something ticked may already be gone: the box is cleared and the preview asked again.
    expect(leavePreview).toHaveBeenCalledTimes(2);
    expect(checkbox()?.hasAttribute('data-checked')).toBe(false);
    expect(button('Leave').disabled).toBe(true);
  });

  it('says so when what leaving would do cannot be read again after a failure', async () => {
    leavePreview
      .mockResolvedValueOnce({ kind: 'preview', preview: NOTHING_OWNED })
      .mockRejectedValue(gatewayError(500, 'The server could not read your agents.'));
    leaveOrganization.mockRejectedValue(
      gatewayError(503, 'Switch couldn’t reach WorkOS. Nothing was changed.')
    );
    await renderDialog();

    await click(button('Leave'));

    const alerts = [...document.querySelectorAll('[role="alert"]')].map((a) => a.textContent);
    expect(alerts).toContainEqual(
      expect.stringMatching(
        /^Switch couldn’t reach WorkOS\. Nothing was changed\. You can try again\. What leaving would do now couldn’t be read again: The server could not read your agents\./
      )
    );
    expect(button('Leave').disabled).toBe(true);
  });

  it('says it could not check, with Retry, when the preview fails', async () => {
    leavePreview
      .mockRejectedValueOnce(gatewayError(404, 'Not a member of this organization.'))
      .mockResolvedValue({ kind: 'preview', preview: NOTHING_OWNED });
    await renderDialog();

    expect(document.querySelector('[role="alert"]')?.textContent).toContain(
      'Not a member of this organization.'
    );
    expect(button('Leave').disabled).toBe(true);
    await click(button('Retry'));
    expect(button('Leave').disabled).toBe(false);
  });

  it('confirms plainly on a server older than the preview', async () => {
    leavePreview.mockResolvedValue({ kind: 'unsupported' });
    await renderDialog();

    expect(text()).toContain('You’ll no longer be part of Acme. Its admins can invite you back.');
    expect(button('Leave').disabled).toBe(false);
  });

  it('shows the server’s warning after leaving before moving on', async () => {
    leavePreview.mockResolvedValue({ kind: 'preview', preview: NOTHING_OWNED });
    leaveOrganization.mockResolvedValue({
      warning:
        'You were removed in WorkOS, but Switch couldn’t finish; it catches up within a day.',
    });
    workspaces.list = [workspace('ws-globex', 'srv-1', 'member')];
    const { onSuccess } = await renderDialog();

    await click(button('Leave'));

    expect(text()).toContain('You left Acme');
    expect(document.querySelector('[role="status"]')?.textContent).toContain('catches up');
    expect(onSuccess).not.toHaveBeenCalled();
    await click(button('Done'));
    expect(onSuccess).toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith('server', { serverId: 'srv-1' });
  });

  it('changes nothing when cancelled', async () => {
    leavePreview.mockResolvedValue({ kind: 'preview', preview: PREVIEW });
    const { onClose } = await renderDialog();

    await click(button('Cancel'));

    expect(onClose).toHaveBeenCalled();
    expect(leaveOrganization).not.toHaveBeenCalled();
  });
});
