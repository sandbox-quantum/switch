import { beforeEach, describe, expect, it, vi } from 'vitest';

const openExternal = vi.hoisted(() => vi.fn());
const getApplicationNameForProtocol = vi.hoisted(() => vi.fn());
vi.mock('electron', () => ({ app: { getApplicationNameForProtocol } }));
vi.mock('@main/core/app/service', () => ({ appService: { openExternal } }));
vi.mock('@main/lib/logger', () => ({ log: { warn: vi.fn() } }));

const { openRoomChannel } = await import('./open-channel');

describe('openRoomChannel', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    openExternal.mockResolvedValue(undefined);
    // No messaging app installed unless a test says so.
    getApplicationNameForProtocol.mockReturnValue('');
  });

  it('opens a Slack channel through the web client', async () => {
    await openRoomChannel('slack://channel?team=T1&id=C2');

    expect(openExternal).toHaveBeenCalledWith('https://app.slack.com/client/T1/C2');
  });

  it('opens a Mattermost channel on the host its deeplink names', async () => {
    // A Mattermost the user connected: its deeplink names the host the web app
    // is served from.
    await openRoomChannel('mattermost://chat.example.com/switch/channels/x');

    expect(openExternal).toHaveBeenCalledWith('https://chat.example.com/switch/channels/x');
  });

  it('opens a link that is already a web address unchanged', async () => {
    await openRoomChannel('https://discord.com/channels/123/456');

    expect(openExternal).toHaveBeenCalledWith('https://discord.com/channels/123/456');
  });

  it('opens a Zulip channel at the narrow its link names', async () => {
    await openRoomChannel('https://zulip.example.com/#narrow/channel/12-general');

    expect(openExternal).toHaveBeenCalledWith(
      'https://zulip.example.com/#narrow/channel/12-general'
    );
  });

  it('refuses a link it cannot translate rather than opening nothing', async () => {
    await expect(openRoomChannel('unknown-app://channel/general')).rejects.toThrow(
      /unknown-app:\/\/channel\/general/
    );
    expect(openExternal).not.toHaveBeenCalled();
  });

  it('propagates a failure to open so the caller can report it', async () => {
    // A silently discarded failure here is what made the broken link invisible.
    openExternal.mockRejectedValue(new Error('no handler'));

    await expect(openRoomChannel('slack://channel?team=T1&id=C2')).rejects.toThrow('no handler');
  });

  describe('with the desktop app installed', () => {
    beforeEach(() => {
      const installed: Record<string, string> = {
        'slack://': 'Slack',
        'discord://': 'Discord',
        'msteams://': 'Microsoft Teams',
        'tg://': 'Telegram',
        'mattermost://': 'Mattermost',
        'zulip://': 'Zulip',
      };
      getApplicationNameForProtocol.mockImplementation(
        (protocol: string) => installed[protocol] ?? ''
      );
    });

    it('opens a Slack channel in the Slack app', async () => {
      // Slack's app does not claim its web links, so the web address would
      // land in the browser even with the app right there.
      await openRoomChannel('slack://channel?team=T1&id=C2');

      expect(openExternal).toHaveBeenCalledWith('slack://channel?team=T1&id=C2');
    });

    it('opens a Slack workspace link in the app, from its web form', async () => {
      await openRoomChannel('https://app.slack.com/client/T1');

      expect(openExternal).toHaveBeenCalledWith('slack://open?team=T1');
    });

    it('opens a Discord channel in the Discord app', async () => {
      await openRoomChannel('https://discord.com/channels/123/456');

      expect(openExternal).toHaveBeenCalledWith('discord://-/channels/123/456');
    });

    it('opens a Mattermost channel in the Mattermost app', async () => {
      await openRoomChannel('mattermost://chat.example.com/switch/channels/town-square');

      expect(openExternal).toHaveBeenCalledWith(
        'mattermost://chat.example.com/switch/channels/town-square'
      );
    });

    it('opens a Teams channel in the Teams app', async () => {
      // The web link lands on Microsoft's launcher page in the browser first.
      await openRoomChannel(
        'https://teams.microsoft.com/l/channel/19%3Aabc%40thread.tacv2/channel?groupId=G1&tenantId=T1'
      );

      expect(openExternal).toHaveBeenCalledWith(
        'msteams:/l/channel/19%3Aabc%40thread.tacv2/channel?groupId=G1&tenantId=T1'
      );
    });

    it('opens a Telegram chat in the Telegram app', async () => {
      await openRoomChannel('https://t.me/example_bot?start=hello');

      expect(openExternal).toHaveBeenCalledWith('tg://resolve?domain=example_bot&start=hello');
    });

    it('opens a Zulip channel on the web, since the Zulip app has no link for one', async () => {
      await openRoomChannel('https://zulip.example.com/#narrow/channel/12-general');

      expect(openExternal).toHaveBeenCalledWith(
        'https://zulip.example.com/#narrow/channel/12-general'
      );
    });

    it('opens a link no app has its own form of on the web', async () => {
      await openRoomChannel('https://matrix.to/#/!room:example.com');

      expect(openExternal).toHaveBeenCalledWith('https://matrix.to/#/!room:example.com');
    });
  });

  it('falls back to the web when it cannot tell whether the app is installed', async () => {
    getApplicationNameForProtocol.mockImplementation(() => {
      throw new Error('unsupported');
    });

    await openRoomChannel('slack://channel?team=T1&id=C2');

    expect(openExternal).toHaveBeenCalledWith('https://app.slack.com/client/T1/C2');
  });
});
