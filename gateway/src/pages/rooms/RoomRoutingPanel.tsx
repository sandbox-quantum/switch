import "@switch-console/chat-ui/theme.css";
import {
  createRoomSettingsClient,
  roomRouting,
} from "@switch-console/chat-ui/client/room-settings-client";
import { RoomRoutingSection } from "@switch-console/chat-ui/components/room-routing-section";
import type { RoomRouting, RoomSettingsHost } from "@switch-console/chat-ui/contracts/room-settings";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Alert, Stack } from "@mui/material";
import { useEffect, useMemo, useState } from "react";
import type { RoomDetail } from "../../data/api";
import { useAgents } from "../../data/hooks";
import { callGateway, webFailures } from "../chats/webChatClient";

const client = createRoomSettingsClient({ call: callGateway });

function describe(cause: unknown, fallback: string): string {
  return webFailures.describe(cause, fallback).headline;
}

/**
 * The room's routing on its page: the control Switch Console's room panel
 * draws, through the gateway's room routes. Shows what the server answered,
 * then reads the room again so the rest of the page agrees.
 */
export default function RoomRoutingPanel({
  room,
  canWrite,
  onChanged,
}: {
  room: RoomDetail & { routing: NonNullable<RoomDetail["routing"]> };
  canWrite: boolean;
  onChanged: () => void;
}) {
  const { data: allAgents, error: agentsError } = useAgents();
  const fromServer = useMemo(() => roomRouting(room.routing, room.auto_route), [room.routing, room.auto_route]);
  const [routing, setRouting] = useState<RoomRouting>(fromServer);
  useEffect(() => setRouting(fromServer), [fromServer]);

  const agents = useMemo(
    () =>
      (allAgents ?? [])
        .filter((a) => room.agent_ids.includes(a.id))
        .map((a) => ({ id: a.id, name: a.name }))
        .sort((a, b) => a.name.localeCompare(b.name)),
    [allAgents, room.agent_ids],
  );

  const host: Pick<RoomSettingsHost, "setRouting" | "setTriageAgent" | "describe"> = {
    describe,
    setRouting: async (change) => {
      const updated = await client.setRouting(room.id, change);
      setRouting((current) => ({ ...current, ...updated }));
      onChanged();
    },
    setTriageAgent: async (agentId) => {
      const updated = await client.setTriageAgent(room.id, agentId);
      setRouting((current) => ({ ...current, ...updated }));
      onChanged();
    },
  };

  return (
    <Stack spacing={1.5}>
      {agentsError && (
        <Alert severity="error">
          Couldn't load the agents, so the room's agents aren't offered for One agent or as its triage agent:{" "}
          {agentsError}
        </Alert>
      )}
      <div className={SHARED_UI_CLASS}>
        <RoomRoutingSection
          routing={routing}
          agents={agents}
          canWrite={canWrite}
          canChooseTriage={canWrite}
          host={host}
        />
      </div>
    </Stack>
  );
}
