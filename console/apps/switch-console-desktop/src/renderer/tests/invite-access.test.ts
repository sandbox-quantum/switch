import { describe, expect, it, vi } from 'vitest';
import type { ServerState } from '@renderer/features/switch-servers/server-presentation';
import type { Workspace } from '@shared/core/workspaces/workspaces';

const facts = vi.hoisted(() => ({
  state: 'connected' as ServerState,
  mayInvite: true,
  server: { id: 'srv' } as unknown,
  onServer: 1,
}));

vi.mock('@renderer/features/switch-servers/server-presentation', () => ({
  serverState: () => facts.state,
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { serverById: () => facts.server },
}));
vi.mock('@renderer/features/switch-servers/workspace-admin', () => ({
  mayInviteToWorkspace: () => facts.mayInvite,
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { onServer: () => Array.from({ length: facts.onServer }) },
}));
vi.mock('@renderer/features/workspaces/organizations-in-directory', () => ({
  useOrganizationsInDirectory: () => false,
}));
vi.mock('@renderer/lib/modal/modal-provider', () => ({ useShowModal: () => () => {} }));

const { inviteAccess, inviteAccessFor, ORGANIZATION_ADMINS_ONLY, WORKSPACE_ADMINS_ONLY } =
  await import('@renderer/features/workspaces/invite-access');

const ALL_STATES: ServerState[] = [
  'host-unreachable',
  'not-running',
  'unreachable',
  'signed-out',
  'running-local',
  'connected',
];

function workspace(fields: Partial<Workspace>): Workspace {
  return {
    id: 'ws',
    serverId: 'srv',
    name: 'Default',
    tenantId: 'tenant',
    slug: 'default',
    role: 'admin',
    organizationId: null,
    organizationName: null,
    organizationRole: null,
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-01T00:00:00Z',
    ...fields,
  };
}

describe('who is offered an invitation', () => {
  it('opens the dialog for someone who may invite, on a connected server', () => {
    expect(
      inviteAccess({
        serverState: 'connected',
        unavailable: null,
        matched: true,
        mayInvite: true,
        inDirectory: false,
      })
    ).toEqual({ kind: 'allowed' });
  });

  it('greys it out for a member, naming workspace admins as the ones to ask', () => {
    expect(
      inviteAccess({
        serverState: 'connected',
        unavailable: null,
        matched: true,
        mayInvite: false,
        inDirectory: false,
      })
    ).toEqual({ kind: 'not-allowed', reason: WORKSPACE_ADMINS_ONLY });
  });

  it('names organization admins where the organization is shared across Switch products', () => {
    expect(
      inviteAccess({
        serverState: 'connected',
        unavailable: null,
        matched: true,
        mayInvite: false,
        inDirectory: true,
      })
    ).toEqual({ kind: 'not-allowed', reason: ORGANIZATION_ADMINS_ONLY });
  });

  it.each(ALL_STATES.filter((state) => state !== 'connected'))(
    'hides it on a server that is %s, even for an admin',
    (serverState) => {
      expect(
        inviteAccess({
          serverState,
          unavailable: null,
          matched: true,
          mayInvite: true,
          inDirectory: false,
        })
      ).toEqual({ kind: 'hidden' });
    }
  );

  it.each(['withdrawn', 'unmatched'] as const)(
    'hides it on a workspace that is %s',
    (unavailable) => {
      expect(
        inviteAccess({
          serverState: 'connected',
          unavailable,
          matched: true,
          mayInvite: true,
          inDirectory: false,
        })
      ).toEqual({ kind: 'hidden' });
    }
  );
});

describe('the invitation offered for a workspace the app holds', () => {
  it('reads the server and the role from the stores', () => {
    facts.mayInvite = false;
    try {
      expect(inviteAccessFor(workspace({ role: 'member' }), false)).toEqual({
        kind: 'not-allowed',
        reason: WORKSPACE_ADMINS_ONLY,
      });
    } finally {
      facts.mayInvite = true;
    }
  });

  it('hides it for a workspace whose server the app no longer lists', () => {
    facts.server = null;
    try {
      expect(inviteAccessFor(workspace({}), false)).toEqual({ kind: 'hidden' });
    } finally {
      facts.server = { id: 'srv' };
    }
  });

  it('hides it for a workspace not matched to the server yet, whose role is not known', () => {
    expect(inviteAccessFor(workspace({ tenantId: null, slug: null, role: null }), false)).toEqual({
      kind: 'hidden',
    });
  });

  it('hides it for a workspace no longer a member of', () => {
    expect(inviteAccessFor(workspace({ role: null }), false)).toEqual({ kind: 'hidden' });
  });
});
