import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { Workspace } from '@shared/core/workspaces/workspaces';

const state = vi.hoisted(() => ({
  role: null as string | null,
  workspace: null as Partial<Workspace> | null,
}));

vi.mock('./switch-servers-store', () => ({
  switchServersStore: { statusFor: () => ({ user: { role: state.role } }) },
}));
vi.mock('@renderer/features/workspaces/workspaces-store', () => ({
  workspacesStore: { onServerInScope: () => state.workspace },
}));

import { passesTenantAdminInScope } from './workspace-admin';

const workspace = (over: Partial<Workspace>): Partial<Workspace> => ({
  id: 'w1',
  serverId: 'srv',
  tenantId: 't1',
  role: 'member',
  organizationRole: null,
  ...over,
});

describe('passesTenantAdminInScope', () => {
  beforeEach(() => {
    state.role = null;
    state.workspace = null;
  });

  it("admits whom the server's require_tenant_admin admits, and no one else", () => {
    state.workspace = workspace({});
    expect(passesTenantAdminInScope('srv')).toBe(false);

    state.workspace = workspace({ role: 'admin' });
    expect(passesTenantAdminInScope('srv')).toBe(true);

    // An Org Admin administers every workspace of their organization.
    state.workspace = workspace({ organizationRole: 'org_admin' });
    expect(passesTenantAdminInScope('srv')).toBe(true);

    state.workspace = null;
    state.role = 'admin';
    expect(passesTenantAdminInScope('srv')).toBe(true);
  });
});
