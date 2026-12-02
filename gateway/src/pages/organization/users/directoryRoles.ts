import type { OrganizationRole } from "../../../data/api";

// Switch stores `member` either way. Where the members come from the
// organization's WorkOS account, the roles are shown as Switch Trust names
// them, so the two products use one word for each.
export const DIRECTORY_ROLE_LABELS = {
  org_admin: "Org Admin",
  member: "Viewer",
} as const satisfies Record<OrganizationRole, string>;
