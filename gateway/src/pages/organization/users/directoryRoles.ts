import type { OrganizationRole } from "../../../data/api";

// The organization roles as named where the members come from the
// organization's WorkOS account.
export const DIRECTORY_ROLE_LABELS = {
  org_admin: "Admin",
  member: "Member",
} as const satisfies Record<OrganizationRole, string>;
