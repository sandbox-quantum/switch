/**
 * A refusal as the app's `call` raised it, whatever its error class: every
 * one carries the HTTP `status`, and the dashboard's also the route's
 * `detail` and whole answer (`body`). Null for anything that is not a
 * refusal from Switch.
 */
export type Refusal = { status: number; detail: unknown; body: unknown };

export function refusalOf(error: unknown): Refusal | null {
  if (typeof error !== 'object' || error === null) return null;
  const { status, detail, body } = error as { status?: unknown; detail?: unknown; body?: unknown };
  if (typeof status !== 'number' || status === 0) return null;
  return { status, detail: detail ?? null, body: body ?? null };
}
