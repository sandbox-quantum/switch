import type { OwnerVerdict } from './box/owner-records';
import type { TicketJudge } from './ownership-lock';

/**
 * How a saved process id (an owner lock, a supervisor record, an ownership
 * ticket) is judged before anything trusts or stops it: by when the record was
 * written against when the process holding that id now started, not by
 * whether the id answers.
 *
 * Box mode has always judged ids this way (`box/owner-records`). A Linux
 * machine or container outside a box needs it too: a restarted container
 * hands the same low ids out again at once, so a record the earlier run left
 * names the controller itself, or some other process, and a plain liveness
 * check reads it as a live owner. Nothing then starts, and nobody is told.
 */
export type OwnerJudge = {
  /** `judgeOwnerRecord`: alive, stale (with why) or unknown. Unknown is never grounds for a takeover or a kill. */
  judge: (path: string, pid: number) => Promise<OwnerVerdict>;
  /** For `withOwnershipLock`: whether a ticket names no contender. */
  ticketJudge: TicketJudge;
  /** A process's command line, from `/proc`. */
  commandLine: (pid: number) => Promise<string | null>;
  /** The session or watcher folder a record lies in, for logs. */
  recordFolder: (path: string) => string;
  /** `fenceDeadOwner`, judging the record at `lock` first: nothing is fenced for an owner that did not die in this machine's life. */
  fenceDeadOwner: (
    pid: number,
    group: number | null,
    startedAt: number | null,
    lock: string
  ) => Promise<void>;
};

let linux: Promise<OwnerJudge> | null = null;

/**
 * The judge for saved ids outside a box: the box's own on Linux, loaded on
 * first use; null elsewhere. macOS and Windows keep the plain liveness check
 * (Windows records carry start times of their own), so Switch Console on a
 * Mac behaves as it always has. In box mode the box's judge is passed down
 * instead and this is not asked.
 */
export function ownerJudge(
  platform: NodeJS.Platform = process.platform
): Promise<OwnerJudge | null> {
  if (platform !== 'linux') return Promise.resolve(null);
  linux ??= import('./box/owner-records').then((records) => ({
    judge: (path, pid) => records.judgeOwnerRecord(path, pid),
    ticketJudge: records.boxTicketJudge,
    commandLine: records.boxProcessCommandLine,
    recordFolder: records.recordFolder,
    fenceDeadOwner: (pid, group, startedAt, lock) =>
      records.boxFenceDeadOwner(pid, group, startedAt, lock),
  }));
  return linux;
}
