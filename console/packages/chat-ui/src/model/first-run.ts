/** Something done on the way in, as the first-run steps report it. */
export type OnboardingAction =
  | 'license_accepted'
  | 'workspace_created'
  | 'survey_answered'
  | 'invite_link_entered';

/** A first-run step that reports being opened. */
export type OnboardingStepPage = 'license' | 'team_survey';

/**
 * Where the first-run steps report what happens on them. The app decides
 * what to send and where; the steps only say what happened.
 */
export type OnboardingTelemetry = {
  /** A step opened: once each time it is shown, not on every render. */
  pageShown: (page: OnboardingStepPage) => void;
  done: (action: OnboardingAction) => void;
  /** The call behind `action` threw `error`. */
  failed: (action: OnboardingAction, error: unknown) => void;
  /** What the person entered was refused before anything was sent. */
  refused: (action: OnboardingAction) => void;
};

/** The person's first name, for buddy to greet them by, capitalised; null without one. */
export function firstNameOf(name: string | null | undefined): string | null {
  const first = name?.trim().split(/\s+/)[0];
  return first ? first[0].toUpperCase() + first.slice(1) : null;
}

/** buddy's hello and who it is, by the person's first name when it has one. */
export function greeting(name: string | null | undefined): string {
  const first = firstNameOf(name);
  return `Hi ${first ?? 'there'}! I’ll be your buddy assistant for anything Switch related.`;
}

/** How buddy introduces itself, centre stage, before it first speaks. */
export type BuddyIntro = { eyebrow: string; heading: string; text: string };

/** buddy's introduction to someone who has just signed up, by their first name when it has one. */
export function buddyIntro(name: string | null | undefined): BuddyIntro {
  const first = firstNameOf(name);
  return {
    eyebrow: first ? `Welcome to Switch, ${first}` : 'Welcome to Switch',
    heading: 'Meet Switch Buddy',
    text: 'Your personal assistant for everything Switch.',
  };
}

/** What buddy says over the license: as the first thing after signing up, or
 * when the license has changed since it was accepted. */
export function licenseLines(when: 'first' | 'changed'): string[] {
  return when === 'first'
    ? ['First things first – the license. Have a read, then accept it to get going.']
    : ['The license Switch is offered under has changed. Have a read, then accept it to carry on.'];
}

/** What buddy says over the team survey. */
export const TEAM_SURVEY_LINES = ['Nice! A few quick questions to get to know you.'];

/** The tab's note that its person pressed accept for a license version, kept
 * until the server has recorded it: a page that loads again before the answer
 * says the acceptance didn't arrive and asks for another press, rather than
 * losing it silently; it is never sent again on its own. Session storage, so it
 * never outlives the tab. */
export function pendingAcceptKey(userId: string): string {
  return `switch.license.accepting:${userId}`;
}

/** Forget a pending press: the server has the acceptance, whether or not the page saw the answer. */
export function clearPendingAccept(userId: string): void {
  window.sessionStorage.removeItem(pendingAcceptKey(userId));
}
