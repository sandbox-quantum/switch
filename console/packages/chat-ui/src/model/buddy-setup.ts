import type { SetupStageState } from '../components/setup-checklist';
import type { BrowserSignInState } from '../contracts/machine-logins';
import type { ModelKeySupport } from './model-key-login';
import {
  fixedVertexRegion,
  type LoginKindOption,
  keptOffCloud,
  type MachineProviderOption,
  modelKeyOn,
  type ProviderSupport,
} from './provider-catalogue';

/**
 * Setting switch-buddy up on a machine the person does not sit at (their
 * cloud box), as the web dashboard's Get started tells it: buddy asks for an
 * AI provider, the person picks one and gives buddy its login, Switch holds
 * the login while the machine starts, hands it over, and makes buddy there.
 * The copy and the decisions both apps draw from; each app does the asking.
 */

/** buddy's line asking for a provider, last before the providers. */
export const BUDDY_PROVIDER_ASK = 'To start things off, let’s set up an AI provider for me!';

/** How long setting up runs before buddy says a long one is expected. */
export const LONG_SETUP_MS = 30_000;
/** How long buddy's "Everything is set up" stays before its chat opens. */
export const READY_SHOWN_MS = 1400;

/** Said to someone who has a cloud box in another workspace already: each signs in on its own. */
export const BOX_ELSEWHERE_LINE =
  'Each workspace has its own cloud box, so sign in to your AI provider once here.';

/**
 * What the login form says becomes of a login pasted or picked: it is sealed
 * where the app runs (`app`: in the browser on the web, on this computer in
 * Console) for the machine (`device`, such as "your device") alone. A browser
 * sign-in runs on the machine and is not sealed here, so it says nothing.
 */
export function sealedLoginNote(app: 'dashboard' | 'console', device: string): string {
  return `It is encrypted here, ${app === 'dashboard' ? 'in your browser' : 'on this computer'}, for ${device} alone: Switch only passes it on.`;
}

/** The account a browser sign-in for `provider` (called `name`) is with, as its form names it. */
export function browserSignInAccount(provider: ProviderSupport, name: string): string {
  return provider.browserSignIn?.account ?? name;
}

/** A provider as a card to pick: what its tag says, and whether it can be picked and given a login. */
export type ProviderChoice = {
  id: string;
  name: string;
  tag: string;
  tone: 'ready' | 'checking' | 'plain';
  disabled: boolean;
  /** The logins it can be given from here, the first picked at first. */
  logins: LoginKindOption[];
  /** Why a browser sign-in is not among `logins` where an update to the machine would add it; else null. */
  browserNote: string | null;
  /** Whose account its browser sign-in is with (`browserSignInAccount`). */
  account: string;
  /** How it takes a model provider key on the machine (`modelKeyOn`), where `logins` offers one; else null. */
  modelKey: ModelKeySupport | null;
  /** The one region its Vertex AI login may name on the machine, and why (`fixedVertexRegion`); else null. */
  vertexRegion: { region: string; why: string } | null;
};

/**
 * Every provider offered, as a card saying where it stands on the machine
 * (`deviceName`): signed in, ready for a login given here, or why it cannot
 * be picked. Until a cloud box has checked a provider it can be picked if
 * every cloud box installs it; otherwise it waits for the machine to start
 * (`started`) and then for its check. One no cloud box runs is left out on
 * Switch Cloud, and one a box lacks is coming soon there. What each can do
 * comes from `support`.
 */
export function providerChoices(input: {
  /** Each provider offered, as the machine last reported it (`machineProviderOptions`). */
  options: readonly MachineProviderOption<string>[];
  deviceName: string;
  cloud: boolean;
  started: boolean;
  logins: (provider: string) => { kinds: LoginKindOption[]; browserNote: string | null };
  support: (provider: string) => ProviderSupport;
}): ProviderChoice[] {
  const { deviceName, cloud, started } = input;
  // Switch Cloud leaves out the providers no cloud box runs: a card for one could never be picked.
  const offered = cloud
    ? input.options.filter((option) => option.ready || !keptOffCloud(input.support(option.id)))
    : input.options;
  return offered.map(({ id, name, ready, problem }) => {
    const { kinds: logins, browserNote } = input.logins(id);
    const support = input.support(id);
    const card = {
      id,
      name,
      logins,
      browserNote,
      account: browserSignInAccount(support, name),
      modelKey: modelKeyOn(support, cloud),
      vertexRegion: fixedVertexRegion(id, cloud),
    };
    if (ready)
      return {
        ...card,
        tag: `Signed in on ${deviceName}`,
        tone: 'ready',
        disabled: false,
      } as const;
    if (cloud && (problem === 'not installed' || problem === 'not available'))
      return { ...card, tag: 'Coming soon', tone: 'plain', disabled: true } as const;
    if (problem === 'not installed')
      return {
        ...card,
        tag: `Not installed on ${deviceName}`,
        tone: 'plain',
        disabled: true,
      } as const;
    if (problem === 'not available')
      return {
        ...card,
        tag: `Not available on ${deviceName}`,
        tone: 'plain',
        disabled: true,
      } as const;
    // Every cloud box installs the providers a box runs, so those can be picked before it reports.
    if (problem === 'not checked yet' && !(cloud && support.cloud !== null))
      return started
        ? ({ ...card, tag: `Checking ${deviceName}…`, tone: 'checking', disabled: true } as const)
        : ({
            ...card,
            tag: `Available once ${deviceName} has started`,
            tone: 'plain',
            disabled: true,
          } as const);
    // A login kept where the machine's check can't read it (an OS keychain).
    if (problem === 'sign-in not confirmed' || problem === 'login not confirmed')
      return { ...card, tag: 'Sign-in not confirmed', tone: 'plain', disabled: false } as const;
    if (logins.length === 0)
      return {
        ...card,
        tag: browserNote ?? `Sign in to it on ${deviceName} itself`,
        tone: 'plain',
        disabled: true,
      } as const;
    return { ...card, tag: 'Not signed in', tone: 'plain', disabled: false } as const;
  });
}

/** How far setting up is: the machine getting ready, the provider signing in, buddy being made. */
export type BuddySetupStage = 0 | 1 | 2;

/** The setup's stages as a checklist, ticked up to `stage`. */
export function buddySetupStages(input: {
  /** The first stage's words, such as "Getting Switch Cloud ready". */
  deviceLabel: string;
  providerName: string;
  stage: BuddySetupStage;
  /** The provider's sign-in page is open and waits on the person, not on Switch. */
  yourTurn?: boolean;
}): { label: string; state: SetupStageState }[] {
  const stateOf = (index: number): SetupStageState =>
    index < input.stage ? 'done' : index === input.stage ? 'current' : 'next';
  const yours = input.yourTurn === true && input.stage === 1;
  return [
    { label: input.deviceLabel, state: stateOf(0) },
    yours
      ? { label: `Sign in to ${input.providerName}`, state: 'yours' }
      : { label: `Connecting ${input.providerName}`, state: stateOf(1) },
    { label: 'Finalizing your buddy', state: stateOf(2) },
  ];
}

/**
 * Where a browser sign-in for buddy's provider stands, as buddy talks about
 * it: the machine is still opening it (`starting`); its page waits on the
 * person, with a code to copy there first (`copy-code`) or without
 * (`sign-in`); or there is nothing to say (none running, or it ended).
 */
export type BuddySignInTurn = 'starting' | 'copy-code' | 'sign-in' | null;

/** The turn a browser sign-in's state gives buddy to talk about (`BuddySignInTurn`). */
export function buddySignInTurn(state: BrowserSignInState | null): BuddySignInTurn {
  if (state === null) return null;
  if (state.state === 'starting') return 'starting';
  if (state.state === 'open') return state.userCode ? 'copy-code' : 'sign-in';
  return null;
}

/**
 * What buddy says while it sets itself up: where and with what, then (as
 * each applies) that it needs the person to sign in for it, that it waits
 * for the machine before it can open that sign-in, and that a long setup is
 * expected; once made, that everything is set up.
 */
export function buddySetupLines(input: {
  done: boolean;
  deviceName: string;
  providerName: string;
  /** Whose account the sign-in is with (`browserSignInAccount`), such as "ChatGPT". */
  account: string;
  /** Where a browser sign-in for buddy's provider stands (`buddySignInTurn`). */
  signIn: BuddySignInTurn;
  /** A browser sign-in waits for the machine to start. */
  waitingToStart: boolean;
  takingLong: boolean;
}): string[] {
  const { deviceName, providerName, account } = input;
  if (input.done) return ['Everything is set up, let’s start!'];
  const signIn = {
    starting: `I need my own ${providerName} sign-in. Getting it ready…`,
    'copy-code': `Your turn: copy the code, then sign in with your ${account} account.`,
    'sign-in': `Your turn: sign in with your ${account} account.`,
  };
  return [
    `Great choice! I’m setting myself up on ${deviceName} with ${providerName}.`,
    ...(input.signIn ? [signIn[input.signIn]] : []),
    ...(input.waitingToStart
      ? [`Waiting for ${deviceName} to start… I’ll open the sign-in here once it’s up.`]
      : []),
    // Not while it waits on the person: it is their sign-in that takes the time then.
    ...(input.takingLong && input.signIn !== 'copy-code' && input.signIn !== 'sign-in'
      ? ['Still on it: the first setup can take a few minutes.']
      : []),
  ];
}

/** Said when buddy was to use a sign-in the machine had, and it no longer has it. */
export function noLongerSignedIn(providerName: string, deviceName: string): string {
  return `${providerName} is no longer signed in on ${deviceName}. Sign in again.`;
}
