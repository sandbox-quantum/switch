import { makeAutoObservable } from 'mobx';
import type { CloudEntry } from '@renderer/features/switch-servers/switch-cloud-origin';
import type { SwitchCloudAvailability } from '@renderer/features/switch-servers/switch-cloud-store';

/** Where this install remembers the Switch Cloud invite has been shown. */
const INVITE_SHOWN_KEY = 'switchCloud.invite.shown';

/**
 * Whether someone has been through Switch Cloud on this install: its entry is
 * signed in now, or was onboarded before.
 */
export function beenThroughCloud(entry: CloudEntry | null): boolean {
  return entry !== null && (entry.connected === true || entry.onboarded);
}

/** What decides whether the Switch Cloud invite opens by itself now. */
export type CloudInviteMoment = {
  /** This build has the first-run pages the invite leads into. */
  onboardingBuilt: boolean;
  /** Whether this build can connect to Switch Cloud, as the first run's choice reads it. */
  cloud: SwitchCloudAvailability['kind'];
  /** How many servers this install holds, or null until the list has been read. */
  serverCount: number | null;
  /** The build's Switch Cloud entry here, or null when there is none. */
  cloudEntry: CloudEntry | null;
  /** The first-run pages are on screen, or behind Settings. */
  onboardingInProgress: boolean;
  /** This install has shown the invite before. */
  shownBefore: boolean;
  /**
   * The Free Beta notice, or the switch-buddy pop-up, has opened in this
   * launch: one such notice per launch.
   */
  anotherNoticeThisLaunch: boolean;
  /** The switch-buddy pop-up is open, or may open once the agents list is in. */
  buddyIntroAhead: boolean;
  /** A server this Console runs is starting or updating, as it may on launch. */
  managedServerBusy: boolean;
  /** The Free Beta notice may still open by itself in the window. */
  freeBetaMayOpen: boolean;
};

/**
 * Whether to invite someone who set Switch up before Switch Cloud to try it:
 * they have a server, have not been through Switch Cloud, and this build can
 * reach it. Once per install, never over first run, and never beside another
 * notice that opens by itself.
 */
export function cloudInviteDue(moment: CloudInviteMoment): boolean {
  return (
    moment.onboardingBuilt &&
    moment.cloud === 'open' &&
    moment.serverCount !== null &&
    moment.serverCount > 0 &&
    // A sign-in not yet checked may be a live one.
    moment.cloudEntry?.connected !== null &&
    !beenThroughCloud(moment.cloudEntry) &&
    !moment.onboardingInProgress &&
    !moment.managedServerBusy &&
    !moment.shownBefore &&
    !moment.anotherNoticeThisLaunch &&
    !moment.buddyIntroAhead &&
    !moment.freeBetaMayOpen
  );
}

/** The invite on screen, and whether it has opened, here or in an earlier launch. */
class CloudInviteStore {
  open = false;
  shownThisLaunch = false;
  shownBefore = localStorage.getItem(INVITE_SHOWN_KEY) !== null;

  constructor() {
    makeAutoObservable(this);
  }

  /** Open it, remembered as it opens: it is offered once per install, whatever the answer. */
  show(): void {
    if (this.shownBefore) return;
    localStorage.setItem(INVITE_SHOWN_KEY, new Date().toISOString());
    this.shownBefore = true;
    this.shownThisLaunch = true;
    this.open = true;
  }

  close(): void {
    this.open = false;
  }
}

export const cloudInviteStore = new CloudInviteStore();
