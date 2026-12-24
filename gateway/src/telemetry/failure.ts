import type { FailureReason } from "./events";

/** The status a failed call answered with (`ApiError`, `ManagementApiError`
 * and the chat client's errors all carry one), or null for none. Read by
 * shape, so this module depends on none of them. */
export function statusOf(error: unknown): number | null {
  if (error && typeof error === "object" && "status" in error && typeof error.status === "number")
    return error.status;
  return null;
}

/** Whether the server did not answer in time (`ServerTimeout`). */
export function timedOut(error: unknown): boolean {
  return error instanceof Error && error.name === "ServerTimeout";
}

/** Why something on the way in failed, read off the error the call raised.
 * `on` names what a 401, a 403 and a 409 mean where the page can say better
 * than a status can. */
export function failureReason(
  error: unknown,
  on: { unauthorized?: FailureReason; forbidden?: FailureReason; conflict?: FailureReason } = {},
): FailureReason {
  if (timedOut(error)) return "timeout";
  const status = statusOf(error);
  if (status === null) return error instanceof TypeError ? "network" : "other";
  if (status === 0) return "network";
  if (status === 401) return on.unauthorized ?? "refused";
  if (status === 403) return on.forbidden ?? "refused";
  if (status === 409) return on.conflict ?? "conflict";
  if (status === 429) return "rate_limited";
  if (status >= 500) return "server_error";
  if (status === 400 || status === 422) return "invalid_input";
  return "other";
}
