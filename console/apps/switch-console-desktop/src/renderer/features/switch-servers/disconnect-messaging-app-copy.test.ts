import { describe, expect, it } from 'vitest';
import { disconnectMessagingAppParagraphs } from './disconnect-messaging-app-copy';

describe('disconnectMessagingAppParagraphs', () => {
  it('warns that a bridge registered with credentials takes its rooms with it', () => {
    const text = disconnectMessagingAppParagraphs({
      bridgeDisplayName: 'Acme',
      bridgeType: 'slack',
      installState: 'not-installed',
      keepsRoomsOnDelete: false,
    }).join(' ');
    expect(text).toContain('deletes every Switch room');
  });

  it('says an installed app keeps its rooms as internal-only', () => {
    const text = disconnectMessagingAppParagraphs({
      bridgeDisplayName: 'Acme',
      bridgeType: 'slack',
      installState: 'installed',
      keepsRoomsOnDelete: false,
    }).join(' ');
    expect(text).toContain('not deleted');
    expect(text).not.toContain('deletes every Switch room');
  });

  it('says what disconnecting the distributed Teams app does and does not remove', () => {
    const text = disconnectMessagingAppParagraphs({
      bridgeDisplayName: 'Contoso',
      bridgeType: 'teams',
      installState: 'installed',
      keepsRoomsOnDelete: false,
    }).join(' ');
    expect(text).toContain('leaves every team');
    expect(text).toContain('Microsoft Entra admin center');
  });

  it('shows the strongest warning until it is known which it is', () => {
    for (const installState of [null, 'unknown'] as const) {
      const text = disconnectMessagingAppParagraphs({
        bridgeDisplayName: 'Acme',
        bridgeType: 'teams',
        installState,
        keepsRoomsOnDelete: false,
      }).join(' ');
      expect(text).toContain('deletes every Switch room');
    }
  });

  it('says every Telegram chat goes, keeping its room, and then the connection', () => {
    const text = disconnectMessagingAppParagraphs({
      bridgeDisplayName: 'Telegram',
      bridgeType: 'telegram',
      installState: 'installed',
      keepsRoomsOnDelete: false,
    }).join(' ');

    expect(text).toContain('Every chat connected through Telegram is disconnected');
    expect(text).toContain('internal-only');
    expect(text).toContain('connection itself is removed');
    expect(text).not.toContain('deletes every Switch room');
  });

  it('tells an admin disconnecting the official Signal app to remove Switch from the phone', () => {
    const text = disconnectMessagingAppParagraphs({
      bridgeDisplayName: '+15550100',
      bridgeType: 'signal',
      installState: 'installed',
      keepsRoomsOnDelete: false,
    }).join(' ');

    expect(text).toContain('deletes its copy of the +15550100 account');
    expect(text).toContain('internal-only');
    expect(text).toContain('remove ‘Switch’ under Settings → Linked devices on the phone');
    expect(text).not.toContain('deletes every Switch room');
  });

  it('says a Signal account on the workspace’s own daemon stays linked there', () => {
    const text = disconnectMessagingAppParagraphs({
      bridgeDisplayName: 'Signal',
      bridgeType: 'signal',
      installState: 'not-installed',
      keepsRoomsOnDelete: false,
    }).join(' ');

    expect(text).toContain('deletes every Switch room');
    expect(text).toContain('stays on your signal-cli daemon');
    expect(text).toContain('Settings → Linked devices');
  });

  it('says a connection the server says keeps its rooms keeps them, however it goes', () => {
    for (const installState of [null, 'unknown', 'not-installed'] as const) {
      const text = disconnectMessagingAppParagraphs({
        bridgeDisplayName: '+15550100',
        bridgeType: 'signal',
        installState,
        keepsRoomsOnDelete: true,
      }).join(' ');

      expect(text).toContain('Its Switch rooms stay in Switch');
      expect(text).toContain('deleted 30 days later');
      expect(text).not.toContain('deletes every Switch room');
      expect(text).toContain('stays on your signal-cli daemon');
    }
  });
});
