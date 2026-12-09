import {
  AppMark as SharedAppMark,
  RoomCard as SharedRoomCard,
  unreadText,
} from '@switch-console/chat-ui/components/room-card';
import type { RoomCard as RoomCardData } from '@switch-console/chat-ui/model/room-list';
import { BridgeIcon, hasBridgeIcon } from '@renderer/lib/components/bridge-icon';

const CONSOLE_BRIDGE_ICONS = { BridgeIcon, hasBridgeIcon };

export { unreadText };

/** The mark of an app connection: its platform's icon, or Switch Console's. */
export function AppMark({ bridgeType, size = 14 }: { bridgeType: string | null; size?: number }) {
  return <SharedAppMark bridgeType={bridgeType} icons={CONSOLE_BRIDGE_ICONS} size={size} />;
}

/**
 * One room on the Rooms page. The whole card opens it; the menu at its top
 * right holds what can be done from here (archiving), and is there only when
 * the server lets you.
 */
export function RoomCard({
  card,
  unread,
  showYours,
  onOpen,
  onArchive,
}: {
  card: RoomCardData;
  unread: number;
  showYours: boolean;
  onOpen: () => void;
  onArchive: (() => void) | null;
}) {
  return (
    <SharedRoomCard
      card={card}
      icons={CONSOLE_BRIDGE_ICONS}
      unread={unread}
      showYours={showYours}
      onOpen={onOpen}
      onArchive={onArchive}
    />
  );
}
