/** Where getting started on the web lives. Kept apart so the shell can name it without loading the page. */
export const GET_STARTED = "/get-started";

/** Get started opened from a pending switch-buddy entry (Home, Agents, Chats), so its telemetry can say so. */
export const FROM_PENDING = "pending";

/** Where a pending switch-buddy entry sends the person: straight to starting with `providerId` when one is
 * signed in on their device, otherwise to Get started to choose one. */
export function pendingBuddyPath(providerId: string | null): string {
  const query = new URLSearchParams({ from: FROM_PENDING });
  if (providerId !== null) query.set("start", providerId);
  return `${GET_STARTED}?${query.toString()}`;
}

/** Remembers, per person and workspace, that the dashboard already sent them to Get started once. */
export function sentKey(userId: string, tenantId: string): string {
  return `switch.get-started.sent:${userId}:${tenantId}`;
}

/** Whether this person was already sent to Get started in this workspace, read without loading the page. */
export function sentToGetStarted(userId: string, tenantId: string): boolean {
  return localStorage.getItem(sentKey(userId, tenantId)) !== null;
}

/** Notes that this person is at Get started in this workspace, however they got there: the
 * dashboard then opens where they go next without first asking whether to send them there. */
export function noteSentToGetStarted(userId: string, tenantId: string): void {
  if (!sentToGetStarted(userId, tenantId)) localStorage.setItem(sentKey(userId, tenantId), new Date().toISOString());
}
