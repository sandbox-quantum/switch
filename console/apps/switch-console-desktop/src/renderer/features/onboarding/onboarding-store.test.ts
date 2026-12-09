import { describe, expect, it, vi } from 'vitest';

// The store reads whether the intro has played as it is created; Node has no localStorage.
vi.hoisted(() => {
  const stored = new Map<string, string>();
  globalThis.localStorage = {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => void stored.set(key, value),
    removeItem: (key: string) => void stored.delete(key),
    clear: () => stored.clear(),
    key: (index: number) => [...stored.keys()][index] ?? null,
    get length() {
      return stored.size;
    },
  };
});

const warn = vi.hoisted(() => vi.fn());
vi.mock('@renderer/utils/logger', () => ({ log: { warn, info: vi.fn() } }));

import type { SwitchServer } from '@shared/core/switch-servers/switch-servers';
import type { Workspace } from '@shared/core/workspaces/workspaces';
import {
  OnboardingStore,
  onboardingStore,
  parseResumePoint,
  type OnboardingPage,
} from './onboarding-store';

describe('the first-run intro', () => {
  it('plays on a fresh install, then not again until the pages are replayed', () => {
    expect(onboardingStore.introPending).toBe(true);
    expect(onboardingStore.introSeen).toBe(false);
    onboardingStore.introPlayed();
    expect(onboardingStore.introPending).toBe(false);
    expect(onboardingStore.introSeen).toBe(true);
    expect(localStorage.getItem('onboarding.introPlayed')).not.toBeNull();
    onboardingStore.reset();
    expect(onboardingStore.introPending).toBe(false);
    onboardingStore.rehearse();
    expect(onboardingStore.introPending).toBe(true);
  });

  it('stays seen through a rehearsal, so the app does not offer it again', () => {
    onboardingStore.introPlayed();
    onboardingStore.rehearse();
    onboardingStore.reset();

    expect(onboardingStore.introSeen).toBe(true);
  });
});

describe('replaying the first-run pages', () => {
  it('keeps the flow on screen from its welcome page', () => {
    onboardingStore.reset();
    expect(onboardingStore.inProgress).toBe(false);

    onboardingStore.rehearse();

    expect(onboardingStore.page).toBe('welcome');
    expect(onboardingStore.inProgress).toBe(true);
  });

  it('survives walking back to the welcome page', () => {
    onboardingStore.rehearse();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('welcome');

    expect(onboardingStore.inProgress).toBe(true);
  });

  it('ends when the flow is finished or left', () => {
    onboardingStore.rehearse();
    onboardingStore.reset();

    expect(onboardingStore.rehearsal).toBe(false);
    expect(onboardingStore.inProgress).toBe(false);
  });
});

const SERVER = {
  id: 'srv-1',
  name: 'switch.example.com',
  url: 'https://switch.example.com',
  dashboardUrl: null,
} as SwitchServer;

/** Press Back until it stops moving, recording each page it lands on. */
function backToTheStart(): OnboardingPage[] {
  const visited: OnboardingPage[] = [];
  for (let i = 0; i < 10; i++) {
    const before = onboardingStore.page;
    const after = onboardingStore.back();
    if (after === before) return visited;
    visited.push(after);
  }
  throw new Error('Back never came to rest');
}

describe('going back through the first-run pages', () => {
  it('walks Switch Cloud back to the welcome page and stays in the flow', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.connected(SERVER, 'cloud', false);
    onboardingStore.goTo('pickWorkspace');

    expect(backToTheStart()).toEqual(['signIn', 'howToRun', 'welcome']);
    // The Cloud is in the server list by now: a welcome page that was no
    // longer in progress would hand the window to the workspace.
    expect(onboardingStore.inProgress).toBe(true);
    expect(onboardingStore.page).toBe('welcome');
  });

  it('walks a typed-in server back through its address form', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('connect');
    onboardingStore.connected(SERVER, 'external', false);
    onboardingStore.goTo('pickWorkspace');

    expect(backToTheStart()).toEqual(['signIn', 'connect', 'howToRun', 'welcome']);
    expect(onboardingStore.inProgress).toBe(true);
  });

  it('walks the stack on this computer back to the question, not to a sign-in it never had', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('local');
    onboardingStore.registered('local', SERVER.id);
    onboardingStore.startedLocally(SERVER);

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(backToTheStart()).toEqual(['howToRun', 'welcome']);
    expect(onboardingStore.inProgress).toBe(true);
  });

  it('goes back from the local setup page to the question', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('local');

    expect(backToTheStart()).toEqual(['howToRun', 'welcome']);
    expect(onboardingStore.inProgress).toBe(true);
  });

  it('skips the sign-in page on the way back when the server was already signed in to', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.connected(SERVER, 'cloud', true);

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(backToTheStart()).toEqual(['howToRun', 'welcome']);

    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('connect');
    onboardingStore.connected(SERVER, 'external', true);

    expect(backToTheStart()).toEqual(['connect', 'howToRun', 'welcome']);
  });

  it('goes back from the picker drawn in place of switch-buddy the way the picker does', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('local');
    onboardingStore.startedLocally(SERVER);
    onboardingStore.goTo('meetBuddy');

    expect(onboardingStore.previousPage).toBe('howToRun');
  });

  it('goes back from creating a workspace only when the picker offered a choice', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.connected(SERVER, 'external', false);
    onboardingStore.goTo('pickWorkspace');
    onboardingStore.resolved([], 0);
    onboardingStore.goTo('createWorkspace');

    expect(onboardingStore.previousPage).toBeNull();
    expect(onboardingStore.back()).toBe('createWorkspace');

    onboardingStore.resolved([], 1);
    expect(onboardingStore.back()).toBe('pickWorkspace');
  });

  it('stays on the welcome page, and forgets the attempt, when Back is pressed there', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.connected(SERVER, 'cloud', false);
    backToTheStart();

    expect(onboardingStore.back()).toBe('welcome');
    expect(onboardingStore.serverId).toBeNull();
    expect(onboardingStore.signInSkipped).toBe(false);
  });

  it('is not in progress on a welcome page nobody has left yet', () => {
    onboardingStore.reset();
    expect(onboardingStore.back()).toBe('welcome');
    expect(onboardingStore.inProgress).toBe(false);
  });
});

const RESUME_KEY = 'onboarding.resume';

/** The store as the next launch of the app makes it, from what this one saved. */
function relaunch(): OnboardingStore {
  return new OnboardingStore();
}

describe('picking the first run up at the next launch', () => {
  it('carries on at the page it stopped on, on the server it added', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('connect');
    onboardingStore.connected(SERVER, 'external', false);

    let next = relaunch();
    expect(next.page).toBe('signIn');
    expect(next.serverId).toBe('srv-1');
    expect(next.inProgress).toBe(true);
    expect(next.resumed).toBe(true);
    // Back from it still goes the way the flow came.
    expect(next.previousPage).toBe('connect');

    onboardingStore.goTo('pickWorkspace');
    next = relaunch();
    expect(next.page).toBe('pickWorkspace');

    onboardingStore.goTo('meetBuddy');
    expect(relaunch().page).toBe('meetBuddy');
  });

  it('asks the picker again rather than reopening the create form', () => {
    // The picker goes on to the form itself when the account is in nothing,
    // and opens a workspace made before the app closed instead of offering to
    // make it a second time.
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.startedLocally(SERVER);
    onboardingStore.goTo('createWorkspace');

    const next = relaunch();
    expect(next.page).toBe('pickWorkspace');
    expect(next.via).toBe('local');
    expect(next.previousPage).toBe('howToRun');
  });

  it('keeps whether the sign-in was skipped, so Back goes where it went', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.connected(SERVER, 'cloud', true);

    const next = relaunch();
    expect(next.page).toBe('pickWorkspace');
    expect(next.previousPage).toBe('howToRun');
  });

  it('forgets the flow once it is finished, left or walked back to its start', () => {
    onboardingStore.reset();
    onboardingStore.connected(SERVER, 'external', false);
    onboardingStore.reset();
    expect(localStorage.getItem(RESUME_KEY)).toBeNull();
    expect(relaunch().inProgress).toBe(false);

    onboardingStore.connected(SERVER, 'external', false);
    onboardingStore.goTo('welcome');
    expect(localStorage.getItem(RESUME_KEY)).toBeNull();
  });

  it('saves nothing before there is a server to come back to', () => {
    onboardingStore.reset();
    onboardingStore.goTo('howToRun');
    onboardingStore.goTo('connect');

    expect(localStorage.getItem(RESUME_KEY)).toBeNull();
    expect(relaunch().inProgress).toBe(false);
  });

  it('does not reopen a rehearsal: the install has its app already', () => {
    onboardingStore.rehearse();
    onboardingStore.goTo('howToRun');
    onboardingStore.connected(SERVER, 'external', true);

    expect(localStorage.getItem(RESUME_KEY)).toBeNull();
    onboardingStore.reset();
  });

  it('starts as a fresh launch, and says so, when what was saved cannot be read', () => {
    localStorage.setItem(RESUME_KEY, '{"serverId":"srv-1","page":"nowhere"}');

    const next = relaunch();

    expect(next.inProgress).toBe(false);
    expect(next.serverId).toBeNull();
    expect(localStorage.getItem(RESUME_KEY)).toBeNull();
    expect(warn).toHaveBeenCalled();
  });

  it('reads only what it saved', () => {
    const saved = { serverId: 'srv-1', via: 'cloud', page: 'signIn', signInSkipped: false };
    expect(parseResumePoint(JSON.stringify(saved))).toEqual(saved);
    expect(parseResumePoint('not json')).toBeNull();
    expect(parseResumePoint(JSON.stringify({ ...saved, via: 'carrier-pigeon' }))).toBeNull();
    expect(parseResumePoint(JSON.stringify({ ...saved, page: 'welcome' }))).toBeNull();
    expect(parseResumePoint(JSON.stringify({ ...saved, serverId: '' }))).toBeNull();
    expect(parseResumePoint(JSON.stringify({ ...saved, signInSkipped: 'no' }))).toBeNull();
  });
});

describe('a workspace created but not entered', () => {
  const CREATED = { id: 'ws-9', serverId: 'srv-1', name: 'Acme' } as Workspace;

  it('outlives the page that made it, for that server only', () => {
    onboardingStore.reset();
    onboardingStore.connected(SERVER, 'external', false);
    onboardingStore.goTo('createWorkspace');
    onboardingStore.rememberCreated(CREATED);
    onboardingStore.goTo('pickWorkspace');
    onboardingStore.goTo('createWorkspace');

    expect(onboardingStore.createdOn('srv-1')).toEqual(CREATED);
    expect(onboardingStore.createdOn('srv-2')).toBeNull();
  });

  it('is let go once entered, or when the flow moves to another server or ends', () => {
    onboardingStore.reset();
    onboardingStore.connected(SERVER, 'external', false);
    onboardingStore.rememberCreated(CREATED);
    onboardingStore.rememberCreated(null);
    expect(onboardingStore.createdOn('srv-1')).toBeNull();

    onboardingStore.rememberCreated(CREATED);
    onboardingStore.connected({ ...SERVER, id: 'srv-2' }, 'external', false);
    expect(onboardingStore.createdOn('srv-1')).toBeNull();

    onboardingStore.rememberCreated(CREATED);
    onboardingStore.reset();
    expect(onboardingStore.createdWorkspace).toBeNull();
  });
});

describe('the account a first run is on, deleted', () => {
  it('forgets the first run on that server, and the launch that would pick it up', () => {
    onboardingStore.reset();
    onboardingStore.connected(SERVER, 'external', true);
    expect(localStorage.getItem('onboarding.resume')).not.toBeNull();

    onboardingStore.forgetServer('srv-1');

    expect(onboardingStore.serverId).toBeNull();
    expect(onboardingStore.page).toBe('welcome');
    expect(onboardingStore.resumePoint).toBeNull();
    expect(localStorage.getItem('onboarding.resume')).toBeNull();
  });

  it('leaves a first run on another server alone', () => {
    onboardingStore.reset();
    onboardingStore.connected(SERVER, 'external', false);

    onboardingStore.forgetServer('srv-2');

    expect(onboardingStore.serverId).toBe('srv-1');
    expect(onboardingStore.page).toBe('signIn');
  });
});

describe("Switch Cloud's onboarding, opened from the app", () => {
  it('starts at signing in, in progress, and offers no page behind it but the app', () => {
    onboardingStore.startCloudFromApp(SERVER, false, 'ws-1');

    expect(onboardingStore.page).toBe('signIn');
    expect(onboardingStore.via).toBe('cloud');
    expect(onboardingStore.inProgress).toBe(true);
    expect(onboardingStore.fromApp).toEqual({ workspaceId: 'ws-1' });
    expect(onboardingStore.previousPage).toBeNull();

    onboardingStore.goTo('pickWorkspace');
    expect(onboardingStore.previousPage).toBe('signIn');
    onboardingStore.reset();
    expect(onboardingStore.fromApp).toBeNull();
  });

  it('starts at the workspace when this Console is signed in to the Cloud already', () => {
    onboardingStore.startCloudFromApp(SERVER, true, null);

    expect(onboardingStore.page).toBe('pickWorkspace');
    expect(onboardingStore.previousPage).toBeNull();
    onboardingStore.reset();
  });

  it('is not picked up at the next launch: the switcher offers it again', () => {
    localStorage.removeItem(RESUME_KEY);
    onboardingStore.startCloudFromApp(SERVER, false, 'ws-1');
    onboardingStore.goTo('pickWorkspace');

    expect(localStorage.getItem(RESUME_KEY)).toBeNull();
    onboardingStore.reset();
  });
});
