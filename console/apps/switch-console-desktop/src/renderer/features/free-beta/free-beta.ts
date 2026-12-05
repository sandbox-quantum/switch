import { makeAutoObservable } from 'mobx';
import { rpc } from '@renderer/lib/ipc';
import { log } from '@renderer/utils/logger';

/** What decides whether Switch Cloud's Free Beta notice opens by itself now. */
export type FreeBetaMoment = {
  /** The server the window is on, with a workspace open on it. */
  serverId: string | null;
  workspaceId: string | null;
  /** The first-run pages are still going, even behind Settings. */
  onboardingInProgress: boolean;
  /** The server's own `switch_cloud` flag: it is Switch Cloud. */
  switchCloud: boolean;
  signedIn: boolean;
  /**
   * The signed-in person, or null until the server's status names them: the
   * marker is theirs, so it is not asked, nor the notice owed, before then.
   */
  userId: string | null;
  /**
   * The server's marker: false until the person has been shown the notice,
   * here or in the dashboard. Null on a server too old to keep one, where it
   * is never shown, and undefined while it is being asked.
   */
  seen: boolean | null | undefined;
  /** The switch-buddy pop-up is open, or about to be: the notice waits its turn. */
  buddyIntroAhead: boolean;
};

/** Whether the Free Beta notice is owed to the person now. */
export function freeBetaDue(moment: FreeBetaMoment): boolean {
  return (
    moment.serverId !== null &&
    moment.workspaceId !== null &&
    !moment.onboardingInProgress &&
    moment.switchCloud &&
    moment.signedIn &&
    moment.userId !== null &&
    moment.seen === false &&
    !moment.buddyIntroAhead
  );
}

/** The react-query key of the server's marker, per person. */
export function freeBetaSeenKey(serverId: string | null, userId: string | null) {
  return ['free-beta-seen', serverId, userId] as const;
}

/**
 * The notice open now, and the people it has opened for since the app
 * started: the server's marker is written as it opens, but a write that fails
 * must not open it again on the next render.
 */
class FreeBetaStore {
  /** `serverId` and person of the notice on screen, or null. */
  openFor: string | null = null;
  private readonly shown = new Set<string>();

  constructor() {
    makeAutoObservable(this);
  }

  hasShown(key: string): boolean {
    return this.shown.has(key);
  }

  /**
   * Open the notice and record on the server that it was shown, so it never
   * opens again here or in the dashboard. `onRecorded` runs once the server
   * has it. A write that fails is logged: the notice was seen all the same,
   * and it may open once more on the next launch.
   */
  open(key: string, serverId: string, onRecorded: () => void): void {
    if (this.shown.has(key)) return;
    this.shown.add(key);
    this.openFor = key;
    rpc.switchServers.markFreeBetaSeen(serverId).then(onRecorded, (cause: unknown) => {
      log.warn('free beta: shown, but the server did not record it', {
        serverId,
        error: cause,
      });
    });
  }

  close(): void {
    this.openFor = null;
  }
}

export const freeBetaStore = new FreeBetaStore();

/** Who a notice is for: one person on one server. */
export function freeBetaPersonKey(serverId: string, userId: string): string {
  return `${serverId}\u0000${userId}`;
}
