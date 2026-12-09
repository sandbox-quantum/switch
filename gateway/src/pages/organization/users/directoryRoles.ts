import type { OrganizationRole } from "../../../data/api";

// Where the members come from the organization's WorkOS account, the
// organization has one workspace, so its roles are just Admin and Member.
export const DIRECTORY_ROLE_LABELS = {
  org_admin: "Admin",
  member: "Member",
} as const satisfies Record<OrganizationRole, string>;
