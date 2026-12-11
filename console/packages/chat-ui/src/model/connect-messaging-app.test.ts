import { describe, expect, it } from 'vitest';
import type { BridgeConfigField } from '../contracts/switch-servers';
import {
  bridgeConfigFields,
  connectFormFields,
  connectionConfigFor,
  fieldDefaults,
  isMissingRequired,
  missingFieldsMessage,
  needsPublicAddress,
  publicAddressMissing,
} from './connect-messaging-app';

function field(key: string, label: string, required: boolean): BridgeConfigField {
  return { key, label, description: null, required, secret: false, kind: 'string', default: null };
}

// What a server that predates the fix sends: the token optional, since the
// model also serves shared bridges that carry none.
const discordFields = [field('bot_token', 'Bot Token', false), field('guild_id', 'Guild Id', true)];

describe('the connect form fields', () => {
  it('asks for a Discord bot token as required, whatever the schema says', () => {
    const fields = connectFormFields('discord', discordFields, []);

    expect(fields.find((f) => f.key === 'bot_token')?.required).toBe(true);
  });

  it('leaves another platform’s optional fields optional', () => {
    const fields = connectFormFields('mattermost', [field('team', 'Team', false)], []);

    expect(fields[0]?.required).toBe(false);
  });

  it('marks what a setup guide adds as required too', () => {
    const fields = connectFormFields(
      'slack',
      [field('app_token', 'App Token', false)],
      ['app_token']
    );

    expect(fields[0]?.required).toBe(true);
  });

  it('names the blank Discord bot token as what is still needed', () => {
    const fields = connectFormFields('discord', discordFields, []);

    expect(missingFieldsMessage(fields, { guild_id: '123', bot_token: '  ' })).toBe(
      'Bot token is required to connect.'
    );
    expect(missingFieldsMessage(fields, {})).toBe('Bot token, Server ID are required to connect.');
    expect(missingFieldsMessage(fields, { guild_id: '123', bot_token: 'tok' })).toBeNull();
  });

  it('counts a boolean answer as given, false included', () => {
    const toggle: BridgeConfigField = { ...field('flag', 'Flag', true), kind: 'boolean' };

    expect(isMissingRequired(toggle, { flag: false })).toBe(false);
  });
});

describe('the connect form labels', () => {
  it('names Discord, Telegram and Teams fields in plain words', () => {
    const labels = (platform: string, keys: string[]) =>
      connectFormFields(
        platform,
        keys.map((key) => field(key, key, true)),
        []
      ).map((f) => f.label);

    expect(labels('discord', ['bot_token', 'guild_id'])).toEqual(['Bot token', 'Server ID']);
    expect(labels('telegram', ['bot_token', 'bot_username'])).toEqual([
      'Bot token',
      'Bot username',
    ]);
    expect(
      labels('teams', ['app_id', 'app_password', 'tenant_id', 'team_id', 'public_base_url'])
    ).toEqual([
      'App ID',
      'App password (client secret)',
      'Directory (tenant) ID',
      'Team ID',
      'Public HTTPS address',
    ]);
  });

  it('names the Google Chat fields in plain words', () => {
    const keys = [
      'service_account_json',
      'project_id',
      'subscription_id',
      'topic_id',
      'user_client_id',
      'user_client_secret',
      'user_refresh_token',
      'slash_command_map',
    ];
    // The server's labels are the keys title-cased: "Service Account Json", "Project Id".
    const fields = connectFormFields(
      'google_chat',
      keys.map((key) => field(key, key, true)),
      []
    );

    expect(fields.map((f) => f.label)).toEqual([
      'Service account key (JSON)',
      'Google Cloud project ID',
      'Pub/Sub subscription',
      'Pub/Sub topic',
      'OAuth client ID',
      'OAuth client secret',
      'OAuth refresh token',
      'Slash command map',
    ]);
  });

  it('keeps the server’s label for a field it has no words for', () => {
    expect(connectFormFields('discord', [field('new_knob', 'New Knob', false)], [])[0]?.label).toBe(
      'New Knob'
    );
  });
});

describe('what the form posts', () => {
  it('starts each field at the schema default and posts only declared fields, trimmed', () => {
    const fields = bridgeConfigFields({
      properties: {
        bot_token: { title: 'Bot Token' },
        greet: { anyOf: [{ type: 'boolean' }, { type: 'null' }], default: true },
        team: { type: 'string', default: 'core' },
      },
      required: ['bot_token'],
    });

    expect(fields.map((f) => [f.key, f.kind, f.secret, f.required])).toEqual([
      ['bot_token', 'string', true, true],
      ['greet', 'boolean', false, false],
      ['team', 'string', false, false],
    ]);
    expect(fieldDefaults(fields)).toEqual({ greet: true, team: 'core' });
    expect(
      connectionConfigFor(fields, { bot_token: '  tok  ', greet: false, team: ' ', stale: 'x' })
    ).toEqual({ bot_token: 'tok', greet: false });
  });
});

describe('which platforms need a public address', () => {
  it('is every platform whose connections receive webhooks, and Teams', () => {
    expect(needsPublicAddress({ key: 'whatsapp', receivesWebhooks: true })).toBe(true);
    expect(needsPublicAddress({ key: 'teams', receivesWebhooks: false })).toBe(true);
  });

  it('is none of the platforms Switch dials out to', () => {
    expect(needsPublicAddress({ key: 'slack', receivesWebhooks: false })).toBe(false);
    expect(needsPublicAddress({ key: 'telegram', receivesWebhooks: false })).toBe(false);
  });
});

describe('whether a platform that calls Switch would deliver nothing', () => {
  const whatsapp = (publicAddress: boolean | null) => ({
    key: 'whatsapp',
    receivesWebhooks: true,
    publicAddress,
  });

  it('goes by the server where it says, whatever its own address looks like', () => {
    expect(publicAddressMissing(whatsapp(true), true)).toBeNull();
    expect(publicAddressMissing(whatsapp(false), false)).toBe('unset');
  });

  it('falls back to the address Switch is reached at where the server does not say', () => {
    expect(publicAddressMissing(whatsapp(null), true)).toBe('private');
    expect(publicAddressMissing(whatsapp(null), false)).toBeNull();
    expect(
      publicAddressMissing({ key: 'teams', receivesWebhooks: false, publicAddress: null }, true)
    ).toBe('private');
  });

  it('is never said of a platform Switch dials out to', () => {
    expect(
      publicAddressMissing({ key: 'slack', receivesWebhooks: false, publicAddress: null }, true)
    ).toBeNull();
  });
});
