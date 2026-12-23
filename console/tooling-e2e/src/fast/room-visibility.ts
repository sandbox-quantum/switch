import { expect } from "vitest";
import { SwitchHttpError, errorDetail } from "../clients/switch-client.ts";
import type { FastScenario } from "./scenario.ts";

async function status(call: () => Promise<unknown>): Promise<[number, string]> {
  try {
    await call();
  } catch (error) {
    if (error instanceof SwitchHttpError) return [error.status, errorDetail(error.body)];
    throw error;
  }
  return [200, ""];
}

/**
 * A room on a private Mattermost channel cannot be made Public, and the
 * review of Public rooms on private channels leaves it out: a workspace admin
 * can open the review, and asking it to make the room Private skips it as
 * already Private and a room it cannot find as not found. A plain member may
 * not see the review.
 *
 * Nothing the product does any more puts a Public room on a Mattermost
 * private channel, so a room the review lists is covered by the core tests
 * of the review (`test_private_channel_rooms.py`), which seed one directly.
 *
 * The room is made for the run and deleted afterwards. Only it is changed:
 * other rooms the review lists are left alone.
 *
 * @property rooms.visibility-enforced
 */
export const privateChannelRooms: FastScenario = {
  header: {
    id: "private-channel-rooms",
    covers: [
      "GET /gateway/tenants/{tenant_id}/private-channel-rooms",
      "GET /gateway/tenants/{tenant_id}/private-channel-rooms/count",
      "POST /gateway/tenants/{tenant_id}/private-channel-rooms/ask-platform",
      "POST /gateway/tenants/{tenant_id}/private-channel-rooms/make-private",
    ],
    lane: "fast",
    environments: ["ephemeral"],
    owner: "platform",
    requires: ["mattermost"],
  },
  async run({ names, switchClient, fixtures }) {
    const workspace = await switchClient.tenantId();
    const bridgeId = await switchClient.defaultBridgeId("mattermost");
    const room = await switchClient.createRoom({
      name: names.name("hidden"),
      description: `Switch end-to-end harness (run ${names.runId}). Safe to delete.`,
      bridgeId,
      agentNames: [],
      userNames: [],
      channelType: "channel_private",
    });
    fixtures.defer(`the room ${room.id}`, async () => {
      const [code, detail] = await status(() => switchClient.deleteRoom(room.id));
      if (code !== 200 && code !== 404) throw new Error(`${code}: ${detail}`);
    });
    const [opened, openedDetail] = await status(() =>
      switchClient.setRoomReadVisibility(room.id, "public"),
    );
    expect([opened, openedDetail], "making a room on a private channel Public").toEqual([
      400,
      expect.stringContaining("cannot be public"),
    ]);

    expect(
      await switchClient.countPrivateChannelRooms(workspace),
      "the count of Public rooms on private channels",
    ).toBeGreaterThanOrEqual(0);
    const listed = await switchClient.previewPrivateChannelRooms(workspace);
    expect(
      listed.some((r) => r.room_id === room.id),
      "the run's Private room in the review",
    ).toBe(false);

    // Its type is recorded, so there is nothing to ask the app about it.
    const asked = await switchClient.askPlatformAboutRooms(workspace, [room.id]);
    expect(asked, "asking about a room of recorded type").toMatchObject({
      answered: [],
      unanswered: [],
      stopped: null,
    });

    const member = await fixtures.account("onlooker");
    const [memberLooks] = await status(() =>
      member.client.previewPrivateChannelRooms(workspace),
    );
    expect(memberLooks, "a plain member opening the review").toBe(403);

    const result = await switchClient.makeRoomsPrivate(workspace, [room.id, "no-such-room"]);
    expect(result, "making the run's room Private").toEqual({
      changed: [],
      skipped: [
        { room_id: room.id, reason: "already_private" },
        { room_id: "no-such-room", reason: "not_found" },
      ],
    });
  },
};
