import { beforeEach, describe, expect, it, vi } from 'vitest';

const onServerInScope = vi.hoisted(() => vi.fn());
const statusFor = vi.hoisted(() => vi.fn());
const held = vi.hoisted(() => ({
  workspaces: [] as unknown[],
  serverId: 'srv-1' as string | null,
}));

vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: {
    onServerInScope,
    get workspaces() {
      return held.workspaces;
    },
    serverIdFor: () => held.serverId,
  },
}));
vi.mock('@renderer/features/switch-servers/switch-servers-store', () => ({
  switchServersStore: { statusFor },
}));

import {
  administersWorkspaceInScope,
  mayConnectMessagingApp,
  mayInviteToWorkspace,
} from '@renderer/features/switch-servers/workspace-admin';

function signedInAs(role: 'admin' | 'user') {
  statusFor.mockReturnValue({ user: { id: 'u-1', role } });
}

function inWorkspaceAs(role: 'admin' | 'member' | null) {
  onServerInScope.mockReturnValue({ id: 'ws-1', tenantId: 't-1', role });
}

describe('administersWorkspaceInScope', () => {
  beforeEach(() => {
    onServerInScope.mockReset().mockReturnValue(null);
    statusFor.mockReset().mockReturnValue(undefined);
  });

  it('lets an admin of the workspace manage it', () => {
    signedInAs('user');
    inWorkspaceAs('admin');
    expect(administersWorkspaceInScope('srv-1')).toBe(true);
  });

  it('does not let a plain member manage it', () => {
    signedInAs('user');
    inWorkspaceAs('member');
    expect(administersWorkspaceInScope('srv-1')).toBe(false);
  });

  it('does not let an account whose membership was withdrawn manage it', () => {
    signedInAs('user');
    inWorkspaceAs(null);
    expect(administersWorkspaceInScope('srv-1')).toBe(false);
  });

  it('lets the operator running the server manage any workspace', () => {
    signedInAs('admin');
    inWorkspaceAs('member');
    expect(administersWorkspaceInScope('srv-1')).toBe(true);
  });

  it('says no while there is no workspace to act in', () => {
    signedInAs('user');
    expect(administersWorkspaceInScope('srv-1')).toBe(false);
  });
});

describe('mayInviteToWorkspace', () => {
  function holding(role: 'admin' | 'member', organizationRole: 'org_admin' | 'member' | null) {
    held.workspaces = [{ id: 'ws-1', serverId: 'srv-1', tenantId: 't-1', role, organizationRole }];
  }

  beforeEach(() => {
    statusFor.mockReset().mockReturnValue({ user: { id: 'u-1', role: 'user' } });
  });

  it('lets a workspace admin invite where the server keeps no organizations in the shared account', () => {
    holding('admin', null);
    expect(mayInviteToWorkspace('ws-1', false)).toBe(true);
    holding('member', 'org_admin');
    expect(mayInviteToWorkspace('ws-1', false)).toBe(false);
  });

  it('lets only an Org Admin invite where it does, as the dashboard does', () => {
    holding('member', 'org_admin');
    expect(mayInviteToWorkspace('ws-1', true)).toBe(true);
    holding('admin', 'member');
    expect(mayInviteToWorkspace('ws-1', true)).toBe(false);
  });

  it('does not let the operator invite through the shared account on the operator flag alone', () => {
    statusFor.mockReturnValue({ user: { id: 'u-1', role: 'admin' } });
    holding('member', 'member');
    expect(mayInviteToWorkspace('ws-1', false)).toBe(true);
    expect(mayInviteToWorkspace('ws-1', true)).toBe(false);
  });
});

describe('mayConnectMessagingApp', () => {
  function holding(
    role: 'admin' | 'member' | null,
    organizationRole: 'org_admin' | 'member' | null
  ) {
    held.workspaces = [{ id: 'ws-1', serverId: 'srv-1', tenantId: 't-1', role, organizationRole }];
  }

  beforeEach(() => {
    statusFor.mockReset().mockReturnValue({ user: { id: 'u-1', role: 'user' } });
  });

  it('lets an admin of the workspace connect one', () => {
    holding('admin', 'member');
    expect(mayConnectMessagingApp('ws-1')).toBe(true);
  });

  it('lets an Org Admin of its organization connect one without a workspace admin role, as the server does', () => {
    holding('member', 'org_admin');
    expect(mayConnectMessagingApp('ws-1')).toBe(true);
  });

  it('lets the operator running the server connect one', () => {
    statusFor.mockReturnValue({ user: { id: 'u-1', role: 'admin' } });
    holding('member', 'member');
    expect(mayConnectMessagingApp('ws-1')).toBe(true);
  });

  it('does not let a plain member connect one, nor an Org Admin whose membership was withdrawn', () => {
    holding('member', 'member');
    expect(mayConnectMessagingApp('ws-1')).toBe(false);
    holding('member', null);
    expect(mayConnectMessagingApp('ws-1')).toBe(false);
    holding(null, 'org_admin');
    expect(mayConnectMessagingApp('ws-1')).toBe(false);
  });

  it('says no for a workspace it does not hold', () => {
    held.workspaces = [];
    expect(mayConnectMessagingApp('ws-1')).toBe(false);
  });
});
