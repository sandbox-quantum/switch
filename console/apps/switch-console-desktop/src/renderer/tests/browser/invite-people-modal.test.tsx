/**
 * Inviting people to a workspace from the switcher.
 *
 * What matters is that the link is always handed over — whether or not the
 * e-mail went out, it is the one moment it can be shown — that the notice says
 * truthfully what happened to the e-mail, and that only live invitations offer
 * Revoke.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const listInvitations = vi.hoisted(() => vi.fn());
const createInvitation = vi.hoisted(() => vi.fn());
const revokeInvitation = vi.hoisted(() => vi.fn());
const byId = vi.hoisted(() => vi.fn());
const serverById = vi.hoisted(() => vi.fn());
const listJoinDomains = vi.hoisted(() => vi.fn());
const addJoinDomain = vi.hoisted(() => vi.fn());
const removeJoinDomain = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  window.electronAPI ??= {
    invoke: () => Promise.resolve(undefined),
    eventOn: () => () => {},
    eventSend: () => {},
  } as unknown as typeof window.electronAPI;
});

vi.mock('@renderer/lib/ipc', () => ({
  rpc: {
    workspaces: {
      listInvitations,
      createInvitation,
      revokeInvitation,
      listJoinDomains,
      addJoinDomain,
      removeJoinDomain,
    },
  },
  events: { on: () => () => {}, emit: () => {} },
}));

vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { byId },
}));

vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { serverById },
}));

import { Dialog } from '@switch-console/chat-ui/primitives/dialog';
import { InvitePeopleModal } from '@renderer/features/workspaces/invite-people-modal';
import { modalStore } from '@renderer/lib/modal/modal-store';
import { administersWorkspace } from '@shared/core/workspaces/workspaces';

const onClose = vi.fn();

function workspace(role: 'admin' | 'member') {
  return {
    id: 'ws-1',
    serverId: 'srv-1',
    name: 'Acme',
    tenantId: 't1',
    slug: 'acme',
    role,
    createdAt: '',
    updatedAt: '',
  };
}

function server(managed: boolean, managementKind: 'local' | 'remote' | null) {
  return { id: 'srv-1', managed, managementKind };
}

function invitation(overrides: Record<string, unknown>) {
  return {
    id: 'inv-1',
    role: 'member',
    email: null,
    expiresAt: new Date(Date.now() + 86_400_000).toISOString(),
    usesRemaining: 1,
    revokedAt: null,
    createdAt: new Date().toISOString(),
    ...overrides,
  };
}

let container: HTMLDivElement | null = null;
let root: Root | null = null;

beforeEach(() => {
  listInvitations.mockReset();
  createInvitation.mockReset();
  revokeInvitation.mockReset();
  byId.mockReset().mockReturnValue(workspace('admin'));
  serverById.mockReset().mockReturnValue(server(false, null));
  listJoinDomains.mockReset().mockResolvedValue({ kind: 'unsupported' });
  addJoinDomain.mockReset().mockResolvedValue(undefined);
  removeJoinDomain.mockReset().mockResolvedValue(undefined);
  onClose.mockReset();
  modalStore.closeGuardActive = false;
});

afterEach(async () => {
  if (root) await act(async () => root!.unmount());
  container?.remove();
  container = null;
  root = null;
});

async function render(): Promise<HTMLElement> {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  await act(async () =>
    root!.render(
      <QueryClientProvider client={client}>
        <Dialog open onOpenChange={() => {}}>
          <InvitePeopleModal workspaceId="ws-1" onSuccess={() => {}} onClose={onClose} />
        </Dialog>
      </QueryClientProvider>
    )
  );
  await settle();
  return document.body;
}

async function settle(): Promise<void> {
  for (let i = 0; i < 8; i++) await act(async () => await Promise.resolve());
}

function button(el: HTMLElement, label: string): HTMLButtonElement {
  const found = [...el.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
    b.textContent?.includes(label)
  );
  expect(found, `no ${label} button`).toBeDefined();
  return found!;
}

async function type(input: HTMLInputElement, value: string): Promise<void> {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

describe('the invite-people modal', () => {
  it('is offered to admins, not members', () => {
    expect(administersWorkspace(workspace('admin') as never)).toBe(true);
    expect(administersWorkspace(workspace('member') as never)).toBe(false);
  });

  it('explains instead of offering a form on a server running on this computer', async () => {
    serverById.mockReturnValue(server(true, 'local'));
    const el = await render();

    expect(el.textContent).toContain('People elsewhere can’t reach it');
    expect(el.querySelector('#invite-people-email')).toBeNull();
    expect(listInvitations).not.toHaveBeenCalled();
    expect(createInvitation).not.toHaveBeenCalled();
    await act(async () => button(el, 'Close').click());
    expect(onClose).toHaveBeenCalled();
  });

  it('keeps the form on a server Console runs on an SSH host', async () => {
    serverById.mockReturnValue(server(true, 'remote'));
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    const el = await render();

    expect(el.querySelector('#invite-people-email')).not.toBeNull();
    expect(el.textContent).not.toContain('People elsewhere can’t reach it');
  });

  it('asks only for e-mails and a role, with no expiry or uses', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    const el = await render();

    expect(el.querySelector('[aria-label="Role"]')!.textContent).toContain('Member');
    expect(el.querySelector('[aria-label="Link expires after"]')).toBeNull();
    expect(el.querySelector('#invite-people-uses')).toBeNull();
    expect(button(el, 'Send invite').disabled).toBe(true);
  });

  it('sends one single-use, week-long invite per address, and says who was e-mailed', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    createInvitation.mockImplementation(async ({ email }: { email: string }) => ({
      invitation: invitation({ email }),
      link: `https://switch.example.com/invite#token=tok-${email}`,
      emailDelivery: 'sent',
    }));
    const el = await render();

    await type(el.querySelector<HTMLInputElement>('#invite-people-email')!, 'ada@example.com, ');
    expect(el.querySelectorAll('[data-testid="invite-email-chip"]')).toHaveLength(1);
    await type(el.querySelector<HTMLInputElement>('#invite-people-email')!, 'bo@example.com');
    await act(async () => button(el, 'Send invites').click());
    await settle();

    expect(createInvitation.mock.calls.map(([input]) => input)).toEqual([
      {
        workspaceId: 'ws-1',
        role: 'member',
        email: 'ada@example.com',
        expiresInHours: 168,
        usesRemaining: 1,
      },
      {
        workspaceId: 'ws-1',
        role: 'member',
        email: 'bo@example.com',
        expiresInHours: 168,
        usesRemaining: 1,
      },
    ]);
    expect(el.textContent).toContain(
      'Invites emailed to 2 people: ada@example.com, bo@example.com'
    );
    // Nothing to pass on: each person has their link in their inbox.
    expect(el.querySelector('#invite-people-link-0')).toBeNull();
  });

  it("won't send while an entry isn't an e-mail address", async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    const el = await render();

    await type(
      el.querySelector<HTMLInputElement>('#invite-people-email')!,
      'ada@example.com nope '
    );

    expect(el.textContent).toContain('Not an email address: nope');
    expect(button(el, 'Send invites').disabled).toBe(true);
  });

  it('says up front that a server without mail sends nothing, then gives a link per person', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: false });
    createInvitation.mockImplementation(async ({ email }: { email: string }) => ({
      invitation: invitation({ email }),
      link: `https://switch.example.com/invite#token=tok-${email}`,
      emailDelivery: 'not_configured',
    }));
    const el = await render();

    expect(el.textContent).toContain('Email isn’t set up on this server, so nothing is sent');
    await type(
      el.querySelector<HTMLInputElement>('#invite-people-email')!,
      'ada@example.com bo@example.com'
    );
    await act(async () => button(el, 'Create invites').click());
    await settle();

    expect(el.textContent).toContain('Email isn’t set up on this server, so nothing was sent');
    expect(el.querySelector<HTMLInputElement>('#invite-people-link-0')!.value).toContain(
      'tok-ada@example.com'
    );
    expect(el.querySelector<HTMLInputElement>('#invite-people-link-1')!.value).toContain(
      'tok-bo@example.com'
    );
    expect(el.textContent).not.toMatch(/\d+ uses?\b/);

    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    expect(el.textContent).toContain('Join as Member · Expires');
    expect(el.textContent).toContain('they’re only shown here once');
    await act(async () => button(el, 'Copy all').click());
    await settle();
    expect(button(el, 'Copied')).toBeDefined();
    expect(writeText).toHaveBeenCalledWith(
      'ada@example.com - https://switch.example.com/invite#token=tok-ada@example.com\n' +
        'bo@example.com - https://switch.example.com/invite#token=tok-bo@example.com'
    );
  });

  it('works against a server older than e-mailed invitations', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: null });
    createInvitation.mockResolvedValue({
      invitation: invitation({ email: 'ada@example.com' }),
      link: 'https://switch.example.com/invite#token=tok-1',
      emailDelivery: 'unsupported',
    });
    const el = await render();

    expect(el.textContent).toContain('This server does not email invitations');
    await type(el.querySelector<HTMLInputElement>('#invite-people-email')!, 'ada@example.com');
    await act(async () => button(el, 'Create invite').click());
    await settle();

    expect(el.querySelector<HTMLInputElement>('#invite-people-link-0')!.value).toContain('tok-1');
  });

  it('makes a shareable link with its expiry and uses, defaulting to 7 days and 10 uses', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    createInvitation.mockResolvedValue({
      invitation: invitation({ usesRemaining: 25 }),
      link: 'https://switch.example.com/invite#token=tok-2',
      emailDelivery: 'not_requested',
    });
    const el = await render();

    await act(async () => button(el, 'Get a shareable link').click());
    expect(el.querySelector('#invite-people-email')).toBeNull();
    expect(el.querySelector('[aria-label="Link expires after"]')!.textContent).toContain('7 days');
    expect(el.querySelector<HTMLInputElement>('#invite-people-uses')!.value).toBe('10');
    await type(el.querySelector<HTMLInputElement>('#invite-people-uses')!, '25');
    await act(async () => button(el, 'Create link').click());
    await settle();

    expect(createInvitation).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      role: 'member',
      email: null,
      expiresInHours: 168,
      usesRemaining: 25,
    });
    expect(el.textContent).toContain('Joins as Member · Expires');
    expect(el.textContent).toContain('25 uses');
    expect(el.textContent).toContain('Shown once. Copy it before you close this.');
    expect(button(el, 'Copy link')).toBeDefined();
    expect(el.querySelector<HTMLInputElement>('#invite-people-link')!.value).toContain('tok-2');
  });

  it('refuses more uses than the server allows, and goes back to e-mail', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    const el = await render();

    await act(async () => button(el, 'Get a shareable link').click());
    await type(el.querySelector<HTMLInputElement>('#invite-people-uses')!, '500');
    expect(button(el, 'Create link').disabled).toBe(true);

    await act(async () => button(el, 'Invite by email').click());
    expect(el.querySelector('#invite-people-email')).not.toBeNull();
  });

  it('names each address the server refused', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    createInvitation.mockRejectedValue(new Error('Not an e-mail address'));
    const el = await render();

    await type(el.querySelector<HTMLInputElement>('#invite-people-email')!, 'ada@example.com');
    await act(async () => button(el, 'Send invite').click());
    await settle();

    const alert = el.querySelector('[role="alert"]')?.textContent ?? '';
    expect(alert).toContain('ada@example.com:');
    expect(alert).toContain('Not an e-mail address');
  });

  it('lists invitations and offers Revoke only on live ones', async () => {
    listInvitations.mockResolvedValue({
      emailEnabled: true,
      invitations: [
        invitation({ id: 'live', email: 'ada@example.com' }),
        invitation({ id: 'gone', revokedAt: new Date().toISOString() }),
        invitation({
          id: 'lapsed',
          expiresAt: new Date(Date.now() - 1000).toISOString(),
        }),
        invitation({ id: 'spent', usesRemaining: 0 }),
      ],
    });
    revokeInvitation.mockResolvedValue(invitation({ id: 'live' }));
    const el = await render();

    const rows = [...el.querySelectorAll<HTMLElement>('[data-testid="invitation-row"]')];
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining('Active'),
      expect.stringContaining('Revoked'),
      expect.stringContaining('Expired'),
      expect.stringContaining('Used up'),
    ]);
    expect(
      rows.filter((r) => r.textContent?.includes('Revoke') && !r.textContent.includes('Revoked'))
    ).toHaveLength(1);

    await act(async () => button(rows[0]!, 'Revoke').click());
    await settle();

    expect(revokeInvitation).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      invitationId: 'live',
    });
    expect(listInvitations).toHaveBeenCalledTimes(2);
  });

  it('resends a live e-mail invite as a fresh one and revokes the old', async () => {
    listInvitations.mockResolvedValue({
      emailEnabled: false,
      invitations: [
        invitation({ id: 'live', email: 'ada@example.com', role: 'admin' }),
        invitation({ id: 'link' }),
        invitation({
          id: 'lapsed',
          email: 'bo@example.com',
          expiresAt: new Date(Date.now() - 1000).toISOString(),
        }),
      ],
    });
    createInvitation.mockResolvedValue({
      invitation: invitation({ id: 'fresh', email: 'ada@example.com' }),
      link: 'https://switch.example.com/invite#token=tok-fresh',
      emailDelivery: 'not_configured',
    });
    revokeInvitation.mockResolvedValue(invitation({ id: 'live' }));
    const el = await render();

    const rows = [...el.querySelectorAll<HTMLElement>('[data-testid="invitation-row"]')];
    // E-mail invites, live or lapsed, can be resent; a shareable link can't.
    expect(rows.map((r) => r.textContent?.includes('Resend'))).toEqual([true, false, true]);
    await act(async () => button(rows[0]!, 'Resend').click());
    await settle();

    expect(createInvitation).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      role: 'admin',
      email: 'ada@example.com',
      expiresInHours: 168,
      usesRemaining: 1,
    });
    expect(revokeInvitation).toHaveBeenCalledWith({ workspaceId: 'ws-1', invitationId: 'live' });
    expect(el.querySelector<HTMLInputElement>('#invite-people-link-0')!.value).toContain(
      'tok-fresh'
    );
  });

  it('resends an expired invite without revoking it', async () => {
    listInvitations.mockResolvedValue({
      emailEnabled: true,
      invitations: [
        invitation({
          id: 'lapsed',
          email: 'bo@example.com',
          expiresAt: new Date(Date.now() - 1000).toISOString(),
        }),
      ],
    });
    createInvitation.mockResolvedValue({
      invitation: invitation({ id: 'fresh', email: 'bo@example.com' }),
      link: 'https://switch.example.com/invite#token=tok-fresh',
      emailDelivery: 'sent',
    });
    const el = await render();

    await act(async () => button(el, 'Resend').click());
    await settle();

    expect(revokeInvitation).not.toHaveBeenCalled();
    expect(el.textContent).toContain('Invite emailed to bo@example.com.');
  });

  it('offers the two roles there are', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    byId.mockReturnValue(workspace('admin'));
    const el = await render();

    await act(async () => el.querySelector<HTMLElement>('[aria-label="Role"]')!.click());
    await settle();

    const options = [...document.querySelectorAll('[role="option"]')].map((o) => o.textContent);
    expect(options).toEqual(['Member', 'Admin']);
  });
});

describe('joining by e-mail domain', () => {
  function section(): HTMLElement | null {
    return document.querySelector<HTMLElement>('[data-testid="join-domains-section"]');
  }

  it("offers only the admin's own domain, and opens the workspace to it", async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    listJoinDomains
      .mockResolvedValueOnce({
        kind: 'listed',
        domains: [],
        ownDomain: 'acme.example',
        ownDomainRefusal: null,
      })
      .mockResolvedValue({
        kind: 'listed',
        domains: ['acme.example'],
        ownDomain: 'acme.example',
        ownDomainRefusal: null,
      });
    await render();

    expect(section()!.textContent).toContain('Let anyone with an @acme.example address join');
    await act(async () => button(section()!, 'Allow').click());
    await settle();

    expect(addJoinDomain).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      domain: 'acme.example',
    });
    const rows = section()!.querySelectorAll('[data-testid="join-domain-row"]');
    expect(rows).toHaveLength(1);
    expect(section()!.textContent).not.toContain('Allow');
  });

  it('removes a domain', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    listJoinDomains.mockResolvedValue({
      kind: 'listed',
      domains: ['acme.example'],
      ownDomain: 'acme.example',
      ownDomainRefusal: null,
    });
    await render();

    await act(async () => button(section()!, 'Remove').click());
    await settle();

    expect(removeJoinDomain).toHaveBeenCalledWith({
      workspaceId: 'ws-1',
      domain: 'acme.example',
    });
  });

  it("shows why a public provider's domain cannot be added", async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    listJoinDomains.mockResolvedValue({
      kind: 'listed',
      domains: [],
      ownDomain: 'gmail.com',
      ownDomainRefusal:
        'gmail.com is a public e-mail provider, so opening the workspace to it would let anyone with an address there join',
    });
    await render();

    expect(section()!.textContent).toContain('gmail.com is a public e-mail provider');
    expect(section()!.textContent).not.toContain('Allow');
  });

  it('is left out on a server too old to have it', async () => {
    listInvitations.mockResolvedValue({ invitations: [], emailEnabled: true });
    await render();

    expect(section()).toBeNull();
  });
});
