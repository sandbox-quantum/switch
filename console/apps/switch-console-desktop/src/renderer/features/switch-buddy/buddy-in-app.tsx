import { BuddyMark } from '@switch-console/chat-ui/components/buddy-mark';
import {
  buddyHandoffRequestId,
  buddyHandsOffOn,
  buddyRestartedHandoffRequestId,
  buddyResumeBridges,
  buddySetupCardsEnabled,
} from '@switch-console/chat-ui/model/buddy-setup-step';
import { Button } from '@switch-console/chat-ui/primitives/button';
import { observer } from 'mobx-react-lite';
import { useState } from 'react';
import { useManagedAgents } from '@renderer/features/managed-agents/use-managed-agents';
import { workspacesStore } from '@renderer/features/workspaces/workspaces-store';
import { BridgeIcon } from '@renderer/lib/components/bridge-icon';
import { bridgePlatformLabel } from '@renderer/lib/components/bridge-platform';
import { failureText } from '@renderer/lib/errors/describe-failure';
import { useFeatureFlags } from '@renderer/lib/hooks/useFeatureFlags';
import { rpc } from '@renderer/lib/ipc';
import { reportOpenAttempt } from '@renderer/lib/open-external';
import type { RemoteBridge } from '@shared/core/switch-servers/switch-servers';
import { findBuddy } from './buddy-identity';
import { buddyHandoffRefusal } from './buddy-setup-step';
import { continueBuddyInChannel } from './open-buddy';

export type BuddyInApp = { serverId: string; agentId: string };

/**
 * The person's switch-buddy, when it can move to `bridge` for them: they have
 * a buddy, the server hands buddies off to messaging apps, and `bridge` is a
 * connected one where Switch opens them a space with the buddy (a private
 * channel on Slack and Discord, their chat with the Switch app on Teams) and
 * can make one now. Null otherwise, while that is read, and for no `bridge`.
 */
export function useBuddyInApp(workspaceId: string, bridge: RemoteBridge | null): BuddyInApp | null {
  const serverId = workspacesStore.serverIdFor(workspaceId);
  const offered = buddySetupCardsEnabled(useFeatureFlags(serverId));
  const hosts =
    bridge !== null &&
    buddyResumeBridges([bridge], [{ bridgeId: bridge.id, externalUserId: '' }]).length > 0 &&
    buddyHandsOffOn(bridge);
  const managed = useManagedAgents(offered && hosts ? serverId : null);
  if (serverId === null || !offered || !hosts) return null;
  const buddy = findBuddy(managed.data);
  return buddy === null ? null : { serverId, agentId: buddy.agentId };
}

/**
 * Make, or find again, the person's private channel with their buddy on
 * `bridge`, the hand-off the Welcome chat's cards make, and say where it is.
 * A hand-off made for an account no longer linked gives way to one for the
 * account just linked.
 */
async function buddyChannelOn(
  workspaceId: string,
  buddy: BuddyInApp,
  bridge: RemoteBridge,
  externalUserId: string
): Promise<string> {
  const agent = { agentId: buddy.agentId };
  let chat;
  try {
    chat = await continueBuddyInChannel(
      buddy.serverId,
      agent,
      bridge,
      buddyHandoffRequestId(buddy.agentId, bridge.id)
    );
  } catch (cause) {
    if (buddyHandoffRefusal(cause)?.code !== 'LINKED_ACCOUNT_CHANGED') throw cause;
    chat = await continueBuddyInChannel(
      buddy.serverId,
      agent,
      bridge,
      buddyRestartedHandoffRequestId(buddy.agentId, bridge.id, externalUserId)
    );
  }
  const room = await rpc.workspaces.getRoomDetail({ workspaceId, roomId: chat.roomId });
  const url = room.externalChannelUrl ?? null;
  if (url === null) {
    throw new Error(
      `Your channel with switch-buddy is ready, but Switch has no link to it. Look for it in ${bridge.displayName}.`
    );
  }
  return url;
}

/**
 * "Chat with buddy on <platform>": opens the person's channel with their buddy
 * in the app they just linked, making it the first time.
 */
export const BuddyInAppButton = observer(function BuddyInAppButton({
  workspaceId,
  buddy,
  bridge,
  externalUserId,
}: {
  workspaceId: string;
  buddy: BuddyInApp;
  bridge: RemoteBridge;
  externalUserId: string;
}) {
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const platform = bridgePlatformLabel(bridge.type);

  const open = async () => {
    setOpening(true);
    setError(null);
    try {
      const url = await buddyChannelOn(workspaceId, buddy, bridge, externalUserId);
      void reportOpenAttempt(
        rpc.switchRooms.openRoomChannel({ channelUrl: url }),
        `Could not open ${platform}`,
        url
      );
    } catch (cause) {
      setError(failureText(cause, 'Switch did not answer.'));
    } finally {
      setOpening(false);
    }
  };

  return (
    <div className="flex flex-col items-center gap-2">
      <Button
        variant="outline"
        size="sm"
        className="text-xs"
        autoFocus
        disabled={opening}
        onClick={() => void open()}
      >
        <BuddyMark size={16} />
        Chat with buddy on
        <BridgeIcon bridgeType={bridge.type} size={14} />
        {platform}
      </Button>
      {error !== null && <p className="text-xs text-destructive">{error}</p>}
    </div>
  );
});
