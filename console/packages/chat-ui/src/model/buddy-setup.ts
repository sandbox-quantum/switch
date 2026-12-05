import type { SetupStageState } from '../components/setup-checklist';
import type { LoginKindOption, MachineProviderOption } from './provider-catalogue';

/**
 * Setting switch-buddy up on a machine the person does not sit at (their
 * cloud box), as the web dashboard's Get started tells it: buddy asks for an
 * AI provider, the person picks one and gives buddy its login, Switch holds
 * the login while the machine starts, hands it over, and makes buddy there.
 * The copy and the decisions both apps draw from; each app does the asking.
 */

/** buddy's line asking for a provider, last before the providers. */
export const BUDDY_PROVIDER_ASK = 'To start things off, let’s set up an AI provider for me!';

/** What every Switch Cloud box installs, so these can be picked before it has reported its own. */
export const CLOUD_BOX_PROVIDERS: readonly string[] = [
  'claude',
  'codex',
  'opencode',
  'cursor',
  'antigravity',
];

/** How long setting up runs before buddy says a long one is expected. */
export const LONG_SETUP_MS = 30_000;
/** How long buddy's "Everything is set up" stays before its chat opens. */
export const READY_SHOWN_MS = 1400;

/**
 * The line over the providers. A cloud box starts with none signed in; `box`
 * is what it is called after "Your": "Switch Cloud" on Switch Cloud, "cloud
 * box" on a self-hosted server.
 */
export function providerChoiceLead(cloud: boolean, box: string): string {
  return cloud
    ? `Your ${box} starts with no AI logins. Pick one and sign in to it:`
    : 'Pick an AI provider to power switch-buddy:';
}

/** Said to someone who has a cloud box in another workspace already: each signs in on its own. */
export const BOX_ELSEWHERE_LINE =
  'Each workspace has its own cloud box, so sign in to your AI provider once here.';

/**
 * What the login form says becomes of what is given, by the way it is given:
 * a browser sign-in runs on the machine (`device`, such as "your device")
 * once it is up, and anything pasted or picked is sealed where the app runs
 * (`app`: in the browser on the web, on this computer in Console).
 */
export function heldLoginNote(
  kind: 'browser' | 'sealed',
  app: 'dashboard' | 'console',
  device: string
): string {
  const Device = device.charAt(0).toUpperCase() + device.slice(1);
  if (kind === 'browser')
    return `${Device} runs the sign-in once it is up; this ${app === 'dashboard' ? 'page' : 'window'} shows you where to sign in.`;
  return `It is encrypted here, ${app === 'dashboard' ? 'in your browser' : 'on this computer'}, for ${device} alone: Switch only passes it on.`;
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
};

/**
 * Every provider offered, as a card saying where it stands on the machine
 * (`deviceName`): signed in, ready for a login given here, or why it cannot
 * be picked. Until a cloud box has checked a provider it can be picked if
 * every cloud box installs it; otherwise it waits for the machine to start
 * (`started`) and then for its check. One a cloud box does not run is coming
 * soon there.
 */
export function providerChoices(input: {
  /** Each provider offered, as the machine last reported it (`machineProviderOptions`). */
  options: readonly MachineProviderOption<string>[];
  deviceName: string;
  cloud: boolean;
  started: boolean;
  logins: (provider: string) => { kinds: LoginKindOption[]; browserNote: string | null };
}): ProviderChoice[] {
  const { deviceName, cloud, started } = input;
  return input.options.map(({ id, name, ready, problem }) => {
    const { kinds: logins, browserNote } = input.logins(id);
    const card = { id, name, logins, browserNote };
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
    if (problem === 'not checked yet' && !(cloud && CLOUD_BOX_PROVIDERS.includes(id)))
      return started
        ? ({ ...card, tag: `Checking ${deviceName}…`, tone: 'checking', disabled: true } as const)
        : ({
            ...card,
            tag: `Available once ${deviceName} has started`,
            tone: 'plain',
            disabled: true,
          } as const);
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
}): { label: string; state: SetupStageState }[] {
  const stateOf = (index: number): SetupStageState =>
    index < input.stage ? 'done' : index === input.stage ? 'current' : 'next';
  return [
    { label: input.deviceLabel, state: stateOf(0) },
    { label: `Connecting ${input.providerName}`, state: stateOf(1) },
    { label: 'Finalizing your buddy', state: stateOf(2) },
  ];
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
  /** A browser sign-in for buddy's provider is open on the machine. */
  signingIn: boolean;
  /** A browser sign-in waits for the machine to start. */
  waitingToStart: boolean;
  takingLong: boolean;
}): string[] {
  const { deviceName, providerName } = input;
  if (input.done) return ['Everything is set up, let’s start!'];
  return [
    `Great choice! I’m setting myself up on ${deviceName} with ${providerName}.`,
    ...(input.signingIn
      ? [`I need my own ${providerName} sign-in. Open the page and sign in for me:`]
      : []),
    ...(input.waitingToStart
      ? [`Waiting for ${deviceName} to start… I’ll open the sign-in here once it’s up.`]
      : []),
    ...(input.takingLong ? ['Still on it: the first setup can take a few minutes.'] : []),
  ];
}

/** Said when buddy was to use a sign-in the machine had, and it no longer has it. */
export function noLongerSignedIn(providerName: string, deviceName: string): string {
  return `${providerName} is no longer signed in on ${deviceName}. Sign in again.`;
}
