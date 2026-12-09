import { describe, expect, it } from 'vitest';
import { CONSOLE_APP_LABEL, roomCard } from './room-list';

const VIEWER = { id: 'u-1' };

function room(overrides: Partial<Parameters<typeof roomCard>[0]>): Parameters<typeof roomCard>[0] {
  return {
    id: 'r',
    name: 'room',
    description: '',
    bridgeType: null,
    bridgeDisplayName: null,
    channelType: null,
    isConsoleChat: false,
    ownerId: null,
    agentCount: 0,
    viewerIsMember: false,
    createdAt: '2026-12-01T00:00:00Z',
    archived: false,
    ...overrides,
  };
}

const LABELS: Record<string, string> = { whatsapp: 'WhatsApp' };
const label = (bridgeType: string) => LABELS[bridgeType] ?? `unnamed ${bridgeType}`;

describe('a room card names its app', () => {
  it('by the platform name the app gives, for a connection with no name of its own', () => {
    expect(roomCard(room({ bridgeType: 'whatsapp' }), VIEWER, label).appLabel).toBe('WhatsApp');
  });

  it("by the connection's own name where it has one", () => {
    const card = roomCard(
      room({ bridgeType: 'whatsapp', bridgeDisplayName: 'Support line' }),
      VIEWER,
      label
    );
    expect(card.appLabel).toBe('Support line');
  });

  it('as Switch Console for a room on no messaging app', () => {
    expect(roomCard(room({}), VIEWER, label).appLabel).toBe(CONSOLE_APP_LABEL);
  });
});
