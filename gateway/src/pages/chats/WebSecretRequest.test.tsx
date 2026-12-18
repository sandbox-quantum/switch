import type { ManagedAgentView } from "@switch-console/chat-ui/client/agents-client";
import { NO_ENTRANCE } from "@switch-console/chat-ui/components/chat-entrance";
import { ChatTimelineView } from "@switch-console/chat-ui/components/chat-timeline";
import type { ChatMessage } from "@switch-console/switch-client/contracts/chats";
import { sealingKeyId } from "@switch-console/chat-ui/model/seal-login";
import { ChatTimeline, type TimelineApi } from "@switch-console/switch-client/stores/chat-timeline-store";
import { withChatHost } from "@switch-console/chat-ui/testing";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WebSecretRequest } from "./WebSecretRequest";

const VALUE = "example-secret-value-not-real";
const pair = (await crypto.subtle.generateKey({ name: "X25519" }, true, ["deriveBits"])) as CryptoKeyPair;
const machineKey = btoa(String.fromCharCode(...new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey))));
const keyId = await sealingKeyId(machineKey);

const managed = {
  agent_id: "a1",
  name: "helper",
  display_name: "Helper",
  controller_id: "m1",
  controller_name: "Laptop",
  controller_kind: "daemon",
} as ManagedAgentView;

const request = {
  request_id: "r1",
  agent_id: "a1",
  agent_name: "helper",
  name: "EXAMPLE_API_KEY",
  purpose: "to reach the example API",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
};

const notice: ChatMessage = {
  messageId: "m1",
  seq: 1,
  roomId: "room-1",
  sentAt: "2026-01-01T00:00:00Z",
  sender: { clientId: "admin", name: "", kind: "system", agentId: null, userId: null },
  source: "switch",
  body: "helper asked its owner for a secret.",
  format: null,
  threadRootId: null,
  threadReplyCount: 0,
  threadLastReplySeq: null,
  attachments: [],
  clientTxn: null,
  namedAgentIds: [],
  namedUserIds: [],
  mentions: [],
  kickoff: null,
  agentChange: null,
  agentChangeSettled: null,
  secretRequest: { requestId: "r1", agentId: "a1", state: "asked", expiresAt: "2099-01-01T00:00:00Z" },
  ui: null,
  uiAnswer: null,
  uiPress: null,
};

const api: TimelineApi = {
  messages: async () => ({ messages: [], hasMore: false, headSeq: 0 }),
  threadMessages: async () => [],
  upload: async () => {
    throw new Error("No uploads in this test.");
  },
  send: async () => [],
  press: async () => [],
  newId: () => "req-1",
};

type Call = { method: string; url: string; body: string | null };

function serve() {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      calls.push({ method, url, body: typeof init.body === "string" ? init.body : null });
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
      if (url === "/gateway/management/agents") return json([managed]);
      if (url === "/gateway/management/controllers")
        return json([
          {
            id: "m1",
            name: "Laptop",
            public_key: { alg: "X25519", key: machineKey, key_id: keyId },
            status: { controller: { features: ["agent.secrets"] } },
          },
        ]);
      if (url === "/gateway/agent-secrets" && method === "GET") return json({ secrets: [] });
      if (url === "/gateway/agent-secrets" && method === "POST")
        return json({ secret: { id: "s1", name: "EXAMPLE_API_KEY", note: "", expires_at: null, grants: [] } }, 201);
      if (url === "/gateway/agent-secrets/requests") return json({ requests: [request] });
      if (url === "/gateway/agent-secrets/requests/r1/decline") return json({ agent_told: true });
      if (url === "/gateway/agent-secrets/s1/grants/a1")
        return json({ grant: {}, answered_request: { request_id: "r1", agent_told: true } });
      return json({ detail: "unexpected" }, 500);
    }),
  );
  return calls;
}

function renderChat() {
  const timeline = new ChatTimeline("room-1", api);
  timeline.apply(notice);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      {withChatHost(
        <ChatTimelineView
          serverId="web"
          timeline={timeline}
          agents={[
            {
              id: "a1",
              name: "helper",
              displayName: "Helper",
              iconUrl: null,
              provider: null,
              alias: null,
              ownerName: "Ada",
              ownedByViewer: true,
            },
          ]}
          people={[]}
          activities={[]}
          onReply={() => {}}
          entrance={NO_ENTRANCE}
          direct={false}
        />,
        { AnswerSecretRequest: WebSecretRequest },
      )}
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a secret request in a chat on the web", () => {
  it("lets the owner give the secret in place, sealed in the browser, never sent in the clear", async () => {
    const calls = serve();
    renderChat();
    expect(await screen.findByText("EXAMPLE_API_KEY")).toBeTruthy();
    expect(screen.getByText("to reach the example API")).toBeTruthy();
    await userEvent.type(await screen.findByLabelText("Value"), VALUE);
    await userEvent.click(screen.getByRole("button", { name: "Give" }));

    await waitFor(() => expect(calls.some((call) => call.method === "PUT")).toBe(true));
    const put = calls.find((call) => call.method === "PUT")!;
    expect(put.url).toBe("/gateway/agent-secrets/s1/grants/a1");
    const body = JSON.parse(put.body!);
    expect(body.scope).toMatchObject({ controllerId: "m1", agentId: "a1", secretId: "s1", name: "EXAMPLE_API_KEY" });
    expect(body.sealed).toMatchObject({ alg: "X25519-HKDF-SHA256-A256GCM", key_id: keyId });
    for (const call of calls) expect(call.body ?? "").not.toContain(VALUE);
    expect(await screen.findByText(/Given by/)).toBeTruthy();
  });

  it("lets the owner decline it", async () => {
    const calls = serve();
    renderChat();
    await userEvent.click(await screen.findByRole("button", { name: "Decline" }));
    await waitFor(() =>
      expect(calls).toContainEqual(
        expect.objectContaining({ method: "POST", url: "/gateway/agent-secrets/requests/r1/decline" }),
      ),
    );
    expect(await screen.findByText(/Declined by/)).toBeTruthy();
  });
});
