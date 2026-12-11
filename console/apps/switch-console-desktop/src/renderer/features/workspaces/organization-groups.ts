import type { JoinableWorkspace } from '@shared/core/workspaces/invitations';
import {
  administersOrganization,
  type Workspace,
  workspaceUnavailability,
} from '@shared/core/workspaces/workspaces';

/** A server's workspaces in one organization, in the order they were listed. */
export type OrganizationGroup = {
  /** Null for the workspaces that name no organization. */
  organizationId: string | null;
  name: string | null;
  workspaces: Workspace[];
};

/**
 * `workspaces` grouped by the organization each belongs to, the groups in the
 * order their first workspace appears.
 *
 * Every workspace names an organization on a server that has them, and none
 * does on one from before them, so a server's list is one group there.
 */
export function groupByOrganization(workspaces: Workspace[]): OrganizationGroup[] {
  const groups = new Map<string | null, OrganizationGroup>();
  for (const workspace of workspaces) {
    const key = workspace.organizationId;
    let group = groups.get(key);
    if (!group) {
      group = { organizationId: key, name: workspace.organizationName, workspaces: [] };
      groups.set(key, group);
    }
    group.name ??= workspace.organizationName;
    group.workspaces.push(workspace);
  }
  return [...groups.values()];
}

/** A workspace as the switcher offers it, by the name its row goes by. */
export type SwitcherRow = {
  workspace: Workspace;
  name: string;
  /** Named after its organization, the only workspace the account has in it. */
  byOrganization: boolean;
};

/**
 * One run of rows under a server in the switcher. `heading` is shown over
 * them: the organization's name where it has several workspaces, or null
 * where the rows stand on their own. `group` is what an Add workspace in the
 * section would add to.
 */
export type SwitcherSection = {
  group: OrganizationGroup;
  heading: string | null;
  rows: SwitcherRow[];
};

function byOwnName(workspace: Workspace): SwitcherRow {
  return { workspace, name: workspace.name, byOrganization: false };
}

/**
 * How the switcher lists a server's workspaces: an organization with one
 * workspace as one row named after the organization, and one with several as
 * a heading with its name over a row for each. On Switch Cloud every
 * organization has exactly one workspace, called "Default", which names
 * nothing the person would tell apart.
 *
 * Workspaces in no organization, beside ones in organizations, are headed
 * "Other workspaces". A row named after an organization that could not be
 * named would have nothing to go by, so where several organizations are
 * listed and one has no name, the workspaces are listed by their own names in
 * the order listed, as before organizations, in a section that offers no Add
 * workspace, having no organization to say it is for.
 */
export function switcherSections(workspaces: Workspace[]): SwitcherSection[] {
  const groups = groupByOrganization(workspaces);
  const named = groups.every((group) => group.organizationId === null || group.name !== null);
  if (!named) {
    const group =
      groups.length === 1 ? groups[0]! : { organizationId: null, name: null, workspaces };
    return [{ group, heading: null, rows: workspaces.map(byOwnName) }];
  }
  return groups.map((group) => {
    if (group.organizationId === null || group.name === null)
      return {
        group,
        heading: groups.length > 1 ? 'Other workspaces' : null,
        rows: group.workspaces.map(byOwnName),
      };
    if (group.workspaces.length === 1)
      return {
        group,
        heading: null,
        rows: [{ workspace: group.workspaces[0]!, name: group.name, byOrganization: true }],
      };
    return { group, heading: group.name, rows: group.workspaces.map(byOwnName) };
  });
}

/**
 * The organization's name where the switcher names `workspace`'s row after
 * it (`switcherSections`), among the account's workspaces on its server; null
 * where the row goes by the workspace's own name.
 */
export function organizationRowName(workspace: Workspace, onServer: Workspace[]): string | null {
  for (const section of switcherSections(onServer)) {
    const row = section.rows.find((candidate) => candidate.workspace.id === workspace.id);
    if (row) return row.byOrganization ? row.name : null;
  }
  return null;
}

/** What a server answered about creating, for the workspace it was asked about. */
export type CreationAnswer = {
  canAddWorkspace: boolean;
  oneWorkspacePerOrganization: boolean;
  workspaceId: string;
};

/**
 * The workspace to add another to `group`'s organization through, or null when
 * the account may not.
 *
 * The workspace is any one the account can open there as its `org_admin`: the
 * gateway reads the organization from the workspace the call is scoped to.
 *
 * The server's answer was given for one workspace. Where the account is an
 * `org_admin` there, a refusal is about the account — its allowance spent, or
 * a deployment that keeps to one workspace — and holds in every organization;
 * anywhere else it says nothing about this one, and the role decides until the
 * server refuses. A server that gives each organization one workspace
 * refuses it in all of them.
 */
export function addWorkspaceThrough(
  group: OrganizationGroup,
  onServer: Workspace[],
  answer: CreationAnswer | null
): Workspace | null {
  if (group.organizationId === null || answer?.oneWorkspacePerOrganization) return null;
  const through = group.workspaces.find(
    (workspace) =>
      administersOrganization(workspace) &&
      workspaceUnavailability(workspace, onServer.length) === null
  );
  if (!through || answer === null) return through ?? null;
  const asked = onServer.find((workspace) => workspace.id === answer.workspaceId);
  if (asked && administersOrganization(asked) && !answer.canAddWorkspace) return null;
  return through;
}

/**
 * The name a workspace open to the account's domain goes by in the switcher,
 * as `switcherSections` would name it once joined: its organization's, where
 * it is the only one offered there and the account has none there yet; the
 * organization's and its own beside others of the organization; its own where
 * the server does not name the organization.
 */
export function joinableRowName(
  offer: JoinableWorkspace,
  offers: readonly JoinableWorkspace[],
  listed: readonly Workspace[]
): string {
  const organization = offer.organizationName;
  if (!organization) return offer.workspaceName;
  const alone =
    offers.filter((other) => other.organizationName === organization).length === 1 &&
    !listed.some((workspace) => workspace.organizationName === organization);
  return alone ? organization : `${organization} · ${offer.workspaceName}`;
}
