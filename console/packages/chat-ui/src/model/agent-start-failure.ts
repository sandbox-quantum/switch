/** What an agent's machine last reported of it, as far as why it can't start goes. */
export type ReportedAgentProcess = {
  process: string;
  reason?: string | null;
  detail?: string | null;
};

/** Process states in which the agent's host itself is down. */
const DOWN = new Set(['failed', 'crashed']);

/**
 * Why an agent meant to run can't start, as its page says it to its owner:
 * its host is down with a recorded reason, or its host runs but a session of
 * its own could not start (a model its provider can't use, say). Null while
 * nothing stands in its way, for one stopped on purpose, and for a state its
 * machine gives no reason for (reconnecting, starting).
 */
export function cantStartLine(
  desiredState: 'running' | 'stopped',
  status: ReportedAgentProcess | null
): string | null {
  if (desiredState !== 'running' || !status) return null;
  const detail = status.detail?.trim();
  if (!detail) return null;
  if (!status.reason && !DOWN.has(status.process)) return null;
  return `Can't start: ${detail}`;
}
