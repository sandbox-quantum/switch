import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TemplateRunDialog, { parseTemplateConnectors } from "./TemplateRunDialog";
import * as api from "../../data/api";
import * as gatewayFetch from "../../data/gatewayFetch";

vi.mock("../../data/api");
vi.mock("../../data/gatewayFetch");

describe("TemplateRunDialog", () => {
  beforeEach(() => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue("template: content");
    vi.mocked(api.fetchBridges).mockResolvedValue([]);
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValue(
      new Response(
        JSON.stringify({
          created_agents: [{ slot: "agent", agent_id: "a1", name: "test-agent", machine: { id: "m1", name: "machine" }, listening: true }],
          room: null,
        }),
        { status: 200 }
      )
    );
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("renders dialog with template name", async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test Template" onClose={onClose} />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("Use Test Template")).toBeTruthy();
    });
  });

  it("shows development notice", async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test Template" onClose={onClose} />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/Template running from the web is in early development/)).toBeTruthy();
    });
  });

  it("parses and shows template params as input fields", async () => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`params:
  product:
    required: true
    type: string
  priority:
    required: false
    type: string
room:
  name: test`);

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByLabelText(/product/)).toBeTruthy();
      expect(screen.getByLabelText(/priority/)).toBeTruthy();
    });
  });

  it("validates required params before running", async () => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`params:
  product:
    required: true
    type: string`);

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() => screen.getByRole("button", { name: "Run template" }));
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(screen.getByText(/product is required/)).toBeTruthy();
    });
    expect(vi.mocked(gatewayFetch.gatewayFetch)).not.toHaveBeenCalled();
  });

  it("runs template with filled params", async () => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`params:
  product:
    required: true
    type: string`);

    const onClose = vi.fn();
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={onClose} />
      </MemoryRouter>
    );

    await waitFor(() => screen.getByLabelText(/product/));
    fireEvent.change(screen.getByLabelText(/product/), { target: { value: "MyProduct" } });
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(vi.mocked(gatewayFetch.gatewayFetch)).toHaveBeenCalledWith(
        "/gateway/rooms/from-template-document",
        expect.objectContaining({
          method: "POST",
          body: expect.stringContaining('"product":"MyProduct"'),
        })
      );
    });
  });

  it("asks a boolean as Yes or No, a messaging app from a list, and names each by its label", async () => {
    vi.mocked(api.fetchBridges).mockResolvedValue([
      { bridge_id: "b1", display_name: "Acme Slack", status: "active" },
      { bridge_id: "b2", display_name: "Old Teams", status: "stopped" },
    ] as api.BridgeDetail[]);
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`params:
  bridge:
    type: bridge
    label: Messaging app
  bypass:
    type: boolean
    label: Agents can bypass permissions
    default: false
room:
  name: test`);

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    const bypass = await screen.findByRole("group", { name: "Agents can bypass permissions" });
    expect(within(bypass).getByRole("button", { name: "No" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Messaging app" }));
    const options = within(await screen.findByRole("listbox")).getAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual(["Acme Slack", "Switch Rooms (Here)"]);
    fireEvent.click(options[1]);

    fireEvent.click(screen.getByRole("button", { name: "Run template" }));
    await waitFor(() => expect(vi.mocked(gatewayFetch.gatewayFetch)).toHaveBeenCalled());
    const body = JSON.parse(vi.mocked(gatewayFetch.gatewayFetch).mock.calls[0][1]!.body as string);
    expect(body.inputs).toEqual({ bridge: "Switch Console", bypass: false });
  });

  it("shows server error detail for 400 responses", async () => {
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValue(
      new Response(
        JSON.stringify({ detail: "Missing required param(s): machine, provider" }),
        { status: 400 }
      )
    );

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() => screen.getByRole("button", { name: "Run template" }));
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(screen.getByText(/Missing required param/)).toBeTruthy();
    });
  });

  it("extracts required connectors from v2 template YAML", () => {
    const yaml = `version: 2
resources:
  pr_triage:
    type: agent
    connections:
      - {service: github, access: read, repos: ["{repo}"]}
      - linear`;
    expect(parseTemplateConnectors(yaml)).toEqual([
      { service: "github", access: "read" },
      { service: "linear", access: null },
    ]);
  });

  it("shows connector preflight status and Connect CTA when missing", async () => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`version: 2
params:
  repo:
    type: string
    required: true
resources:
  pr_triage:
    type: agent
    connections:
      - {service: github, access: read, repos: ["{repo}"]}`);
    vi.mocked(api.fetchServiceConnections).mockResolvedValue([
      { slug: "github", name: "GitHub", status: "not_connected" } as api.ServiceConnection,
    ]);

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t-pr" templateName="PR Review Express" onClose={vi.fn()} />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Required connectors")).toBeTruthy();
    expect(await screen.findByText("Not connected")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Connect GitHub" })).toBeTruthy();
  });

  it("shows the You're live handoff screen when a room is created", async () => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`version: 2
params:
  repo:
    type: string
    required: true
resources:
  pr_triage:
    type: agent
    connections:
      - {service: github, access: read, repos: ["{repo}"]}`);
    vi.mocked(api.fetchServiceConnections).mockResolvedValue([
      { slug: "github", name: "GitHub", status: "active" } as api.ServiceConnection,
    ]);
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValue(
      new Response(
        JSON.stringify({
          created_agents: [
            {
              slot: "pr_triage",
              agent_id: "a-pr",
              name: "acme-pr-triage",
              machine: { id: "m1", name: "laptop" },
              listening: true,
            },
          ],
          room: { id: "r-pr", name: "acme/payments-api - PR Reviews" },
        }),
        { status: 200 },
      ),
    );

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t-pr" templateName="PR Review Express" onClose={vi.fn()} />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Connected")).toBeTruthy();
    fireEvent.change(screen.getByLabelText(/repo/), { target: { value: "acme/payments-api" } });
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    expect(await screen.findByText(/You’re live — PR Review Express/)).toBeTruthy();
    expect(screen.getByText(/acme\/payments-api - PR Reviews/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open room" })).toBeTruthy();
  });
});
