import { describe, expect, it } from 'vitest';
import type { OrganizationRole, Workspace } from '@shared/core/workspaces/workspaces';
import {
  addWorkspaceThrough,
  groupByOrganization,
  joinableRowName,
  organizationRowName,
  type SwitcherSection,
  switcherSections,
} from './organization-groups';

function workspace(
  id: string,
  organization: { id: string; name: string | null; role: OrganizationRole } | null,
  patch: Partial<Workspace> = {}
): Workspace {
  return {
    id,
    serverId: 'srv-1',
    name: id,
    tenantId: `tenant-${id}`,
    slug: id,
    role: 'member',
    organizationId: organization?.id ?? null,
    organizationName: organization?.name ?? null,
    organizationRole: organization?.role ?? null,
    createdAt: '',
    updatedAt: '',
    ...patch,
  };
}

const ACME_ADMIN = { id: 'o-1', name: 'Acme', role: 'org_admin' } as const;
const GLOBEX_MEMBER = { id: 'o-2', name: 'Globex', role: 'member' } as const;

describe('groupByOrganization', () => {
  it('groups by organization, in the order each first appears', () => {
    const groups = groupByOrganization([
      workspace('a', ACME_ADMIN),
      workspace('b', GLOBEX_MEMBER),
      workspace('c', ACME_ADMIN),
    ]);

    expect(groups.map((g) => [g.name, g.workspaces.map((w) => w.id)])).toEqual([
      ['Acme', ['a', 'c']],
      ['Globex', ['b']],
    ]);
  });

  it('keeps a server from before organizations as one unnamed group', () => {
    const groups = groupByOrganization([workspace('a', null), workspace('b', null)]);

    expect(groups).toEqual([
      { organizationId: null, name: null, workspaces: [expect.anything(), expect.anything()] },
    ]);
  });
});

describe('switcherSections', () => {
  function outline(sections: SwitcherSection[]) {
    return sections.map((section) => [section.heading, section.rows.map((row) => row.name)]);
  }

  it('names the row of an organization with one workspace after the organization', () => {
    const sections = switcherSections([
      workspace('a', ACME_ADMIN, { name: 'Default' }),
      workspace('b', GLOBEX_MEMBER, { name: 'Default' }),
    ]);

    expect(outline(sections)).toEqual([
      [null, ['Acme']],
      [null, ['Globex']],
    ]);
    expect(sections.every((section) => section.rows[0]!.byOrganization)).toBe(true);
  });

  it('names the row of the only organization after it too', () => {
    expect(outline(switcherSections([workspace('a', ACME_ADMIN, { name: 'Default' })]))).toEqual([
      [null, ['Acme']],
    ]);
  });

  it('heads an organization with several workspaces with its name over their own', () => {
    const sections = switcherSections([
      workspace('a', ACME_ADMIN),
      workspace('b', GLOBEX_MEMBER),
      workspace('c', ACME_ADMIN),
    ]);

    expect(outline(sections)).toEqual([
      ['Acme', ['a', 'c']],
      [null, ['Globex']],
    ]);
  });

  it('keeps a workspace the account lost as its organization’s row', () => {
    const sections = switcherSections([
      workspace('a', ACME_ADMIN),
      workspace('b', GLOBEX_MEMBER, { role: null }),
    ]);

    expect(outline(sections)).toEqual([
      [null, ['Acme']],
      [null, ['Globex']],
    ]);
  });

  it('heads workspaces in no organization beside ones in organizations', () => {
    const sections = switcherSections([
      workspace('a', ACME_ADMIN),
      workspace('p', null, { tenantId: null }),
    ]);

    expect(outline(sections)).toEqual([
      [null, ['Acme']],
      ['Other workspaces', ['p']],
    ]);
  });

  it('lists a server from before organizations by the workspaces’ own names', () => {
    expect(outline(switcherSections([workspace('a', null), workspace('b', null)]))).toEqual([
      [null, ['a', 'b']],
    ]);
  });

  it('lists everything in one run, in order, by own names, where an organization has no name', () => {
    const unnamed = { id: 'o-2', name: null, role: 'member' } as const;
    const sections = switcherSections([
      workspace('a', ACME_ADMIN),
      workspace('b', unnamed),
      workspace('c', ACME_ADMIN),
    ]);

    expect(outline(sections)).toEqual([[null, ['a', 'b', 'c']]]);
    expect(sections[0]!.group.organizationId).toBeNull();
    expect(addWorkspaceThrough(sections[0]!.group, sections[0]!.group.workspaces, null)).toBeNull();
  });
});

describe('organizationRowName', () => {
  it('is the organization’s name for its only workspace, and null beside others', () => {
    const all = [
      workspace('a', ACME_ADMIN),
      workspace('b', GLOBEX_MEMBER),
      workspace('c', GLOBEX_MEMBER),
    ];

    expect(organizationRowName(all[0]!, all)).toBe('Acme');
    expect(organizationRowName(all[1]!, all)).toBeNull();
    expect(organizationRowName(workspace('x', null), [workspace('x', null)])).toBeNull();
  });
});

describe('joinableRowName', () => {
  const offer = (tenantId: string, workspaceName: string, organizationName: string | null) => ({
    tenantId,
    workspaceName,
    organizationName,
    domain: 'example.com',
  });

  it('goes by its organization where it is the only one there', () => {
    const one = offer('t-1', 'Default', 'Initech');
    expect(joinableRowName(one, [one], [workspace('a', ACME_ADMIN)])).toBe('Initech');
  });

  it('adds its own name beside others of its organization', () => {
    const one = offer('t-1', 'Default', 'Acme');
    const two = offer('t-2', 'Research', 'Initech');
    const three = offer('t-3', 'Ops', 'Initech');
    expect(joinableRowName(one, [one], [workspace('a', ACME_ADMIN)])).toBe('Acme · Default');
    expect(joinableRowName(two, [two, three], [])).toBe('Initech · Research');
  });

  it('keeps its own name where the server does not name the organization', () => {
    const one = offer('t-1', 'Default', null);
    expect(joinableRowName(one, [one], [])).toBe('Default');
  });
});

describe('addWorkspaceThrough', () => {
  it('offers it to an org admin, through one of the organization’s workspaces', () => {
    const all = [workspace('a', ACME_ADMIN), workspace('b', GLOBEX_MEMBER)];
    const [acme, globex] = groupByOrganization(all);

    expect(addWorkspaceThrough(acme!, all, null)?.id).toBe('a');
    expect(addWorkspaceThrough(globex!, all, null)).toBeNull();
  });

  it('does not ask through a workspace the account has lost', () => {
    const all = [workspace('a', ACME_ADMIN, { role: null }), workspace('b', ACME_ADMIN)];
    const [acme] = groupByOrganization(all);

    expect(addWorkspaceThrough(acme!, all, null)?.id).toBe('b');
  });

  it('takes a refusal given for an organization the account runs as holding everywhere', () => {
    const otherAdmin = { id: 'o-3', name: 'Initech', role: 'org_admin' } as const;
    const all = [workspace('a', ACME_ADMIN), workspace('c', otherAdmin)];
    const [, initech] = groupByOrganization(all);

    expect(
      addWorkspaceThrough(initech!, all, {
        canAddWorkspace: false,
        oneWorkspacePerOrganization: false,
        workspaceId: 'a',
      })
    ).toBeNull();
  });

  it('ignores a refusal given for an organization the account does not run', () => {
    const all = [workspace('a', ACME_ADMIN), workspace('b', GLOBEX_MEMBER)];
    const [acme] = groupByOrganization(all);

    expect(
      addWorkspaceThrough(acme!, all, {
        canAddWorkspace: false,
        oneWorkspacePerOrganization: false,
        workspaceId: 'b',
      })?.id
    ).toBe('a');
  });

  it('offers it in no organization where each has one workspace', () => {
    const all = [workspace('a', ACME_ADMIN), workspace('b', GLOBEX_MEMBER)];
    const [acme] = groupByOrganization(all);

    expect(
      addWorkspaceThrough(acme!, all, {
        canAddWorkspace: false,
        oneWorkspacePerOrganization: true,
        workspaceId: 'b',
      })
    ).toBeNull();
  });

  it('offers nothing on a server from before organizations', () => {
    const all = [workspace('a', null, { role: 'admin' })];
    const [group] = groupByOrganization(all);

    expect(addWorkspaceThrough(group!, all, null)).toBeNull();
  });
});
