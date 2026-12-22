/**
 * What an agent's status says when its saved config can't be used here
 * (`AgentObservation.configProblem`), shared by reconcile, which records it,
 * and the status report, which tells it apart from a host that failed.
 */
/** What an agent's status says while its files on this device can't be read at all. */
export const UNOBSERVABLE_DETAIL =
  "This agent's files on this device can't be read right now, so it is left as it is. Switch tries again on its next check.";

/** What an agent's status says while its saved config is a newer Switch's. */
export const NEWER_CONFIG_DETAIL =
  "This agent's saved settings on this device were written by a newer version of Switch, so it is left as it is. Updating Switch on this device fixes this.";

/** The same on a Switch Cloud machine, which is updated for its user. */
export const NEWER_CONFIG_DETAIL_CLOUD =
  "This agent's saved settings on this machine were written by a newer version of Switch, so it is left as it is until the machine's next update, which Switch Cloud makes for you.";

/** Whether `detail` is one of the lines above: a config problem, not a host failure. */
export function isConfigProblemDetail(detail: string | undefined): boolean {
  return (
    detail === NEWER_CONFIG_DETAIL ||
    detail === NEWER_CONFIG_DETAIL_CLOUD ||
    detail === UNOBSERVABLE_DETAIL
  );
}
