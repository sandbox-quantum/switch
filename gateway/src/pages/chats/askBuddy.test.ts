import { afterEach, describe, expect, it, vi } from "vitest";
import { askBuddy } from "./askBuddy";
import { createWebChats } from "./webChats";

const CHAT = {
  roomId: "!r1:switch",
  name: "New Chat",
  channelType: "direct",
  bridgeType: null,
  channelName: null,
  agents: [
    {
      id: "buddy",
      name: "switch-buddy-ada",
      displayName: "switch-buddy",
      iconUrl: null,
      provider: null,
      alias: null,
      ownerName: "Ada",
      ownedByViewer: true,
    },
  ],
  canManage: true,
  ownsAgent: true,
  memberUserIds: ["u1"],
  memberCount: 1,
  unreadCount: 0,
  lastMessage: null,
};

function respond(path: string, method: string): unknown {
  if (path === "/gateway/chats" && method === "POST") return { chat: CHAT };
  if (path.endsWith("/messages") && method === "POST") return { messages: [] };
  return {};
}

afterEach(() => vi.unstubAllGlobals());

describe("askBuddy", () => {
  it("names the new chat from its message though the chat list was never loaded", async () => {
    const fetch = vi.fn(async (url: string, init?: RequestInit) =>
      Response.json(respond(new URL(url, "http://dashboard").pathname, init?.method ?? "GET")),
    );
    vi.stubGlobal("fetch", fetch);
    const web = createWebChats({ userId: "u1", tenantId: "t1" });

    const roomId = await askBuddy(web, "buddy", "Help me create a new agent.\nName: docs-helper");

    expect(roomId).toBe("!r1:switch");
    await vi.waitFor(() =>
      expect(fetch).toHaveBeenCalledWith(
        "/gateway/rooms/!r1%3Aswitch",
        expect.objectContaining({
          method: "PATCH",
          body: JSON.stringify({ name: "Help me create a new agent." }),
        }),
      ),
    );
  });
});
