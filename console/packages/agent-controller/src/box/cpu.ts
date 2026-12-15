import { readFile } from 'node:fs/promises';
import { join } from 'node:path';

/**
 * How busy the box's processors were between two status reports, from the
 * aggregate `cpu` line of `/proc/stat`, for the status report's
 * `cpu_used_percent`. Under gVisor the pod is one sandbox and `/proc` shows
 * the whole of it, as with `/proc/meminfo`, so the figure covers the agents
 * as well as the controller.
 *
 * It is a share of the processors the box sees, from 0 to 100. Nothing in the
 * controller acts on it, and Switch uses it for charts only: the box's owner
 * runs code here and could change it.
 */

export interface CpuTimes {
  /** Every jiffy counted, busy or not. */
  total: number;
  /** The jiffies spent working: all but `idle` and `iowait`. */
  busy: number;
}

/**
 * The aggregate `cpu` line's first eight fields (user, nice, system, idle,
 * iowait, irq, softirq, steal); `guest` time is already in `user`. Null when
 * the line is missing or malformed, so a strange file never reaches the report.
 */
export function parseProcStat(text: string): CpuTimes | null {
  const match = /^cpu((?:[ \t]+\d{1,20}){8,})[ \t]*$/m.exec(text);
  if (!match) return null;
  const fields = match[1]!
    .trim()
    .split(/[ \t]+/)
    .slice(0, 8)
    .map(Number);
  if (!fields.every((n) => Number.isSafeInteger(n))) return null;
  const total = fields.reduce((sum, n) => sum + n, 0);
  if (!Number.isSafeInteger(total)) return null;
  return { total, busy: total - fields[3]! - fields[4]! };
}

/** `procRoot/stat`, or null where there is none (macOS, Windows) or it cannot be read. */
export async function readProcStat(procRoot = '/proc'): Promise<string | null> {
  try {
    return await readFile(join(procRoot, 'stat'), 'utf8');
  } catch {
    return null;
  }
}

/**
 * The busy share since the last reading. The first reading, one that went
 * backwards (a counter reset) or one with no time passed only sets the
 * baseline, and gives null: never a guess.
 */
export class CpuMeter {
  private previous: CpuTimes | null = null;

  constructor(private readonly read: () => Promise<string | null> = readProcStat) {}

  async percent(): Promise<number | null> {
    const text = await this.read();
    const now = text === null ? null : parseProcStat(text);
    const before = this.previous;
    this.previous = now;
    if (now === null || before === null) return null;
    const total = now.total - before.total;
    const busy = now.busy - before.busy;
    if (total <= 0 || busy < 0) return null;
    return Math.round(Math.min(100, (100 * busy) / total) * 10) / 10;
  }
}
