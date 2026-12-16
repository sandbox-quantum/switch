import { describe, expect, it } from 'vitest';
import type { BridgeConfigField } from '@shared/core/switch-servers/switch-servers';
import { tokenFields } from './replace-token';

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
