import { randomUUID } from 'node:crypto';
import { mkdir, open, readFile, rename } from 'node:fs/promises';
import { dirname } from 'node:path';
import { z } from 'zod';
import type {
  ConsoleHostRecord,
  HostControllerRecord,
  HostControllerRecords,
  StandardHostRecord,
} from './host-controller-service';

const cleanupSchema = z.object({
  reason: z.string(),
  revoked: z.boolean(),
  hostCleaned: z.boolean().optional(),
  hostGone: z.boolean().optional(),
  at: z.string(),
});

const consoleRecordSchema = z.object({
  sshHost: z.string().min(1),
  serverId: z.string().min(1),
  controllerId: z.string().min(1),
  workspaceId: z.string().min(1),
  name: z.string().min(1),
  supervision: z.enum(['systemd', 'detached']),
  dataDir: z.string().min(1),
  bundle: z.string().min(1),
  sharedHost: z.string().min(1),
  node: z.string().min(1),
  path: z.string(),
  enrolledAt: z.string(),
  // Optional: a Console from before the standard install neither writes nor
  // needs it, and drops it on read. Any string: a newer Console may record a
  // reason this one doesn't know, and that must not make the whole file
  // unreadable here; it is kept as it is and shown as an unknown reason.
  reason: z.string().optional(),
  reasonDetail: z.string().optional(),
  tookBackAt: z.string().optional(),
  cleanup: cleanupSchema.optional(),
});

const standardRecordSchema = z.object({
  sshHost: z.string().min(1),
  serverId: z.string().min(1),
  controllerId: z.string().min(1),
  workspaceId: z.string().min(1),
  name: z.string().min(1),
  base: z.string().min(1),
  dataDir: z.string().min(1),
  unit: z.string().min(1),
  node: z.string().min(1),
  installedVersion: z.string().min(1),
  enrolledAt: z.string(),
  tookBackAt: z.string().optional(),
  cleanup: cleanupSchema.optional(),
});

async function writeAtomic(path: string, body: string): Promise<void> {
  await mkdir(dirname(path), { recursive: true, mode: 0o700 });
  const temporary = `${path}.${randomUUID()}`;
  const file = await open(temporary, 'wx', 0o600);
  try {
    await file.writeFile(body);
    await file.sync();
  } finally {
    await file.close();
  }
  await rename(temporary, path);
}

type Keyed = { sshHost: string; serverId: string };

/** One JSON file of records keyed by SSH host and server, read whole and written whole, one change at a time. */
class RecordFile<T extends Keyed> {
  private tail: Promise<unknown> = Promise.resolve();

  /** `path` is resolved on first use: the user-data directory is not settled at import time. */
  constructor(
    private readonly path: () => string,
    private readonly schema: z.ZodType<T>
  ) {}

  async all(): Promise<T[]> {
    await this.tail.catch(() => {});
    return this.read();
  }

  set(record: T): Promise<void> {
    const parsed = this.schema.parse(record);
    return this.change((records) => [
      ...records.filter(
        (other) => !(other.sshHost === parsed.sshHost && other.serverId === parsed.serverId)
      ),
      parsed,
    ]);
  }

  delete(sshHost: string, serverId: string): Promise<void> {
    return this.change((records) =>
      records.filter((other) => !(other.sshHost === sshHost && other.serverId === serverId))
    );
  }

  private change(update: (records: T[]) => T[]): Promise<void> {
    const next = this.tail
      .catch(() => {})
      .then(async () => {
        const hosts = update(await this.read());
        await writeAtomic(this.path(), JSON.stringify({ version: 1, hosts }, null, 2));
      });
    this.tail = next;
    return next;
  }

  private async read(): Promise<T[]> {
    let text: string;
    try {
      text = await readFile(this.path(), 'utf8');
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return [];
      throw error;
    }
    return z.object({ version: z.literal(1), hosts: z.array(this.schema) }).parse(JSON.parse(text))
      .hosts;
  }
}

/**
 * Per SSH host and server, the controller Console installed there, in two
 * files under user data:
 *
 * - `host-controllers/state.json`: the controllers Console carries (its own
 *   bundle). Its shape is the one every Console reads; a record without its
 *   `bundle` would make an older Console refuse the whole file.
 * - `host-controllers/standard.json`: the standard, self-updating ones. An
 *   older Console doesn't read it, so it shows such a host as not set up and
 *   leaves its unit alone.
 *
 * A host with both (set up again from an older Console after a standard
 * install) is the standard one's, unless the standard record is a failed
 * install still being cleaned up (`cleanup`): that one is listed only by
 * `pending`, and the other is the host's controller.
 *
 * A carried record with `cleanup` is a failed set-up whose device is still
 * to be revoked, listed only by `pending` too. An older Console drops the
 * field and shows it as the host's controller, not running, until this one
 * finishes the clean-up and removes it.
 */
export class HostControllerFile implements HostControllerRecords {
  private readonly carried: RecordFile<z.infer<typeof consoleRecordSchema>>;
  private readonly standard: RecordFile<z.infer<typeof standardRecordSchema>>;

  constructor(paths: { carried: () => string; standard: () => string }) {
    this.carried = new RecordFile(paths.carried, consoleRecordSchema);
    this.standard = new RecordFile(paths.standard, standardRecordSchema);
  }

  /** The standard installs that run, without the failed ones still being cleaned up. */
  private async live(): Promise<StandardHostRecord[]> {
    return (await this.standard.all())
      .filter((record) => !record.cleanup)
      .map((record) => ({ ...record, kind: 'standard' }));
  }

  /** This Console's own controllers, without the failed ones still being cleaned up. */
  private async liveCarried(): Promise<ConsoleHostRecord[]> {
    return (await this.carried.all())
      .filter((record) => !record.cleanup)
      .map((record) => ({ ...record, kind: 'console' }));
  }

  async pending(sshHost?: string): Promise<HostControllerRecord[]> {
    const wanted = (record: { sshHost: string; cleanup?: unknown }) =>
      record.cleanup !== undefined && (sshHost === undefined || record.sshHost === sshHost);
    return [
      ...(await this.standard.all())
        .filter(wanted)
        .map((record): StandardHostRecord => ({ ...record, kind: 'standard' })),
      ...(await this.carried.all())
        .filter(wanted)
        .map((record): ConsoleHostRecord => ({ ...record, kind: 'console' })),
    ];
  }

  async all(): Promise<HostControllerRecord[]> {
    const standard = await this.live();
    const carried = (await this.liveCarried()).filter(
      (record) =>
        !standard.some(
          (other) => other.sshHost === record.sshHost && other.serverId === record.serverId
        )
    );
    return [...standard, ...carried];
  }

  /**
   * A record of this Console's controller for a host whose standard install
   * replaced it in `all()`: set up from an older Console after the standard
   * install, and listed apart so it can be turned off.
   */
  async leftover(sshHost: string, serverId: string): Promise<ConsoleHostRecord | null> {
    const standard = (await this.live()).some(
      (record) => record.sshHost === sshHost && record.serverId === serverId
    );
    if (!standard) return null;
    return (
      (await this.liveCarried()).find(
        (record) => record.sshHost === sshHost && record.serverId === serverId
      ) ?? null
    );
  }

  async get(sshHost: string, serverId: string): Promise<HostControllerRecord | null> {
    return (
      (await this.all()).find(
        (record) => record.sshHost === sshHost && record.serverId === serverId
      ) ?? null
    );
  }

  async set(record: HostControllerRecord): Promise<void> {
    if (record.kind === 'standard') {
      const { kind: _kind, ...stored } = record;
      await this.standard.set(stored);
    } else {
      const { kind: _kind, ...stored } = record;
      await this.carried.set(stored);
    }
  }

  async delete(
    sshHost: string,
    serverId: string,
    kind: HostControllerRecord['kind']
  ): Promise<void> {
    await (kind === 'standard' ? this.standard : this.carried).delete(sshHost, serverId);
  }
}
