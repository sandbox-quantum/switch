/** The query key for what leaving an organization would do, as the server last answered. */
export function leavePreviewKey(serverId: string, organizationId: string) {
  return ['leave-organization-preview', serverId, organizationId] as const;
}

/** The query key for the account's organizations on a server, as Settings → Account lists them. */
export function myOrganizationsKey(serverId: string) {
  return ['my-organizations', serverId] as const;
}
