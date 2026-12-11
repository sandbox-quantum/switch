import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { answer, signedInAs } from "../../test/signedIn";
import MessageRoutingPage from "./MessageRoutingPage";

vi.mock("../../data/AuthContext", () => ({ useAuth: vi.fn() }));

const SERVER_MODEL = { label: "Qwen3 235B (Bedrock)", model: "qwen.qwen3-235b-example" };

function settings(overrides: Record<string, unknown> = {}) {
  return {
    backend: "server_default",
    endpoint: null,
    has_key: false,
    threshold: null,
    endpoint_allowed: true,
    server_default: SERVER_MODEL,
    ...overrides,
  };
}

describe("MessageRoutingPage", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("tells a member only workspace admins may see it, and reads nothing", () => {
    signedInAs("member");
    const calls = answer({});
    render(<MessageRoutingPage />);

    expect(screen.getByText("Only a workspace admin can view or change message routing.")).toBeTruthy();
    expect(calls).toEqual([]);
  });

  it("on Switch Cloud shows the default routing and the model, with no model list and no endpoint", async () => {
    signedInAs("admin");
    answer({
      "GET /decision-settings/default-routing": [200, { mode: null }],
      "GET /decision-settings": [200, settings({ endpoint_allowed: false })],
    });
    render(<MessageRoutingPage />);

    expect(await screen.findByRole("radio", { name: "Server default" })).toBeTruthy();
    expect(screen.getByRole("radio", { name: "Auto-route" })).toBeTruthy();
    expect(screen.getByRole("radio", { name: "Follow-ups" })).toBeTruthy();
    expect(screen.getByRole("radio", { name: "Mentions only" })).toBeTruthy();
    expect(screen.queryByRole("radio", { name: "One agent" })).toBeNull();
    expect(
      await screen.findByText("Auto-route uses Qwen3 235B (Bedrock). Switch chooses the model."),
    ).toBeTruthy();
    expect(screen.queryByRole("radio", { name: "Your own endpoint" })).toBeNull();
    expect(screen.queryByLabelText("Endpoint URL")).toBeNull();
    expect(screen.queryByRole("button", { name: "Test" })).toBeNull();
    expect(screen.queryByText(/Haiku|Gemini|d3-mini/)).toBeNull();
  });

  it("names the mode the server's default is, when the server says", async () => {
    signedInAs("admin");
    answer({
      "GET /decision-settings/default-routing": [200, { mode: null, server_default: "auto_route" }],
      "GET /decision-settings": [200, settings({ endpoint_allowed: false })],
    });
    render(<MessageRoutingPage />);

    expect(await screen.findByRole("radio", { name: "Server default (Auto-route)" })).toBeTruthy();
  });

  it("changes the workspace default and shows what the server stored", async () => {
    signedInAs("admin");
    const calls = answer({
      "GET /decision-settings/default-routing": [200, { mode: "auto_route" }],
      "PUT /decision-settings/default-routing": [200, { mode: "follow_ups" }],
      "GET /decision-settings": [200, settings({ endpoint_allowed: false })],
    });
    render(<MessageRoutingPage />);

    const autoRoute = await screen.findByRole("radio", { name: "Auto-route" });
    expect(autoRoute.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(screen.getByRole("radio", { name: "Follow-ups" }));

    await waitFor(() =>
      expect(screen.getByRole("radio", { name: "Follow-ups" }).getAttribute("aria-checked")).toBe("true"),
    );
    expect(calls.filter((call) => call.method === "PUT")).toEqual([
      { method: "PUT", path: "/decision-settings/default-routing", body: { mode: "follow_ups" } },
    ]);
  });

  it("on a self-hosted server offers the server's model or an own endpoint, saved and tested", async () => {
    signedInAs("admin");
    const calls = answer({
      "GET /decision-settings/default-routing": [200, { mode: null }],
      "GET /decision-settings": [200, settings()],
      "PUT /decision-settings": [
        200,
        settings({ backend: "endpoint", endpoint: "https://decide.example.com", has_key: true }),
      ],
      "POST /decision-settings/test": [
        200,
        {
          ok: true,
          agent: "helper",
          model_choice: "A",
          confidence: 0.93,
          latency_ms: 420,
          backend: "endpoint",
          error: null,
        },
      ],
    });
    render(<MessageRoutingPage />);

    expect(await screen.findByText("This server’s model: Qwen3 235B (Bedrock)")).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "Your own endpoint" }));
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "https://decide.example.com" },
    });
    fireEvent.change(screen.getByLabelText(/API key/), { target: { value: "placeholder-key" } });

    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    expect(await screen.findByText("Picked helper · confidence 0.93 · 0.42 s")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Saved.")).toBeTruthy();
    expect(
      screen.getByText("Auto-route asks this workspace’s own endpoint (https://decide.example.com)."),
    ).toBeTruthy();
    const body = {
      backend: "endpoint",
      endpoint: "https://decide.example.com",
      api_key: "placeholder-key",
      threshold: null,
    };
    expect(calls.filter((call) => call.method !== "GET")).toEqual([
      { method: "POST", path: "/decision-settings/test", body },
      { method: "PUT", path: "/decision-settings", body },
    ]);
  });

  it("says plainly when the server refuses an own endpoint, and then hides it", async () => {
    signedInAs("admin");
    answer({
      "GET /decision-settings/default-routing": [200, { mode: null }],
      "GET /decision-settings": [[200, settings()], [200, settings({ endpoint_allowed: false })]],
      "PUT /decision-settings": [
        422,
        { detail: { code: "endpoint_not_allowed", message: "endpoint_not_allowed" } },
      ],
    });
    render(<MessageRoutingPage />);

    fireEvent.click(await screen.findByRole("radio", { name: "Your own endpoint" }));
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "https://decide.example.com" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await screen.findByText(
        "Auto-route uses Qwen3 235B (Bedrock). Switch chooses the model.",
      ),
    ).toBeTruthy();
    expect(screen.queryByLabelText("Endpoint URL")).toBeNull();
    expect(
      screen.getByText(
        "Not saved — This server doesn’t let a workspace use its own endpoint. Auto-route uses the server’s model.",
      ),
    ).toBeTruthy();
  });

  it("says the server chooses the model when it refuses a model choice", async () => {
    signedInAs("admin");
    answer({
      "GET /decision-settings/default-routing": [200, { mode: null }],
      "GET /decision-settings": [200, settings({ backend: "endpoint", endpoint: "https://decide.example.com" })],
      "PUT /decision-settings": [
        422,
        { detail: "The decision model is chosen by the server.", code: "backend_not_offered" },
      ],
    });
    render(<MessageRoutingPage />);

    fireEvent.click(await screen.findByRole("radio", { name: /^This server’s model/ }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      await screen.findByText("Not saved — This server chooses the model, so it can’t be changed here."),
    ).toBeTruthy();
  });

  it("leaves out what an older server has no route for", async () => {
    signedInAs("admin");
    answer({ "GET /decision-settings": [200, settings()] });
    render(<MessageRoutingPage />);

    expect(await screen.findByText("This server’s model: Qwen3 235B (Bedrock)")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Default routing" })).toBeNull();
  });
});
