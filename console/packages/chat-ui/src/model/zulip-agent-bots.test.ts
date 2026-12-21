import { describe, expect, it } from 'vitest';
import { agentBotsOwnerFrom, offersAgentBots } from './zulip-agent-bots';

/** Not a real key. */
const KEY = 'NotARealOwnerKey0123456789abcdef';

function zuliprc(site: string | null): string {
  return `[api]\nemail=grace@zulip.example.com\nkey=${KEY}\n${site === null ? '' : `site=${site}\n`}`;
}

describe('offersAgentBots', () => {
  it('is offered on Zulip alone', () => {
    expect(offersAgentBots('zulip')).toBe(true);
    for (const other of ['slack', 'mattermost', 'discord', 'teams', 'telegram']) {
      expect(offersAgentBots(other)).toBe(false);
    }
  });
});

describe('agentBotsOwnerFrom', () => {
  it("reads the account of a zuliprc for the connection's organization", () => {
    expect(
      agentBotsOwnerFrom(zuliprc('https://zulip.example.com'), 'https://zulip.example.com')
    ).toEqual({
      kind: 'read',
      account: { email: 'grace@zulip.example.com', apiKey: KEY },
    });
  });

  it('takes the same organization written another way', () => {
    expect(
      agentBotsOwnerFrom(zuliprc('zulip.example.com/api/'), 'https://zulip.example.com').kind
    ).toBe('read');
  });

  it('takes a zuliprc that names no site', () => {
    expect(agentBotsOwnerFrom(zuliprc(null), 'https://zulip.example.com').kind).toBe('read');
  });

  it('refuses one for another organization, naming both and never the key', () => {
    const read = agentBotsOwnerFrom(
      zuliprc('https://other.example.com'),
      'https://zulip.example.com'
    );
    expect(read).toEqual({
      kind: 'refused',
      reason:
        'This zuliprc is for https://other.example.com, but this connection is to https://zulip.example.com. Use the zuliprc of an account there.',
    });
    expect(JSON.stringify(read)).not.toContain(KEY);
  });

  it("refuses a text that isn't a zuliprc in a person's words", () => {
    expect(
      agentBotsOwnerFrom('email=grace@zulip.example.com', 'https://zulip.example.com')
    ).toEqual({
      kind: 'refused',
      reason: "This doesn't read as a zuliprc: line 1 is not a setting under a [section].",
    });
  });
});
