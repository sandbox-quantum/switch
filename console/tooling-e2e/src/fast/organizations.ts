import { expect } from 'vitest';
import { SwitchHttpError } from '../clients/switch-client.ts';
import type { FastScenario } from './scenario.ts';

/**
 * Anyone signed in creates one organization, which has one workspace:
 * someone who just signed up, which puts them in the default workspace,
 * creates an organization and lands in its first workspace, renames it, sees
 * it listed beside those they were already in, with nothing left for its
 * admin to fix, no Switch Trust policy connected, and the workspace counted
 * with its one user and no agents, and renames the organization. They are
 * refused a second organization and a second workspace.
 *
 * The platform operator may still make an organization with two
 * workspaces, and makes them its admin there. They archive the second and
 * restore it, and may not archive the one they are in. They rename the
 * second from the organization, invite the member to it, make them its
 * admin and remove them again. A plain member of the default workspace may
 * not add a workspace there, rename it, or read its organization's
 * guardrails.
 *
 * Its accounts, organizations and workspaces are left behind, so this runs
 * only on a stack thrown away after the run.
 */
export const organizations: FastScenario = {
  header: {
    id: 'organizations',
    covers: [
      'POST /gateway/auth/signup',
      'GET /gateway/organizations',
      'POST /gateway/organizations',
      'GET /gateway/organizations/current',
      'GET /gateway/organizations/current/issues',
      'GET /gateway/organizations/current/guardrails',
      'DELETE /gateway/organizations/current/guardrails',
      'GET /gateway/organizations/current/workspaces',
      'POST /gateway/organizations/current/workspaces',
      'POST /gateway/organizations/current/workspaces/{workspace_id}/archive',
      'POST /gateway/organizations/current/workspaces/{workspace_id}/restore',
      'POST /gateway/organizations/current/workspaces/{workspace_id}/members',
      'POST /gateway/organizations/current/workspaces/{workspace_id}/invitations',
      'DELETE /gateway/organizations/current/workspaces/{workspace_id}/members/{user_id}',
      'GET /gateway/organizations/current/workspaces/{workspace_id}/members/{user_id}/removal',
      'PATCH /gateway/organizations/current/workspaces/{workspace_id}/members/{user_id}',
      'PUT /gateway/organizations/current/workspaces/{workspace_id}/admins',
      'PATCH /gateway/organizations/current/workspaces/{workspace_id}',
      'PATCH /gateway/organizations/current',
      'GET /gateway/tenants/counts',
      'PATCH /gateway/tenants/{tenant_id}',
    ],
    lane: 'fast',
    environments: ['ephemeral'],
    owner: 'platform',
    requires: [],
  },
  async run({ env, names, switchClient, fixtures }) {
    const password = `e2e-${names.runId}-${crypto.randomUUID()}`;
    // Signing up joins the default workspace, and so its organization.
    const { client: founder } = await switchClient.signUp({
      email: `${names.name('founder')}@e2e.invalid`,
      password,
      displayName: 'E2E founder',
    });
    const { client: member } = await switchClient.signUp({
      email: `${names.name('member')}@e2e.invalid`,
      password,
      displayName: 'E2E member',
    });
    const defaultWorkspace = await founder.tenantId();
    expect(await member.tenantId(), 'both signed up into the same workspace').toBe(
      defaultWorkspace
    );
    // The default workspace's organization is listed too, if it has one.
    const before = await founder.organizations();

    try {
      await member.createOrganizationWorkspace(names.name('not-theirs'));
      throw new Error('a member added a workspace to the organization');
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, 'a member adding a workspace').toBe(403);
    }

    try {
      await member.renameTenant(defaultWorkspace, names.name('misnamed'));
      throw new Error('a member renamed the workspace');
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, 'a member renaming the workspace').toBe(403);
    }

    try {
      await member.organizationGuardrails();
      throw new Error("a member read the organization's guardrails");
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, "a member reading the organization's guardrails").toBe(403);
    }

    const { organization, workspace } = await founder.createOrganization(names.name('org'));
    expect(organization.role).toBe('org_admin');
    expect(workspace).toMatchObject({
      role: 'admin',
      organization_role: 'org_admin',
      organization_id: organization.id,
    });
    expect(await founder.tenantId(), 'switched into the first workspace').toBe(workspace.id);
    expect(await founder.currentOrganization()).toMatchObject({
      id: organization.id,
      role: 'org_admin',
    });

    const renamed = names.name('renamed');
    expect(
      await founder.renameTenant(workspace.id, `  ${renamed}  `),
      'the new name, trimmed'
    ).toEqual({ id: workspace.id, name: renamed });

    expect(await founder.organizationIssues(), 'nothing to fix in a new organization').toEqual([]);
    expect(
      await founder.organizationGuardrails(),
      'a new organization starts with no Switch Trust policy'
    ).toMatchObject({ connected: false, policy_id: null });
    expect(
      await founder.disconnectOrganizationGuardrails(),
      'disconnecting none changes nothing'
    ).toMatchObject({ connected: false });

    const counts = await founder.workspaceCounts();
    expect(
      counts.find((row) => row.id === workspace.id),
      'a new workspace counts its admin and nothing else'
    ).toEqual({ id: workspace.id, users: 1, agents: 0 });
    expect(counts.map((row) => row.id), 'the default workspace is counted too').toContain(
      defaultWorkspace
    );

    const listed = await founder.organizations();
    expect(listed.find((row) => row.id === organization.id)?.role).toBe('org_admin');
    expect(listed.map((row) => row.id).sort(), 'the new one beside the rest').toEqual(
      [...before.map((row) => row.id), organization.id].sort()
    );

    const orgName = names.name('org-new');
    expect((await founder.renameOrganization(orgName)).name, 'the organization renamed').toBe(
      orgName
    );
    expect((await founder.currentOrganization()).name).toBe(orgName);

    try {
      await founder.createOrganization(names.name('org-again'));
      throw new Error('someone who has an organization created another');
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, 'a second organization').toBe(409);
      expect(error.body).toContain('You already have an organization');
    }
    try {
      await founder.createOrganizationWorkspace(names.name('ws-again'));
      throw new Error('an organization admin added a second workspace');
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, 'a second workspace').toBe(409);
      expect(error.body).toContain('already has its workspace');
    }

    // The platform operator makes an organization with two workspaces, on a
    // session of its own, and puts its choice of workspace back for the
    // lanes that sign in as it.
    const { gatewayAdminEmail, gatewayAdminPassword } = env.switch;
    const home = await switchClient.tenantId();
    fixtures.defer(`the operator's choice of workspace (${home})`, () =>
      switchClient.as(gatewayAdminEmail, gatewayAdminPassword).switchTenant(home)
    );
    const operator = switchClient.as(gatewayAdminEmail, gatewayAdminPassword);
    const { organization: shared, workspace: first } = await operator.createOrganization(
      names.name('shared')
    );
    const second = await operator.createOrganizationWorkspace(names.name('second'));
    expect(second.organization_id).toBe(shared.id);
    const founderId = await founder.userId();
    await founder.acceptInvitation(await operator.createInvitation(first.id, 'member'));
    await operator.setOrganizationRole(founderId, 'org_admin');
    await operator.switchTenant(home);
    expect(await founder.tenantId(), 'the invitation took them into its workspace').toBe(first.id);

    const workspaces = await founder.organizationWorkspaces();
    expect(workspaces.map((row) => row.id).sort()).toEqual([first.id, second.id].sort());

    const archived = await founder.archiveOrganizationWorkspace(second.id);
    expect(archived.archived_at, 'archived').not.toBeNull();
    expect(
      (await founder.organizationWorkspaces()).find((row) => row.id === second.id),
      'an organization admin still sees an archived workspace'
    ).toBeDefined();
    expect(
      (await founder.restoreOrganizationWorkspace(second.id)).archived_at,
      'restored'
    ).toBeNull();
    try {
      await founder.addToOrganizationWorkspace(second.id, await member.userId(), 'member');
      throw new Error('someone outside the organization was added to a workspace of it');
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, 'adding someone outside the organization').toBe(404);
    }
    try {
      await founder.archiveOrganizationWorkspace(first.id);
      throw new Error('the workspace the session is in was archived');
    } catch (error) {
      if (!(error instanceof SwitchHttpError)) throw error;
      expect(error.status, 'archiving the workspace you are in').toBe(409);
    }

    const secondName = names.name('ws2-new');
    expect(
      (await founder.renameOrganizationWorkspace(second.id, secondName)).name,
      'a workspace renamed from its organization'
    ).toBe(secondName);
    expect(
      (await founder.setOrganizationWorkspaceAdmins(second.id, [])).admins,
      'no admin to choose beside the organization admins'
    ).toEqual([]);

    // The member joins the second workspace through a link made from the
    // organization, and is then made its admin and removed again.
    const memberId = await member.userId();
    await member.acceptInvitation(
      await founder.inviteToOrganizationWorkspace(second.id, 'member')
    );
    expect(
      (await founder.changeOrganizationWorkspaceRole(second.id, memberId, 'admin')).role
    ).toBe('admin');
    // The organization admin removing them holds no membership of the second
    // workspace, so it goes to its longest-standing admin: the operator who
    // made it.
    expect(
      (await founder.previewOrganizationWorkspaceRemoval(second.id, memberId)).handed_over_to
        ?.user_id,
      "what they own would pass to the workspace's longest-standing admin"
    ).toBe(await operator.userId());
    expect((await founder.removeFromOrganizationWorkspace(second.id, memberId)).ok).toBe(true);
  },
};
