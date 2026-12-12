import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TemplateRunDialog from "./TemplateRunDialog";
import * as api from "../../data/api";
import * as gatewayFetch from "../../data/gatewayFetch";

vi.mock("../../data/api");
vi.mock("../../data/gatewayFetch");
vi.mock("../../data/AuthContext", () => ({
  useAuth: () => ({
    session: {
      server: { version: "0.33.3", contracts: { "gateway-api": { speaks: 17, accepts: 2 } } },
    },
  }),
}));

describe("TemplateRunDialog", () => {
  beforeEach(() => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue("template: content");
    vi.mocked(api.fetchBridges).mockResolvedValue([]);
    vi.mocked(api.previewTemplateSkills).mockResolvedValue({
      template_id: "t1",
      template_name: "Test Template",
      skill_plan: [],
    });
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

  it("renders v2 skill clash plan, hides raw placeholders, sends skill_resolutions, and shows preview errors", async () => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue(`version: 2
params:
  agent_name:
    type: string
resources:
  reviewer:
    type: agent
    name: "{agent_name}"`);
    vi.mocked(api.previewTemplateSkills).mockResolvedValue({
      template_id: "t-v2",
      template_name: "Review Kit",
      skill_plan: [
        {
          slot: "reviewer",
          agent_name: "{agent_name}",
          skills: [
            {
              name: "pr-review",
              kind: "inline",
              status: "clash",
              suggested_slug: "pr-review-review-kit",
              existing_skill_id: "sk-1",
              reused_from_template: false,
            },
            {
              name: "my-lib-skill",
              kind: "named",
              status: "reused",
              suggested_slug: null,
              existing_skill_id: "sk-2",
              reused_from_template: false,
            },
          ],
        },
      ],
    });

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t-v2" templateName="Review Kit" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("Name in use")).toBeTruthy();
    });
    expect(screen.queryByText(/\{agent_name\}/)).toBeNull();
    expect(screen.getByText("Skills")).toBeTruthy();
    expect(screen.getByText("From your Library.")).toBeTruthy();

    fireEvent.change(screen.getByLabelText(/agent_name/), { target: { value: "Code Reviewer" } });
    expect(screen.getByText("Skills · attached to Code Reviewer")).toBeTruthy();

    fireEvent.click(screen.getByLabelText("Use my existing pr-review instead"));
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(vi.mocked(gatewayFetch.gatewayFetch)).toHaveBeenCalledWith(
        "/gateway/rooms/from-template-document",
        expect.objectContaining({
          method: "POST",
          body: expect.stringContaining('"skill_resolutions":{"pr-review":"use_existing"}'),
        })
      );
    });

    cleanup();
    vi.mocked(api.previewTemplateSkills).mockRejectedValueOnce(new Error("Invalid skill name"));
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t-v2" templateName="Broken Kit" onClose={vi.fn()} />
      </MemoryRouter>
    );
    await waitFor(() => {
      expect(screen.getByText(/Could not preview skills for this template: Invalid skill name/)).toBeTruthy();
    });
  });
});
