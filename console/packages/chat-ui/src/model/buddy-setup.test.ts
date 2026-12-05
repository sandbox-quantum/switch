import { describe, expect, it } from 'vitest';
import {
  buddySetupLines,
  buddySetupStages,
  heldLoginNote,
  providerChoiceLead,
  providerChoices,
} from './buddy-setup';
import { machineProviderOptions, type LoginKindOption } from './provider-catalogue';

const OFFERED = [
  { id: 'claude', name: 'Claude Code' },
  { id: 'codex', name: 'Codex' },
  { id: 'cursor', name: 'Cursor' },
  { id: 'pi', name: 'Pi' },
];
const BROWSER: LoginKindOption = { value: 'browser', label: 'Sign in with browser' };

function choices(
  reported: { provider: string; ready: boolean; problem: string | null }[],
  options: { settled: boolean; started: boolean; logins?: LoginKindOption[] }
) {
  return providerChoices({
    options: machineProviderOptions(OFFERED, reported, options.settled),
    deviceName: 'Switch Cloud',
    cloud: true,
    started: options.started,
    logins: () => ({ kinds: options.logins ?? [BROWSER], browserNote: null }),
  });
}

function tags(list: ReturnType<typeof choices>) {
  return list.map(({ id, tag, disabled }) => `${id}: ${tag}${disabled ? ' (disabled)' : ''}`);
}

describe('the providers to pick for switch-buddy on a cloud box', () => {
  it('can be picked before the box has started, where every cloud box installs them', () => {
    expect(tags(choices([], { settled: false, started: false }))).toEqual([
      'claude: Not signed in',
      'codex: Not signed in',
      'cursor: Not signed in',
      'pi: Available once Switch Cloud has started (disabled)',
    ]);
  });

  it('says which are signed in there, and which the box does not run, once it reports', () => {
    const list = choices(
      [
        { provider: 'claude', ready: true, problem: null },
        { provider: 'codex', ready: false, problem: 'not signed in' },
        { provider: 'pi', ready: false, problem: 'not installed' },
      ],
      { settled: false, started: true }
    );
    expect(tags(list)).toEqual([
      'claude: Signed in on Switch Cloud',
      'codex: Not signed in',
      'cursor: Not signed in',
      'pi: Coming soon (disabled)',
    ]);
    expect(list[0]!.tone).toBe('ready');
  });

  it('checks one no cloud box installs once the box is up, and calls it coming soon once settled', () => {
    expect(tags(choices([], { settled: false, started: true })).at(-1)).toBe(
      'pi: Checking Switch Cloud… (disabled)'
    );
    expect(tags(choices([], { settled: true, started: true })).at(-1)).toBe(
      'pi: Coming soon (disabled)'
    );
  });

  it('cannot pick one with no login to give from here', () => {
    expect(tags(choices([], { settled: false, started: false, logins: [] }))[0]).toBe(
      'claude: Sign in to it on Switch Cloud itself (disabled)'
    );
  });
});

describe('what buddy says', () => {
  it('asks for a login on a cloud box, and only picks on a machine of the person’s own', () => {
    expect(providerChoiceLead(true, 'cloud box')).toBe(
      'Your cloud box starts with no AI logins. Pick one and sign in to it:'
    );
    expect(providerChoiceLead(true, 'Switch Cloud')).toBe(
      'Your Switch Cloud starts with no AI logins. Pick one and sign in to it:'
    );
    expect(providerChoiceLead(false, 'studio')).toBe('Pick an AI provider to power switch-buddy:');
  });

  it('says where a login goes, in the app’s own words', () => {
    expect(heldLoginNote('sealed', 'console', 'your cloud box')).toBe(
      'It is encrypted here, on this computer, for your cloud box alone: Switch only passes it on.'
    );
    expect(heldLoginNote('sealed', 'dashboard', 'your device')).toBe(
      'It is encrypted here, in your browser, for your device alone: Switch only passes it on.'
    );
    expect(heldLoginNote('browser', 'dashboard', 'your device')).toBe(
      'Your device runs the sign-in once it is up; this page shows you where to sign in.'
    );
  });

  it('sets itself up out loud: the sign-in it needs, the wait, a long one, and done', () => {
    const base = {
      done: false,
      deviceName: 'Switch Cloud',
      providerName: 'Claude Code',
      signingIn: false,
      waitingToStart: false,
      takingLong: false,
    };
    expect(buddySetupLines(base)).toEqual([
      'Great choice! I’m setting myself up on Switch Cloud with Claude Code.',
    ]);
    expect(buddySetupLines({ ...base, waitingToStart: true, takingLong: true })).toEqual([
      'Great choice! I’m setting myself up on Switch Cloud with Claude Code.',
      'Waiting for Switch Cloud to start… I’ll open the sign-in here once it’s up.',
      'Still on it: the first setup can take a few minutes.',
    ]);
    expect(buddySetupLines({ ...base, signingIn: true })[1]).toBe(
      'I need my own Claude Code sign-in. Open the page and sign in for me:'
    );
    expect(buddySetupLines({ ...base, done: true })).toEqual([
      'Everything is set up, let’s start!',
    ]);
  });

  it('ticks the stages up to where setting up is', () => {
    expect(
      buddySetupStages({
        deviceLabel: 'Getting Switch Cloud ready',
        providerName: 'Codex',
        stage: 1,
      })
    ).toEqual([
      { label: 'Getting Switch Cloud ready', state: 'done' },
      { label: 'Connecting Codex', state: 'current' },
      { label: 'Finalizing your buddy', state: 'next' },
    ]);
  });
});
