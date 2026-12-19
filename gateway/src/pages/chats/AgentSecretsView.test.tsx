import type { ManagedAgentView } from "@switch-console/chat-ui/client/agents-client";
import { sealingKeyId } from "@switch-console/chat-ui/model/seal-login";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { userEvent } from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgentSecretsView } from "./AgentSecretsView";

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

type Call = { method: string; url: string; body: string | null };

function serve(features: string[]) {
  const calls: Call[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const method = init.method ?? "GET";
      calls.push({ method, url, body: typeof init.body === "string" ? init.body : null });
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
      if (url === "/gateway/management/controllers")
        return json([
          {
            id: "m1",
            name: "Laptop",
            public_key: { alg: "X25519", key: machineKey, key_id: keyId },
            status: { controller: { features } },
          },
        ]);
      if (url === "/gateway/agent-secrets" && method === "GET") return json({ secrets: [] });
      if (url === "/gateway/agent-secrets" && method === "POST")
        return json({ secret: { id: "s1", name: "EXAMPLE_API_KEY", note: "", expires_at: null, grants: [] } }, 201);
      if (url.startsWith("/gateway/agent-secrets/deliveries")) return json({ deliveries: [] });
      if (url === "/gateway/agent-secrets/requests") return json({ requests: [request] });
      if (url === "/gateway/agent-secrets/requests/r1/decline") return json({ agent_told: true });
      if (url === "/gateway/agent-secrets/s1/grants/a1")
        return json({ grant: {}, answered_request: { request_id: "r1", agent_told: true } });
      return json({ detail: "unexpected" }, 500);
    }),
  );
  return calls;
}

function renderView() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AgentSecretsView managedAgent={managed} chatOf={() => null} />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("AgentSecretsView", () => {
  it("answers a request with the value sealed in the browser, never sent in the clear", async () => {
    const calls = serve(["agent.secrets"]);
    renderView();
    await userEvent.click(await screen.findByRole("button", { name: "Give" }));
    await userEvent.type(screen.getByLabelText("Value"), VALUE);
    const submit = screen.getByRole("button", { name: "Give to Helper" });
    await waitFor(() => expect((submit as HTMLButtonElement).disabled).toBe(false));
    await userEvent.click(submit);

    await waitFor(() => expect(calls.some((call) => call.method === "PUT")).toBe(true));
    const put = calls.find((call) => call.method === "PUT")!;
    expect(put.url).toBe("/gateway/agent-secrets/s1/grants/a1");
    const body = JSON.parse(put.body!);
    expect(body.scope).toEqual({
      controllerId: "m1",
      agentId: "a1",
      secretId: "s1",
      name: "EXAMPLE_API_KEY",
      delivery: "env",
      expiresAt: null,
    });
    expect(body.sealed).toMatchObject({ alg: "X25519-HKDF-SHA256-A256GCM", key_id: keyId });
    for (const call of calls) expect(call.body ?? "").not.toContain(VALUE);
  });

  it("declines a request", async () => {
    const calls = serve(["agent.secrets"]);
    renderView();
    await userEvent.click(await screen.findByRole("button", { name: "Decline" }));
    await waitFor(() =>
      expect(calls).toContainEqual(
        expect.objectContaining({ method: "POST", url: "/gateway/agent-secrets/requests/r1/decline" }),
      ),
    );
  });

  it("refuses a machine whose controller does not deliver secrets, as Console does", async () => {
    serve([]);
    renderView();
    expect(await screen.findByText(/too old to deliver secrets/)).toBeTruthy();
  });
});
