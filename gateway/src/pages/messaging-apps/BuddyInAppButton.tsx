import { BuddyMark } from "@switch-console/chat-ui/components/buddy-mark";
import { findBuddy } from "@switch-console/chat-ui/model/buddy";
import {
  buddyHandoffRequestId,
  buddyHandoffSpace,
  buddyHandsOffOn,
  buddyRestartedHandoffRequestId,
  buddyResumeBridges,
} from "@switch-console/chat-ui/model/buddy-setup-step";
import { buddyChannelOpener } from "@switch-console/chat-ui/model/buddy-welcome-message";
import { Alert, Button, Stack } from "@mui/material";
import { useEffect, useState } from "react";
import { useAuth } from "../../data/AuthContext";
import type { BridgeDetail } from "@switch-console/switch-client/contracts/messaging";
import { roomsClient } from "../../data/clients";
import { openChannelLink } from "../../data/channelLinks";
import { AGENT_MANAGEMENT } from "../../data/featureFlags";
import { managementClient } from "../../data/clients";
import { platformLabel } from "../../theme/format";
import { GatewayRequestError } from "@switch-console/switch-client/client/browser-gateway";
import { webChatsClient } from "../chats/webChatClient";
import { useAppLogos } from "./appLogos";

/**
 * The person's switch-buddy, when it can move to `app` for them: they have a
 * buddy, the server manages agents, and `app` is one
 * where Switch opens them a space with the buddy (a private channel on Slack
 * and Discord, their chat with the Switch app on Teams), is connected, and
 * can make one now. Null otherwise, and while that is being read.
 */
export function useBuddyInApp(app: BridgeDetail, externalUserId: string): { agentId: string } | null {
  const { capabilities } = useAuth();
  const offered = capabilities.features[AGENT_MANAGEMENT] === true;
  const bridge = {
    id: app.bridge_id,
    type: app.bridge_type,
    displayName: app.display_name,
    status: app.status,
    directorySearchSupported: app.directory_search_supported,
    channelCreationBlocker: app.channel_creation_blocker ?? null,
    teamPlacementSupported: app.team_placement_supported,
  };
  const hosts =
    buddyResumeBridges([bridge], [{ bridgeId: app.bridge_id, externalUserId }]).length > 0 && buddyHandsOffOn(bridge);
  const wanted = offered && hosts;
  const [agentId, setAgentId] = useState<string | null>(null);
  useEffect(() => {
    if (!wanted) return;
    let current = true;
    managementClient.managedAgents().then(
      (agents) => {
        if (current) setAgentId(findBuddy(agents)?.agent_id ?? null);
      },
      (error: unknown) => {
        // Without them the button is left off: the link itself is done.
        console.warn("Could not read your managed agents to find your switch-buddy", error);
      },
    );
    return () => {
      current = false;
    };
  }, [wanted]);
  return wanted && agentId !== null ? { agentId } : null;
}

/**
 * Make, or find again, the person's private channel with their buddy in
 * `app`, the same hand-off the Welcome chat's cards make, and say where it
 * is. A hand-off made for an account no longer linked gives way to one for
 * the account just linked.
 */
export async function buddyChannelIn(
  app: BridgeDetail,
  agentId: string,
  externalUserId: string,
  firstName: string | null,
): Promise<string> {
  const make = (requestId: string) =>
    webChatsClient.createChat({
      agentIds: [agentId],
      name: null,
      bridgeId: app.bridge_id,
      requestId,
      greeting: buddyChannelOpener(firstName, platformLabel(app.bridge_type), buddyHandoffSpace(app.bridge_type)),
    });
  let chat;
  try {
    chat = await make(buddyHandoffRequestId(agentId, app.bridge_id));
  } catch (cause) {
    if (!(cause instanceof GatewayRequestError && cause.apiCode === "LINKED_ACCOUNT_CHANGED")) throw cause;
    chat = await make(buddyRestartedHandoffRequestId(agentId, app.bridge_id, externalUserId));
  }
  const url = (await roomsClient.get(chat.roomId)).external_channel_url ?? null;
  if (url === null) {
    throw new Error(
      `Your channel with switch-buddy is ready, but Switch has no link to it. Look for it in ${app.display_name}.`,
    );
  }
  return url;
}

/**
 * "Chat with buddy on <platform>": opens the person's channel with their
 * buddy in the app they just linked, making it the first time.
 */
export default function BuddyInAppButton({
  app,
  agentId,
  externalUserId,
}: {
  app: BridgeDetail;
  agentId: string;
  externalUserId: string;
}) {
  const { user } = useAuth();
  const logo = useAppLogos().get(app.bridge_type);
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const open = async () => {
    setOpening(true);
    setError(null);
    try {
      openChannelLink(await buddyChannelIn(app, agentId, externalUserId, user?.name?.split(/\s+/)[0] || null));
    } catch (cause) {
      setError(cause instanceof Error && cause.message ? cause.message : "Switch did not answer.");
    } finally {
      setOpening(false);
    }
  };

  return (
    <Stack spacing={1} sx={{ alignItems: "center" }}>
      <Button
        variant="contained"
        disabled={opening}
        onClick={() => void open()}
        startIcon={<BuddyMark size={18} />}
        sx={{ gap: 0.5 }}
      >
        Chat with buddy on
        {logo ? <img src={logo} alt="" width={16} height={16} style={{ flexShrink: 0 }} /> : " "}
        {platformLabel(app.bridge_type)}
      </Button>
      {error !== null && (
        <Alert severity="error" sx={{ overflowWrap: "anywhere", textAlign: "left" }}>
          {error}
        </Alert>
      )}
    </Stack>
  );
}
