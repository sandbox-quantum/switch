import { describe, expect, it } from 'vitest';
import type { BridgeConfigField } from '../contracts/switch-servers';
import { offersTokenReplacement, tokenFields } from './replace-token';

function field(key: string, secret: boolean, required: boolean): BridgeConfigField {
  return { key, label: key, description: null, required, secret, kind: 'string', default: null };
}

describe('tokenFields', () => {
  it('asks for every secret field again, as required, where the schema leaves it optional', () => {
    expect(
      tokenFields('slack', [
        field('bot_token', true, true),
        field('app_token', true, false),
        field('workspace_id', false, true),
      ]).map((f) => [f.key, f.required])
    ).toEqual([
      ['bot_token', true],
      ['app_token', true],
    ]);
  });

  it("leaves out Zulip's agent bots owner key, which is not the connection's token", () => {
    expect(
      tokenFields('zulip', [
        field('server_url', false, true),
        field('bot_email', false, true),
        field('api_key', true, true),
        field('owner_email', false, false),
        field('owner_api_key', true, false),
      ]).map((f) => f.key)
    ).toEqual(['api_key']);
  });
});

describe('offersTokenReplacement', () => {
  const ownBot = { teamPlacementSupported: false, channelIdsRefused: null };
  const fields = [field('bot_token', true, true)];

  it('offers it on a connection to the workspace’s own bot once the server says nothing is installed', () => {
    expect(offersTokenReplacement(ownBot, fields, 'not-installed')).toBe(true);
  });

  it('does not while the install is not known, or Switch’s app is installed', () => {
    expect(offersTokenReplacement(ownBot, fields, undefined)).toBe(false);
    expect(offersTokenReplacement(ownBot, fields, 'unknown')).toBe(false);
    expect(offersTokenReplacement(ownBot, fields, 'installed')).toBe(false);
  });

  it('does not on Switch’s own Teams or Telegram app, or a platform with no token', () => {
    expect(
      offersTokenReplacement({ ...ownBot, teamPlacementSupported: true }, fields, 'not-installed')
    ).toBe(false);
    expect(
      offersTokenReplacement(
        { ...ownBot, channelIdsRefused: 'Chats join with a code.' },
        fields,
        'not-installed'
      )
    ).toBe(false);
    expect(offersTokenReplacement(ownBot, [], 'not-installed')).toBe(false);
  });
});
