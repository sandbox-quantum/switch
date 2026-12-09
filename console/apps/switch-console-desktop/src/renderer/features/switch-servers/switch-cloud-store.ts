import { makeAutoObservable, runInAction } from 'mobx';
import { describeFailure } from '@renderer/lib/errors/describe-failure';
import { rpc } from '@renderer/lib/ipc';
import { log } from '@renderer/utils/logger';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';

/**
 * Whether this build can connect to Switch Cloud.
 *
 * Four states, not two. Not configured is the ordinary answer for a build that
 * was never pointed at a deployment. A configuration that could not be read is
 * a broken build or launch, and reporting it as "not open yet" would hide the
 * one thing that needs fixing.
 */
export type SwitchCloudAvailability =
  | { kind: 'reading' }
  | { kind: 'closed' }
  | { kind: 'open'; url: string }
  | { kind: 'failed'; headline: string; detail: string | null };

/**
 * Switch Cloud as this build knows it, read once, for the places that mark the
 * Cloud's server apart from any other server reached by URL and the ones that
 * offer to connect to it.
 *
 * Read lazily on first use rather than at import, so a view that never asks
 * never makes the call. A configuration that cannot be read (a malformed
 * `SWITCH_CLOUD_URL`, say) is logged and kept as `failed`, so the Cloud's
 * server losing its mark is explained where the app shows it rather than
 * simply happening.
 */
class SwitchCloudStore {
  availability: SwitchCloudAvailability = { kind: 'reading' };
  private read: Promise<SwitchCloudAvailability> | null = null;

  constructor() {
    makeAutoObservable<SwitchCloudStore, 'read'>(this, { read: false, load: false });
  }

  get origin(): string | null {
    void this.load();
    return this.availability.kind === 'open' ? this.availability.url : null;
  }

  /** Read the Cloud's configuration, once; every caller shares the one answer. */
  load(): Promise<SwitchCloudAvailability> {
    this.read ??= rpc.switchServers
      .switchCloud()
      .then(
        (endpoint): SwitchCloudAvailability =>
          endpoint ? { kind: 'open', url: endpoint.url } : { kind: 'closed' },
        (cause: unknown): SwitchCloudAvailability => {
          log.error('Could not read where Switch Cloud is; no server is marked as the Cloud', {
            error: cause,
          });
          return {
            kind: 'failed',
            ...describeFailure(cause, 'Could not read the Switch Cloud configuration.'),
          };
        }
      )
      .then((availability) => {
        runInAction(() => {
          this.availability = availability;
        });
        return availability;
      });
    return this.read;
  }
}

export const switchCloudStore = new SwitchCloudStore();

/** Whether a server is the one this build treats as Switch Cloud. */
export function isSwitchCloudServer(server: Pick<SwitchServer, 'url'>): boolean {
  const origin = switchCloudStore.origin;
  if (origin === null) return false;
  try {
    return new URL(server.url).origin === origin;
  } catch {
    return false;
  }
}
