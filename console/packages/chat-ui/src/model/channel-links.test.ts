import { describe, expect, it } from 'vitest';
import {
  appUrlForChannelLink,
  browserUrlForChannelLink,
  webPageChannelLinks,
} from './channel-links';

describe('browserUrlForChannelLink', () => {
  it('opens a Mattermost deeplink on the host it names', () => {
    // The deeplink names the public host the web app serves.
    expect(
      browserUrlForChannelLink('mattermost://chat.example.com/switch/channels/town-square')
    ).toBe('https://chat.example.com/switch/channels/town-square');
  });

  it('serves a loopback Mattermost host over http', () => {
    // Inferring https for a local stack would fail the TLS handshake, which is
    // a worse failure than the one being fixed.
    expect(browserUrlForChannelLink('mattermost://localhost:8065/switch/channels/x')).toBe(
      'http://localhost:8065/switch/channels/x'
    );
  });

  it('maps a Mattermost workspace link with no channel path to the origin', () => {
    expect(browserUrlForChannelLink('mattermost://chat.example.com')).toBe(
      'https://chat.example.com'
    );
  });

  it('addresses a Slack channel through the web client', () => {
    expect(browserUrlForChannelLink('slack://channel?team=T123&id=C456')).toBe(
      'https://app.slack.com/client/T123/C456'
    );
  });

  it('addresses a Slack workspace with no channel', () => {
    // The bridge-level "open the workspace" link, which names no channel.
    expect(browserUrlForChannelLink('slack://open?team=T123')).toBe(
      'https://app.slack.com/client/T123'
    );
  });

  it('gives up on a Slack link naming no workspace', () => {
    // The web client addresses a channel positionally under its workspace, so
    // a channel id alone cannot be turned into a URL.
    expect(browserUrlForChannelLink('slack://channel?id=C456')).toBeNull();
  });

  it('passes an https link through untouched', () => {
    // Discord, Teams, Telegram and Zulip already hand out web URLs, which open anywhere.
    expect(browserUrlForChannelLink('https://discord.com/channels/123/456')).toBe(
      'https://discord.com/channels/123/456'
    );
  });

  it("passes a Zulip channel's narrow through untouched", () => {
    expect(browserUrlForChannelLink('https://zulip.example.com/#narrow/channel/12-general')).toBe(
      'https://zulip.example.com/#narrow/channel/12-general'
    );
  });

  it('gives up on a scheme it does not know', () => {
    expect(browserUrlForChannelLink('unknown-app://channel/general')).toBeNull();
  });
});

describe('appUrlForChannelLink', () => {
  it('keeps a Slack deeplink as it is', () => {
    expect(appUrlForChannelLink('slack://channel?team=T1&id=C2')).toEqual({
      scheme: 'slack',
      url: 'slack://channel?team=T1&id=C2',
    });
  });

  it("turns Slack's web client address back into the app's link", () => {
    expect(appUrlForChannelLink('https://app.slack.com/client/T1/C2')?.url).toBe(
      'slack://channel?team=T1&id=C2'
    );
    expect(appUrlForChannelLink('https://app.slack.com/client/T1')?.url).toBe(
      'slack://open?team=T1'
    );
  });

  it('gives the Discord app its own link for a channel or server', () => {
    expect(appUrlForChannelLink('https://discord.com/channels/123/456')).toEqual({
      scheme: 'discord',
      url: 'discord://-/channels/123/456',
    });
    expect(appUrlForChannelLink('https://discord.com/channels/123')?.url).toBe(
      'discord://-/channels/123'
    );
  });

  it('keeps a Mattermost deeplink as it is', () => {
    expect(appUrlForChannelLink('mattermost://chat.example.com/switch/channels/x')).toEqual({
      scheme: 'mattermost',
      url: 'mattermost://chat.example.com/switch/channels/x',
    });
  });

  it('hands a Teams deep link to the Teams app with its query', () => {
    expect(
      appUrlForChannelLink(
        'https://teams.microsoft.com/l/channel/19%3Aabc%40thread.tacv2/channel?groupId=G1&tenantId=T1'
      )
    ).toEqual({
      scheme: 'msteams',
      url: 'msteams:/l/channel/19%3Aabc%40thread.tacv2/channel?groupId=G1&tenantId=T1',
    });
  });

  it('leaves a Teams address that is not a deep link alone', () => {
    // The workspace link opens Teams on a tenant; the app has no form of it.
    expect(appUrlForChannelLink('https://teams.microsoft.com/?tenantId=T1')).toBeNull();
  });

  it('resolves a public Telegram chat in the app, keeping a bot start payload', () => {
    expect(appUrlForChannelLink('https://t.me/switch_team')).toEqual({
      scheme: 'tg',
      url: 'tg://resolve?domain=switch_team',
    });
    expect(appUrlForChannelLink('https://t.me/example_bot?start=hello')?.url).toBe(
      'tg://resolve?domain=example_bot&start=hello'
    );
    expect(appUrlForChannelLink('https://t.me/switch_team/42')?.url).toBe(
      'tg://resolve?domain=switch_team&post=42'
    );
  });

  it('opens a private Telegram supergroup post in the app', () => {
    expect(appUrlForChannelLink('https://t.me/c/1234567890/1')).toEqual({
      scheme: 'tg',
      url: 'tg://privatepost?channel=1234567890&post=1',
    });
  });

  it('leaves Telegram links that are not a chat alone', () => {
    expect(appUrlForChannelLink('https://t.me/joinchat/AbCdEf')).toBeNull();
    expect(appUrlForChannelLink('https://t.me/share?url=https://example.com')).toBeNull();
    expect(appUrlForChannelLink('https://t.me/c/123')).toBeNull();
    expect(appUrlForChannelLink('https://t.me/+AbCdEf')).toBeNull();
  });

  it('leaves links no desktop app has its own form of alone', () => {
    expect(appUrlForChannelLink('https://matrix.to/#/!room:example.com')).toBeNull();
    expect(appUrlForChannelLink('https://example.com/client/T1')).toBeNull();
    expect(appUrlForChannelLink('unknown-app://channel/general')).toBeNull();
  });

  it("leaves a Zulip channel's narrow alone, since the Zulip app has no link for one", () => {
    expect(appUrlForChannelLink('https://zulip.example.com/#narrow/channel/12-general')).toBeNull();
  });
});

describe('webPageChannelLinks', () => {
  it('opens Discord in the app, with the web page beside it', () => {
    expect(webPageChannelLinks('https://discord.com/channels/123/456')).toEqual({
      primary: 'discord://-/channels/123/456',
      browser: 'https://discord.com/channels/123/456',
    });
  });

  it('opens a Discord direct message in the app, with the web page beside it', () => {
    expect(webPageChannelLinks('https://discord.com/channels/@me/111/222')).toEqual({
      primary: 'discord://-/channels/@me/111/222',
      browser: 'https://discord.com/channels/@me/111/222',
    });
  });

  it("offers Slack's web client beside the app link", () => {
    expect(webPageChannelLinks('slack://channel?team=T1&id=C2')).toEqual({
      primary: 'slack://channel?team=T1&id=C2',
      browser: 'https://app.slack.com/client/T1/C2',
    });
  });

  it('offers the Mattermost web app beside the app link', () => {
    expect(webPageChannelLinks('mattermost://chat.example.com/switch/channels/x')).toEqual({
      primary: 'mattermost://chat.example.com/switch/channels/x',
      browser: 'https://chat.example.com/switch/channels/x',
    });
  });

  it('opens a link no app has its own form of as it is, with nothing beside it', () => {
    expect(webPageChannelLinks('https://matrix.to/#/!room:example.com')).toEqual({
      primary: 'https://matrix.to/#/!room:example.com',
      browser: null,
    });
  });

  it('opens a Zulip channel on the web, with nothing beside it', () => {
    const link = 'https://zulip.example.com/#narrow/channel/12-general';
    expect(webPageChannelLinks(link)).toEqual({ primary: link, browser: null });
  });

  it('opens Teams through its own web link, which picks the app or Teams on the web', () => {
    // `msteams:` with no Teams app installed does nothing a page can see.
    const link =
      'https://teams.microsoft.com/l/channel/19%3Aabc%40thread.tacv2/channel?groupId=G1&tenantId=T1';
    expect(webPageChannelLinks(link)).toEqual({ primary: link, browser: null });
  });

  it('opens a Teams chat link as it is too', () => {
    const link =
      'https://teams.microsoft.com/l/chat/19%3Agrp%40thread.v2/conversations?tenantId=T1';
    expect(webPageChannelLinks(link)).toEqual({ primary: link, browser: null });
  });

  it('offers no web page when the app link has none', () => {
    // A Slack channel id without its workspace has no web client address.
    expect(webPageChannelLinks('slack://channel?id=C2')).toEqual({
      primary: 'slack://channel?id=C2',
      browser: null,
    });
  });
});
