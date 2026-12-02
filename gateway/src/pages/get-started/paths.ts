/** Where getting started on the web lives. Kept apart so the shell can name it without loading the page. */
export const GET_STARTED = "/get-started";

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
