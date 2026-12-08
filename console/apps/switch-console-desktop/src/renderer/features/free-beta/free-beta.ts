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
  /** Whether that server's flags have been read yet: until then it may be Switch Cloud. */
  flagsKnown: boolean;
  signedIn: boolean;
  /**
   * The signed-in person, or null until the server's status names them: the
   * marker is theirs, so it is not asked, nor the notice owed, before then.
   */
  userId: string | null;
  /**
   * The server's marker: false until the person has been shown the notice,
   * here or in the dashboard. Null on a server too old to keep one, where
   * this computer remembers it instead (`shownOnThisComputer`), and undefined
   * while it is being asked.
   */
  seen: boolean | null | undefined;
  /** On a server too old to keep the marker: this computer has shown the person the notice. */
  shownOnThisComputer: boolean;
  /** The switch-buddy pop-up is open, or about to be: the notice waits its turn. */
  buddyIntroAhead: boolean;
  /**
   * The Switch Cloud invite, which carries the same notice, opened in this
   * launch: one of them per launch, so this one does not open as well.
   */
  inviteShownThisLaunch: boolean;
};

/** Whether the person is still to be shown the notice; undefined until that is known. */
export function freeBetaUnseen(moment: FreeBetaMoment): boolean | undefined {
  if (moment.seen === undefined) return undefined;
  if (moment.seen === null) return !moment.shownOnThisComputer;
  return !moment.seen;
}

/** On Switch Cloud, signed in, in a workspace, past first run: where the notice belongs. */
function inPlace(moment: FreeBetaMoment, switchCloud: boolean): boolean {
  return (
    moment.serverId !== null &&
    moment.workspaceId !== null &&
    !moment.onboardingInProgress &&
    switchCloud &&
    moment.signedIn &&
    moment.userId !== null
  );
}

/** Whether the Free Beta notice is owed to the person now. */
export function freeBetaDue(moment: FreeBetaMoment): boolean {
  return (
    inPlace(moment, moment.switchCloud) &&
    freeBetaUnseen(moment) === true &&
    !moment.buddyIntroAhead &&
    !moment.inviteShownThisLaunch
  );
}

/**
 * Whether the notice may still open by itself here: owed, or not yet known
 * not to be — its server's flags or marker still being read, or the
 * switch-buddy pop-up ahead of it. What plays under it (switch-buddy's first
 * messages) waits meanwhile, as the dashboard's chats wait for it.
 */
export function freeBetaMayOpen(moment: FreeBetaMoment): boolean {
  return (
    inPlace(moment, moment.switchCloud || !moment.flagsKnown) &&
    freeBetaUnseen(moment) !== false &&
    !moment.inviteShownThisLaunch
  );
}

/**
 * Whether the notice is owed but the Switch Cloud invite showed it in this
 * launch, on the way here: it is recorded as shown rather than opened again.
 */
export function freeBetaShownByInvite(moment: FreeBetaMoment): boolean {
  return (
    inPlace(moment, moment.switchCloud) &&
    freeBetaUnseen(moment) === true &&
    moment.inviteShownThisLaunch
  );
}

/** The react-query key of the server's marker, per person. */
export function freeBetaSeenKey(serverId: string | null, userId: string | null) {
  return ['free-beta-seen', serverId, userId] as const;
}

/**
 * How the server's marker is read, per person: once, kept for the run (the
 * notice records itself as shown when it opens), and not retried.
 */
export function freeBetaSeenQuery(serverId: string | null, userId: string | null) {
  return {
    queryKey: freeBetaSeenKey(serverId, userId),
    queryFn: () => rpc.switchServers.freeBetaSeen(serverId!),
    staleTime: Infinity,
    retry: false,
  } as const;
}

/** Where this computer remembers showing the notice to a person on a server too old to. */
export function freeBetaShownHereKey(serverId: string, userId: string): string {
  return `freeBeta.shownHere:${serverId}:${userId}`;
}

/** Whether this computer has shown the notice to a person on a server too old to remember it. */
export function freeBetaShownHere(serverId: string, userId: string): boolean {
  return localStorage.getItem(freeBetaShownHereKey(serverId, userId)) !== null;
}

/** One person on one server: whose notice it is. */
export type FreeBetaPerson = { serverId: string; userId: string };

/**
 * Who keeps the record of the notice being shown: the server, or, on one too
 * old to, this computer.
 */
export type FreeBetaRecordKeeper = 'server' | 'computer';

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

  /** Whether the notice has been shown, or recorded as shown, since the app started. */
  get shownThisLaunch(): boolean {
    return this.shown.size > 0;
  }

  /**
   * Open the notice and record that it was shown, so it never opens again
   * here or, where the server keeps the record, in the dashboard.
   * `onRecorded` runs once the server has it. A write that fails is logged:
   * the notice was seen all the same, and it may open once more on the next
   * launch.
   */
  open(person: FreeBetaPerson, keeper: FreeBetaRecordKeeper, onRecorded: () => void): void {
    const key = freeBetaPersonKey(person.serverId, person.userId);
    if (this.shown.has(key)) return;
    this.record(person, keeper, onRecorded);
    this.openFor = key;
  }

  /** Record the notice as shown without opening it: the person was shown it another way. */
  record(person: FreeBetaPerson, keeper: FreeBetaRecordKeeper, onRecorded: () => void): void {
    const key = freeBetaPersonKey(person.serverId, person.userId);
    if (this.shown.has(key)) return;
    this.shown.add(key);
    if (keeper === 'computer') {
      localStorage.setItem(
        freeBetaShownHereKey(person.serverId, person.userId),
        new Date().toISOString()
      );
      return;
    }
    const { serverId } = person;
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
