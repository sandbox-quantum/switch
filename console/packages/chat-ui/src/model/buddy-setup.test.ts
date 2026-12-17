import { describe, expect, it } from 'vitest';
import {
  buddySetupLines,
  buddySetupStages,
  buddySignInTurn,
  browserSignInAccount,
  providerChoices,
  sealedLoginNote,
} from './buddy-setup';
import { machineProviderOptions, type LoginKindOption } from './provider-catalogue';
import { registeredSupport } from './registered-provider-support.testing';

const OFFERED = [
  { id: 'claude', name: 'Claude Code' },
  { id: 'codex', name: 'Codex' },
  { id: 'cursor', name: 'Cursor' },
  { id: 'hermes', name: 'Hermes Agent' },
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
    support: registeredSupport,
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
      'hermes: Available once Switch Cloud has started (disabled)',
    ]);
  });

  it('says a sign-in the machine could not confirm is not confirmed, still to pick', () => {
    const list = choices(
      [
        { provider: 'claude', ready: false, problem: 'sign-in not confirmed' },
        { provider: 'codex', ready: false, problem: 'login not confirmed' },
      ],
      { settled: false, started: true }
    );
    expect(tags(list).slice(0, 2)).toEqual([
      'claude: Sign-in not confirmed',
      'codex: Sign-in not confirmed',
    ]);
  });

  it('says which are signed in there, and which the box does not run, once it reports', () => {
    const list = choices(
      [
        { provider: 'claude', ready: true, problem: null },
        { provider: 'codex', ready: false, problem: 'not signed in' },
        { provider: 'hermes', ready: false, problem: 'not installed' },
      ],
      { settled: false, started: true }
    );
    expect(tags(list)).toEqual([
      'claude: Signed in on Switch Cloud',
      'codex: Not signed in',
      'cursor: Not signed in',
      'hermes: Coming soon (disabled)',
    ]);
    expect(list[0]!.tone).toBe('ready');
  });

  it('checks one no cloud box installs once the box is up, and calls it coming soon once settled', () => {
    expect(tags(choices([], { settled: false, started: true })).at(-1)).toBe(
      'hermes: Checking Switch Cloud… (disabled)'
    );
    expect(tags(choices([], { settled: true, started: true })).at(-1)).toBe(
      'hermes: Coming soon (disabled)'
    );
  });

  it('says Kiro, kept off Switch Cloud, runs on your own computer, before and after the box reports', () => {
    const kiro = (settled: boolean, started: boolean) =>
      providerChoices({
        options: machineProviderOptions([{ id: 'kiro', name: 'Kiro' }], [], settled),
        deviceName: 'Switch Cloud',
        cloud: true,
        started,
        logins: () => ({ kinds: [], browserNote: null }),
        support: registeredSupport,
      });
    for (const [settled, started] of [
      [false, false],
      [false, true],
      [true, true],
    ] as const)
      expect(tags(kiro(settled, started))).toEqual(['kiro: Runs on your own computer (disabled)']);
  });

  it('says DeepSeek Harness, kept off Switch Cloud while it is a preview, runs on your own computer', () => {
    const dsh = providerChoices({
      options: machineProviderOptions(
        [{ id: 'deepseek-harness', name: 'DeepSeek Harness' }],
        [],
        true
      ),
      deviceName: 'Switch Cloud',
      cloud: true,
      started: true,
      logins: () => ({ kinds: [], browserNote: null }),
      support: registeredSupport,
    });
    expect(tags(dsh)).toEqual(['deepseek-harness: Runs on your own computer (disabled)']);
  });

  it('holds Antigravity’s Vertex AI login to global on a cloud box alone', () => {
    const antigravity = (cloud: boolean) =>
      providerChoices({
        options: machineProviderOptions([{ id: 'antigravity', name: 'Antigravity' }], [], true),
        deviceName: 'Switch Cloud',
        cloud,
        started: true,
        logins: () => ({ kinds: [{ value: 'vertex', label: 'Vertex AI' }], browserNote: null }),
        support: registeredSupport,
      })[0]!.vertexRegion;
    expect(antigravity(true)?.region).toBe('global');
    expect(antigravity(false)).toBeNull();
    expect(choices([], { settled: false, started: false })[0]!.vertexRegion).toBeNull();
  });

  it('cannot pick one with no login to give from here', () => {
    expect(tags(choices([], { settled: false, started: false, logins: [] }))[0]).toBe(
      'claude: Sign in to it on Switch Cloud itself (disabled)'
    );
  });
});

describe('what buddy says', () => {
  it('says where a pasted or picked login goes, in the app’s own words', () => {
    expect(sealedLoginNote('console', 'your cloud box')).toBe(
      'It is encrypted here, on this computer, for your cloud box alone: Switch only passes it on.'
    );
    expect(sealedLoginNote('dashboard', 'your device')).toBe(
      'It is encrypted here, in your browser, for your device alone: Switch only passes it on.'
    );
  });

  it('names the account a browser sign-in is with', () => {
    const account = (id: string, name: string) => browserSignInAccount(registeredSupport(id), name);
    expect(account('claude', 'Claude Code')).toBe('Claude');
    expect(account('codex', 'Codex')).toBe('ChatGPT');
    expect(account('opencode', 'OpenCode')).toBe('ChatGPT');
    expect(account('cursor', 'Cursor')).toBe('Cursor');
    expect(account('antigravity', 'Antigravity')).toBe('Google');
    expect(account('kiro', 'Kiro CLI')).toBe('AWS Builder ID');
    // One with no browser sign-in of its own is named as itself.
    expect(account('hermes', 'Hermes Agent')).toBe('Hermes Agent');
  });

  it('sets itself up out loud: the sign-in it needs, the wait, a long one, and done', () => {
    const base = {
      done: false,
      deviceName: 'Switch Cloud',
      providerName: 'Claude Code',
      account: 'Claude',
      signIn: null,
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
    expect(buddySetupLines({ ...base, signIn: 'starting' })[1]).toBe(
      'I need my own Claude Code sign-in. Getting it ready…'
    );
    expect(buddySetupLines({ ...base, signIn: 'sign-in' })[1]).toBe(
      'Your turn: sign in with your Claude account.'
    );
    expect(buddySetupLines({ ...base, account: 'ChatGPT', signIn: 'copy-code' })[1]).toBe(
      'Your turn: copy the code, then sign in with your ChatGPT account.'
    );
    // A long wait on the person's own sign-in is not a slow setup.
    expect(buddySetupLines({ ...base, signIn: 'copy-code', takingLong: true })).toHaveLength(2);
    expect(buddySetupLines({ ...base, signIn: 'starting', takingLong: true })[2]).toBe(
      'Still on it: the first setup can take a few minutes.'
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

  it('says the sign-in is the person’s turn while its page waits on them', () => {
    expect(
      buddySetupStages({
        deviceLabel: 'Getting Switch Cloud ready',
        providerName: 'Codex',
        stage: 1,
        yourTurn: true,
      })[1]
    ).toEqual({ label: 'Sign in to Codex', state: 'yours' });
    // Past signing in, it is Switch's turn again.
    expect(
      buddySetupStages({
        deviceLabel: 'Getting Switch Cloud ready',
        providerName: 'Codex',
        stage: 2,
        yourTurn: true,
      })[1]
    ).toEqual({ label: 'Connecting Codex', state: 'done' });
  });

  it('reads whose turn a browser sign-in is from its state', () => {
    expect(buddySignInTurn(null)).toBeNull();
    expect(buddySignInTurn({ state: 'starting' })).toBe('starting');
    expect(
      buddySignInTurn({ state: 'open', url: 'https://x', userCode: 'AB-12', needsCode: false })
    ).toBe('copy-code');
    expect(
      buddySignInTurn({ state: 'open', url: 'https://x', userCode: null, needsCode: true })
    ).toBe('sign-in');
    expect(buddySignInTurn({ state: 'succeeded' })).toBeNull();
  });
});
