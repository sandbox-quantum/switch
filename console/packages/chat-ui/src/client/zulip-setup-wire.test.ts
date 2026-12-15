import { describe, expect, it } from 'vitest';
import {
  zulipBotBody,
  zulipBotCheckedFromJson,
  zulipServerBody,
  zulipServerInfoFromJson,
} from './zulip-setup-wire';

const SERVER = {
  realm_url: 'https://zulip.example.com',
  realm_name: 'Example',
  zulip_version: '11.2',
  feature_level: 400,
  supported: true,
};

describe('the Zulip setup wire', () => {
  it('asks about an organization by its address', () => {
    expect(zulipServerBody('https://zulip.example.com')).toEqual({
      server_url: 'https://zulip.example.com',
    });
  });

  it('checks a bot by its address, email and key', () => {
    expect(
      zulipBotBody({
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: 'not-a-real-key',
      })
    ).toEqual({
      server_url: 'https://zulip.example.com',
      bot_email: 'switch-bot@zulip.example.com',
      api_key: 'not-a-real-key',
    });
  });

  it('reads what a server says about its organization', () => {
    expect(zulipServerInfoFromJson(SERVER)).toEqual({
      realmUrl: 'https://zulip.example.com',
      realmName: 'Example',
      zulipVersion: '11.2',
      featureLevel: 400,
      supported: true,
    });
  });

  it('reads a bot that checked out, with the turn mode it gets', () => {
    expect(
      zulipBotCheckedFromJson({
        ...SERVER,
        bot_full_name: 'Switch',
        bot_email: 'switch-bot@zulip.example.com',
        owner_name: 'Ada Lovelace',
        turn_mode: 'reactions',
      })
    ).toEqual({
      realmUrl: 'https://zulip.example.com',
      realmName: 'Example',
      zulipVersion: '11.2',
      featureLevel: 400,
      supported: true,
      botFullName: 'Switch',
      botEmail: 'switch-bot@zulip.example.com',
      ownerName: 'Ada Lovelace',
      turnMode: 'reactions',
    });
  });

  it('throws on a turn mode it does not know, rather than guessing', () => {
    expect(() =>
      zulipBotCheckedFromJson({
        ...SERVER,
        bot_full_name: 'Switch',
        bot_email: 'switch-bot@zulip.example.com',
        owner_name: null,
        turn_mode: 'polls',
      })
    ).toThrow();
  });
});
