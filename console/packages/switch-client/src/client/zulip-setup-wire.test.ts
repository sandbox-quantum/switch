import { describe, expect, it } from 'vitest';
import {
  zulipAgentBotsBody,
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

  it('checks a bot by its address, email and key, and nothing else without an owner', () => {
    expect(
      zulipBotBody({
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: 'not-a-real-key',
        owner: null,
      })
    ).toEqual({
      server_url: 'https://zulip.example.com',
      bot_email: 'switch-bot@zulip.example.com',
      api_key: 'not-a-real-key',
    });
  });

  it('checks the agent bots owner with the bot, where one is given', () => {
    expect(
      zulipBotBody({
        serverUrl: 'https://zulip.example.com',
        botEmail: 'switch-bot@zulip.example.com',
        apiKey: 'not-a-real-key',
        owner: { email: 'ada@zulip.example.com', apiKey: 'not-a-real-owner-key' },
      })
    ).toEqual({
      server_url: 'https://zulip.example.com',
      bot_email: 'switch-bot@zulip.example.com',
      api_key: 'not-a-real-key',
      owner_email: 'ada@zulip.example.com',
      owner_api_key: 'not-a-real-owner-key',
    });
  });

  it("names an existing connection's agent bots owner by email and key together", () => {
    expect(
      zulipAgentBotsBody({ email: 'ada@zulip.example.com', apiKey: 'not-a-real-owner-key' })
    ).toEqual({
      connection_config: {
        owner_email: 'ada@zulip.example.com',
        owner_api_key: 'not-a-real-owner-key',
      },
    });
  });

  it('re-keys the same owner with the new key, which the server needs to keep the account', () => {
    expect(
      zulipAgentBotsBody({ email: 'ada@zulip.example.com', apiKey: 'not-a-real-new-key' })
    ).toEqual({
      connection_config: {
        owner_email: 'ada@zulip.example.com',
        owner_api_key: 'not-a-real-new-key',
      },
    });
  });

  it('turns agent bots off by clearing both, never one without the other', () => {
    expect(zulipAgentBotsBody(null)).toEqual({
      connection_config: { owner_email: null, owner_api_key: null },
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
        agent_bots_owner_name: 'Grace Hopper',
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
      agentBotsOwnerName: 'Grace Hopper',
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
        agent_bots_owner_name: null,
        turn_mode: 'polls',
      })
    ).toThrow();
  });
});
