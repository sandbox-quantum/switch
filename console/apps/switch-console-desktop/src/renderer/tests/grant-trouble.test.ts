import { describe, expect, it } from 'vitest';
import {
  accountChangedIntro,
  fixLabel,
  fixNotice,
  grantTrouble,
  missingReasonLine,
  replacedAppNotice,
} from '@renderer/features/connectors/grant-trouble';

const reach = (state: 'ok' | 'partial' | 'no_access', missing: number[]) => ({
  state,
  checked_at: '2026-12-01T09:00:00Z',
  repositories: [70, 71, 72, 73].map((id) => ({
    id,
    name: `example-org/repo-${id}`,
    state: missing.includes(id) ? ('missing' as const) : ('ok' as const),
    reason: missing.includes(id) ? 'not_in_installation' : null,
    fix_url: null,
  })),
});
const agent = (over: Record<string, unknown> = {}) => ({
  granted: true,
  account_changed: false,
  grant: {
    access: 'write' as const,
    resources: { installation_id: 7, repository_ids: [70, 71, 72, 73] },
    reach: reach('ok', []),
  },
  ...over,
});
const github = {
  name: 'GitHub',
  slug: 'github',
  pass_through: false,
  status: 'connected' as const,
};

describe('grantTrouble', () => {
  it('says nothing of a grant that reaches everything it chose', () => {
    expect(grantTrouble(agent(), github)).toBeNull();
  });

  it('counts what a GitHub grant still reaches, and offers to fix it', () => {
    const short = agent({ grant: { ...agent().grant, reach: reach('partial', [72]) } });
    expect(grantTrouble(short, github)).toEqual({
      text: 'Partial access · 3 of 4 repositories',
      tone: 'warning',
      fixable: true,
    });
    const none = agent({
      grant: { ...agent().grant, reach: reach('no_access', [70, 71, 72, 73]) },
    });
    expect(grantTrouble(none, github)?.text).toBe('No access');
  });

  it('says a grant made as another account gives no access', () => {
    expect(grantTrouble(agent({ account_changed: true }), github)).toEqual({
      text: 'No access · granted as another GitHub account',
      tone: 'warning',
      fixable: true,
    });
  });

  it('pauses App grants while GitHub is on a token, with nothing to fix on the card', () => {
    expect(grantTrouble(agent(), { ...github, pass_through: true })).toEqual({
      text: 'Paused while GitHub is on a token',
      tone: 'paused',
      fixable: false,
    });
  });

  it('leaves the card alone while the sign-in itself needs mending', () => {
    const short = agent({ grant: { ...agent().grant, reach: reach('partial', [72]) } });
    expect(grantTrouble(short, { ...github, status: 'needs_reauthorization' })).toBeNull();
  });

  it('says nothing of another connector whose grant reaches no repositories', () => {
    const linear = {
      name: 'Linear',
      slug: 'linear',
      pass_through: true,
      status: 'connected' as const,
    };
    expect(grantTrouble(agent({ grant: { access: 'write', resources: {} } }), linear)).toBeNull();
  });
});

describe('the notices', () => {
  it('names one agent, and counts several', () => {
    expect(fixNotice('GitHub', [])).toBeNull();
    expect(fixNotice('GitHub', ['builder'])).toBe(
      "builder can't reach everything it was granted on GitHub."
    );
    expect(fixNotice('GitHub', ['builder', 'planner'])).toBe(
      "2 of your agents can't reach everything they were granted on GitHub."
    );
  });

  it('says whose GitHub App was replaced, and what reconnecting restores', () => {
    const replaced = {
      slug: 'github',
      status: 'needs_reauthorization' as const,
      reconnect_code: 'client_replaced',
      app_source: 'organization' as const,
    };
    expect(replacedAppNotice(replaced, 2)).toEqual({
      title: 'Your organization changed its GitHub App',
      description:
        'Reconnect to restore access for 2 agents. Their repositories stay as they were.',
    });
    expect(replacedAppNotice({ ...replaced, app_source: 'server' }, 0)?.description).toBe(
      'Reconnect to keep using GitHub.'
    );
    expect(replacedAppNotice({ ...replaced, status: 'connected' }, 2)).toBeNull();
  });
});

describe('fixing a repository', () => {
  it('says why it is missing, and where on GitHub it is fixed', () => {
    expect(missingReasonLine({ name: 'partner-co/sdk', reason: 'app_not_installed' })).toBe(
      "The App isn't installed on partner-co."
    );
    expect(fixLabel('app_not_installed')).toBe('Install on GitHub');
    expect(fixLabel('unreachable')).toBeNull();
  });

  it('says which account a grant made as another one is short of', () => {
    expect(accountChangedIntro('builder', 'GitHub', 'ada-gh')).toBe(
      "builder was granted as another GitHub account. You're connected as ada-gh now, so it has no access."
    );
  });
});
