import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TemplateRunDialog from "./TemplateRunDialog";
import * as api from "../../data/api";
import * as gatewayFetch from "../../data/gatewayFetch";

vi.mock("../../data/api");
vi.mock("../../data/gatewayFetch");

describe("TemplateRunDialog", () => {
  beforeEach(() => {
    vi.mocked(api.fetchTemplateContent).mockResolvedValue("template: content");
    vi.mocked(api.fetchBridges).mockResolvedValue([]);
    vi.mocked(gatewayFetch.gatewayFetch).mockImplementation(
      async () =>
        new Response(
          JSON.stringify({
            skill_plan: [],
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

    await waitFor(() =>
      expect((screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(screen.getByText(/product is required/)).toBeTruthy();
    });
    const runCalls = vi
      .mocked(gatewayFetch.gatewayFetch)
      .mock.calls.filter(([path]) => path === "/gateway/rooms/from-template-document");
    expect(runCalls).toHaveLength(0);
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
    await waitFor(() =>
      expect(
        (screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled
      ).toBe(false)
    );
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

    await waitFor(() =>
      expect((screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));
    await waitFor(() => {
      const runCall = vi
        .mocked(gatewayFetch.gatewayFetch)
        .mock.calls.find(([path]) => path === "/gateway/rooms/from-template-document");
      expect(runCall).toBeTruthy();
    });
    const runCall = vi
      .mocked(gatewayFetch.gatewayFetch)
      .mock.calls.find(([path]) => path === "/gateway/rooms/from-template-document")!;
    const body = JSON.parse(runCall[1]!.body as string);
    expect(body.inputs).toEqual({ bridge: "Switch Console", bypass: false });
  });

  it("shows server error detail for 400 responses", async () => {
    vi.mocked(gatewayFetch.gatewayFetch).mockImplementation(async (path) => {
      if (String(path).endsWith("/preview")) {
        return new Response(JSON.stringify({ skill_plan: [] }), { status: 200 });
      }
      return new Response(
        JSON.stringify({ detail: "Missing required param(s): machine, provider" }),
        { status: 400 }
      );
    });

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect((screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(screen.getByText(/Missing required param/)).toBeTruthy();
    });
  });

  it("shows a warning and keeps Run template disabled when template skill preview fails", async () => {
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ detail: "Upstream error" }), { status: 500 })
    );

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/Could not check template skills/)).toBeTruthy();
    });
    expect(
      (screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled
    ).toBe(true);

    // Retry recovers when preview succeeds
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ skill_plan: [] }), { status: 200 })
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(
        (screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled
      ).toBe(false)
    );
  });

  it("shows waiting-for-inputs info with no Retry when preview needs required inputs", async () => {
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ skill_plan: [], waiting_for_inputs: true }), { status: 200 })
    );

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("Fill in the inputs to check skills.")).toBeTruthy();
    });
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(
      (screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled
    ).toBe(true);
  });

  it("shows Trust refusal message for 422 responses", async () => {
    vi.mocked(gatewayFetch.gatewayFetch).mockImplementation(async (path) => {
      if (String(path).endsWith("/preview")) {
        return new Response(JSON.stringify({ skill_plan: [] }), { status: 200 });
      }
      return new Response(
        JSON.stringify({
          detail: {
            error_code: "trust_blocked",
            message: "Switch Trust stopped the skill bad-skill in this template, so nothing was created.",
            slug: "bad-skill",
          },
        }),
        { status: 422 }
      );
    });

    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await waitFor(() =>
      expect((screen.getByRole("button", { name: "Run template" }) as HTMLButtonElement).disabled).toBe(false)
    );
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));

    await waitFor(() => {
      expect(
        screen.getByText(
          "Switch Trust stopped the skill bad-skill in this template, so nothing was created."
        )
      ).toBeTruthy();
    });
  });
});
