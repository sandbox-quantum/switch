import { compareStructural, makeAutoObservable, reaction } from 'mobx';
import { log } from '@renderer/utils/logger';
import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type { Workspace } from '@shared/core/workspaces/workspaces';

/** Where a fresh install is in getting its first server. */
export type OnboardingPage =
  | 'welcome'
  | 'howToRun'
  | 'local'
  | 'connect'
  | 'signIn'
  | 'pickWorkspace'
  | 'createWorkspace'
  | 'meetBuddy';

/**
 * The first-run flow's place in itself.
 *
 * Held in a store rather than in the page that draws it, because the flow
 * outlives its own component. The shell takes the window away from it whenever
 * Settings is opened, and it decides between the first-run pages and the
 * workspace from the server list — which stops being empty halfway through the
 * flow, the moment the server is added but several pages before the user has
 * signed in to it. Without somewhere to say "still going", adding the server
 * would throw the user out of the flow that added it.
 *
 * Only the page, the server and a workspace already created survive being
 * unmounted. What is half typed into a form does not: the fields belong to the
 * page drawing them, so a stray ⌘, on the connect page costs the two addresses.
 *
 * Once the flow has a server, where it is also outlives the app
 * ({@link RESUME_KEY}): the server is in the list from the moment it is added,
 * so a launch that read only the list would open the app on a server never
 * signed in to, or with no workspace, and the rest of the flow would be lost.
 */
/** Where this install remembers the first-run intro has played. */
const INTRO_PLAYED_KEY = 'onboarding.introPlayed';

/** Where this install remembers a first run that has a server and has not finished. */
const RESUME_KEY = 'onboarding.resume';

/** The pages a first run is picked up at, on the next launch, if it stopped on one. */
const RESUMABLE_PAGES = ['signIn', 'pickWorkspace', 'createWorkspace', 'meetBuddy'] as const;
type ResumablePage = (typeof RESUMABLE_PAGES)[number];

type Via = 'external' | 'cloud' | 'local';
const VIAS: readonly string[] = ['external', 'cloud', 'local'] satisfies Via[];

/** What a launch needs to carry on a first run from where the last one stopped. */
export type ResumePoint = {
  serverId: string;
  via: Via;
  page: ResumablePage;
  signInSkipped: boolean;
};

function isResumable(page: string): page is ResumablePage {
  return (RESUMABLE_PAGES as readonly string[]).includes(page);
}

/** The saved first run, or null for one this build can't read. */
export function parseResumePoint(raw: string): ResumePoint | null {
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof value !== 'object' || value === null) return null;
  const { serverId, via, page, signInSkipped } = value as Record<string, unknown>;
  if (typeof serverId !== 'string' || serverId === '') return null;
  if (typeof via !== 'string' || !VIAS.includes(via)) return null;
  if (typeof page !== 'string' || !isResumable(page)) return null;
  if (typeof signInSkipped !== 'boolean') return null;
  return { serverId, via: via as Via, page, signInSkipped };
}

function readResumePoint(): ResumePoint | null {
  const raw = localStorage.getItem(RESUME_KEY);
  if (raw === null) return null;
  const point = parseResumePoint(raw);
  if (point === null) {
    log.warn('onboarding: the saved first run could not be read; not resuming it', { raw });
    localStorage.removeItem(RESUME_KEY);
  }
  return point;
}

export class OnboardingStore {
  page: OnboardingPage = 'welcome';
  /**
   * The server the connect page added, and the subject of the pages after it.
   * By id: the flow draws the server as the list has it, which is also what
   * tells it the server has been removed.
   */
  serverId: string | null = null;
  /**
   * How that server was reached: typed in on the connect page, chosen as
   * Switch Cloud, or started on this computer. Decides where Back from
   * sign-in goes and which path the pages after it are reported under.
   */
  via: Via = 'external';
  /**
   * The workspace the create page made on that server, kept until the window
   * is in it. Entering it can fail after the server has made it, and a create
   * page drawn afresh — after Settings, or the picker — would otherwise offer
   * to make it again, which the server refuses for the name or answers with a
   * second workspace.
   */
  createdWorkspace: Workspace | null = null;
  /**
   * This flow was picked up at launch from where the last one stopped, so its
   * server may have been removed in between; if it has, there is nothing left
   * to set up.
   */
  resumed = false;
  /** The workspaces that server said the account is in, once it has been asked. */
  serverWorkspaces: Workspace[] | null = null;
  /**
   * How many other ways in that server listed alongside: invitations to the
   * account's address, and workspaces open to its domain.
   */
  joinOfferCount = 0;
  /**
   * The server a managed path brought up, and the page that brought it up.
   *
   * The page is kept with it because the two managed paths do not share one:
   * starting a stack on a host and then walking back to pick the local one
   * leaves a server that the page now on screen did not make, and an exit
   * offered to it would take the user somewhere they did not set up.
   */
  registeredOn: { page: OnboardingPage; serverId: string } | null = null;
  /**
   * The server was already signed in to when it was reached, so the flow went
   * from it straight to the workspace: Back from there returns to the page
   * that reached it, not to a sign-in form it never showed.
   */
  signInSkipped = false;
  /**
   * The user has gone past the welcome page since the flow last started.
   *
   * Walking back to it does not undo that: the server list may hold the server
   * the attempt registered by then, and a welcome page that no longer counted
   * as in progress would hand the window to the workspace — Back would leave
   * the flow rather than walk it.
   */
  begun = false;
  /**
   * The flow was opened on purpose from a dev or canary build that already has
   * servers, to walk through the first-run pages again. It keeps the flow on
   * screen from its welcome page, which a launch with servers would otherwise
   * skip, and offers a way back to the app from every page.
   */
  rehearsal = false;
  /**
   * The flow was opened from the app to onboard on Switch Cloud — the invite,
   * or the switcher's Get started — by someone who has servers already, and
   * the workspace they were in then (null for none). Every page then offers a
   * way back to that workspace, and the flow is not picked up on the next
   * launch: they came from the app, and the switcher offers it again.
   */
  fromApp: { workspaceId: string | null } | null = null;
  /**
   * Whether this install has ever played the intro, here or over the app. Unlike
   * `introPending`, a rehearsal does not take it back: an install onboarded
   * before the intro existed is offered it once over the app on this alone.
   */
  introSeen = localStorage.getItem(INTRO_PLAYED_KEY) !== null;
  /**
   * The intro still to play before Welcome: on the first run of this install,
   * and again when the pages are rehearsed.
   */
  introPending = !this.introSeen;

  constructor() {
    const saved = readResumePoint();
    if (saved !== null) {
      this.serverId = saved.serverId;
      this.via = saved.via;
      this.signInSkipped = saved.signInSkipped;
      // The picker asks the server again, and goes on to the form itself when
      // the account is in nothing; a workspace made before the app closed is
      // then one it opens, not one the form makes a second time. What the
      // server still asks around it (the license, the team questions) is its
      // answer on this launch, not something saved here.
      this.page = saved.page === 'createWorkspace' ? 'pickWorkspace' : saved.page;
      this.begun = true;
      this.resumed = true;
    }
    makeAutoObservable(this);
    reaction(
      () => this.resumePoint,
      (point) => {
        if (point === null) localStorage.removeItem(RESUME_KEY);
        else localStorage.setItem(RESUME_KEY, JSON.stringify(point));
      },
      { equals: compareStructural }
    );
  }

  /**
   * Where the next launch should pick this flow up, or null for nowhere: a
   * flow with no server yet has nothing a launch would skip, and a rehearsal
   * runs on an install that has its app already.
   */
  get resumePoint(): ResumePoint | null {
    if (
      this.rehearsal ||
      this.fromApp !== null ||
      this.serverId === null ||
      !isResumable(this.page)
    )
      return null;
    return {
      serverId: this.serverId,
      via: this.via,
      page: this.page,
      signInSkipped: this.signInSkipped,
    };
  }

  /**
   * Whether the user has committed to setting a server up.
   *
   * The welcome page is not in progress when the flow opens on it: it asks a
   * question and nothing has been started, so a launch that finds servers
   * should go straight past it. Walked back to, it still is.
   */
  get inProgress(): boolean {
    return this.rehearsal || this.begun || this.page !== 'welcome';
  }

  /**
   * The page Back leads to from the one on screen, or null where there is
   * none: the welcome page starts the flow, Meet switch-buddy is past the
   * point of going back, and the create page has nothing behind it when the
   * picker sent the user straight there.
   */
  get previousPage(): OnboardingPage | null {
    switch (this.page) {
      case 'welcome':
        return null;
      case 'howToRun':
        return 'welcome';
      case 'local':
      case 'connect':
        return 'howToRun';
      case 'signIn':
        return this.pageBeforeSignIn;
      case 'pickWorkspace':
      case 'meetBuddy':
        // Meet switch-buddy draws the picker when no workspace is open, and
        // goes back the way the picker does; once the buddy itself is on
        // screen its page offers no Back into the flow.
        if (this.via === 'local') return 'howToRun';
        return this.signInSkipped ? this.pageBeforeSignIn : 'signIn';
      case 'createWorkspace':
        return this.pickerHasChoices ? 'pickWorkspace' : null;
    }
  }

  /**
   * The page that reached the server signed in to: the question for Switch
   * Cloud, the address form otherwise. None for an onboarding opened from the
   * app, which reached it from there.
   */
  private get pageBeforeSignIn(): OnboardingPage | null {
    if (this.fromApp !== null) return null;
    return this.via === 'cloud' ? 'howToRun' : 'connect';
  }

  /** Open the first-run pages from their start, whatever the install holds. */
  rehearse(): void {
    this.reset();
    this.rehearsal = true;
    this.introPending = true;
  }

  /**
   * The intro has played, or was skipped: what it stood in front of — Welcome,
   * or the app — is next, and it does not play again.
   */
  introPlayed(): void {
    localStorage.setItem(INTRO_PLAYED_KEY, new Date().toISOString());
    this.introSeen = true;
    this.introPending = false;
  }

  goTo(page: OnboardingPage): void {
    // Walking back to the welcome page gives up on the attempt, including the
    // server it may already have registered and what that server answered.
    // Holding on to that reference would point the next attempt's save at a row
    // the user is free to delete in the meantime — the window is the workspace
    // again the moment one exists — and nothing short of a restart would clear
    // it.
    if (page === 'welcome') {
      this.serverId = null;
      this.via = 'external';
      this.createdWorkspace = null;
      this.resumed = false;
      this.serverWorkspaces = null;
      this.joinOfferCount = 0;
      this.registeredOn = null;
      this.signInSkipped = false;
    } else {
      this.begun = true;
    }
    this.page = page;
  }

  /** Step back to the previous page, staying put where there is none. Returns the page now on screen. */
  back(): OnboardingPage {
    const previous = this.previousPage;
    if (previous !== null) this.goTo(previous);
    return this.page;
  }

  /**
   * A managed path has registered its server.
   *
   * Reported from an effect that fires on every render of a page whose stack is
   * up, so writing the same pair again has to be a no-op — a fresh object each
   * time would notify, re-render and report again without end.
   */
  registered(page: OnboardingPage, serverId: string): void {
    if (this.registeredOn?.page === page && this.registeredOn.serverId === serverId) return;
    this.registeredOn = { page, serverId };
  }

  /**
   * A server was added or found. Signing in to it is next, unless this Console
   * is signed in to it already — replaying these pages against a server it
   * knows — when the workspace is.
   */
  connected(server: SwitchServer, via: 'external' | 'cloud', signedIn: boolean): void {
    this.serverId = server.id;
    this.via = via;
    this.createdWorkspace = null;
    this.resumed = false;
    this.signInSkipped = signedIn;
    this.begun = true;
    this.page = signedIn ? 'pickWorkspace' : 'signIn';
  }

  /**
   * Onboard on Switch Cloud from the app: from signing in to `server`, or
   * from the workspace where this Console is signed in to it already.
   * `returnTo` is the workspace the window was in, for the way back.
   */
  startCloudFromApp(server: SwitchServer, signedIn: boolean, returnTo: string | null): void {
    this.startFromApp(server, 'cloud', signedIn, returnTo);
  }

  /**
   * Open the first-run pages on `server` from the app, as
   * {@link startCloudFromApp} does for Switch Cloud: after leaving the last
   * organization the account had a workspace in there, the picker is where it
   * joins or sets up another.
   */
  startFromApp(
    server: SwitchServer,
    via: 'external' | 'cloud',
    signedIn: boolean,
    returnTo: string | null
  ): void {
    this.reset();
    this.fromApp = { workspaceId: returnTo };
    this.connected(server, via, signedIn);
  }

  /**
   * The stack on this computer is up, and Console signed in to it as its
   * admin: there is no sign-in page, so the workspace is next.
   */
  startedLocally(server: SwitchServer): void {
    this.serverId = server.id;
    this.via = 'local';
    this.createdWorkspace = null;
    this.resumed = false;
    this.signInSkipped = false;
    this.begun = true;
    this.page = 'pickWorkspace';
  }

  /**
   * What the server answered when asked which workspaces this account is in.
   *
   * Kept so the create page knows whether there was anything to come back to:
   * an account with no membership is sent straight to the form, and offering it
   * a Back to a list of nothing would be a door onto a blank wall.
   */
  resolved(workspaces: Workspace[], joinOfferCount: number): void {
    this.serverWorkspaces = workspaces;
    this.joinOfferCount = joinOfferCount;
  }

  /** The create page made `workspace`; with null, the window is in it now. */
  rememberCreated(workspace: Workspace | null): void {
    this.createdWorkspace = workspace;
  }

  /** The workspace the create page made on `serverId` that the window is not in yet, if any. */
  createdOn(serverId: string): Workspace | null {
    return this.createdWorkspace?.serverId === serverId ? this.createdWorkspace : null;
  }

  /** Whether Pick a workspace had anything to offer: a membership, an invitation or an open workspace. */
  get pickerHasChoices(): boolean {
    return (this.serverWorkspaces?.length ?? 0) > 0 || this.joinOfferCount > 0;
  }

  /**
   * The account on `serverId` is gone, so a first run on it — the one on
   * screen, or the one saved for the next launch — has nothing to carry on
   * with. A flow on another server is left as it is.
   */
  forgetServer(serverId: string): void {
    if (this.serverId === serverId || this.registeredOn?.serverId === serverId) this.reset();
  }

  reset(): void {
    this.page = 'welcome';
    this.serverId = null;
    this.via = 'external';
    this.createdWorkspace = null;
    this.resumed = false;
    this.serverWorkspaces = null;
    this.joinOfferCount = 0;
    this.registeredOn = null;
    this.signInSkipped = false;
    this.begun = false;
    this.rehearsal = false;
    this.fromApp = null;
  }
}

export const onboardingStore = new OnboardingStore();
