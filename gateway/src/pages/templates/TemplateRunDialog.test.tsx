import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useParams } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TemplateRunDialog from "./TemplateRunDialog";
import { templateLibrary, messagingClient } from "../../data/clients";
import * as gatewayFetch from "../../data/gatewayFetch";
import type { BridgeDetail } from "@switch-console/switch-client/contracts/messaging";

vi.mock("../../data/clients", () => ({
  messagingClient: { bridges: vi.fn() },
  templateLibrary: { content: vi.fn() },
}));
vi.mock("../../data/gatewayFetch");

describe("TemplateRunDialog", () => {
  beforeEach(() => {
    vi.mocked(templateLibrary.content).mockResolvedValue("template: content");
    vi.mocked(messagingClient.bridges).mockResolvedValue([]);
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

  it("no longer says running a template from the web is in early development", async () => {
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Test Template" onClose={vi.fn()} />
      </MemoryRouter>
    );

    await screen.findByRole("button", { name: "Run template" });
    expect(screen.queryByText(/early development/)).toBeNull();
  });

  it("parses and shows template params as input fields", async () => {
    vi.mocked(templateLibrary.content).mockResolvedValue(`params:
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
    vi.mocked(templateLibrary.content).mockResolvedValue(`params:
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
    vi.mocked(templateLibrary.content).mockResolvedValue(`params:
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
    vi.mocked(messagingClient.bridges).mockResolvedValue([
      { bridge_id: "b1", display_name: "Acme Slack", status: "active" },
      { bridge_id: "b2", display_name: "Old Teams", status: "stopped" },
    ] as BridgeDetail[]);
    vi.mocked(templateLibrary.content).mockResolvedValue(`params:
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
  const sentInputs = async () => {
    fireEvent.click(screen.getByRole("button", { name: "Run template" }));
    await waitFor(() => expect(vi.mocked(gatewayFetch.gatewayFetch)).toHaveBeenCalled());
    return JSON.parse(vi.mocked(gatewayFetch.gatewayFetch).mock.calls[0][1]!.body as string).inputs;
  };

  const PARTNER = `version: 2
form:
  advanced:
    label: Fine-tuning
params:
  partner:
    type: string
    label: Partner name
    default: Acme
  bridge:
    type: bridge
    default: [$first, Switch Console]
  channel:
    type: string
    label: Channel name
    if: "{bridge} != Switch Console"
  tier:
    type: enum
    label: Tier
    enum: [gold, silver]
    default: gold
  seats:
    type: number
    label: Seats
    default: 3
    input: advanced
resources:
  room:
    type: room
    name: "{partner} deal"
    description: d
`;

  it("starts each input at its default and runs without anything typed", async () => {
    vi.mocked(templateLibrary.content).mockResolvedValue(PARTNER);
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Partner" onClose={vi.fn()} />
      </MemoryRouter>
    );

    expect(((await screen.findByLabelText(/Partner name/)) as HTMLInputElement).value).toBe("Acme");
    expect(screen.getByRole("combobox", { name: "Tier" }).textContent).toBe("gold");
    expect(await sentInputs()).toEqual({
      partner: "Acme",
      bridge: "Switch Console",
      tier: "gold",
      seats: 3,
    });
  });

  it("hides an input whose condition does not hold and does not send it", async () => {
    vi.mocked(messagingClient.bridges).mockResolvedValue([
      { bridge_id: "b1", display_name: "Discord", status: "active", is_default: true, connected: true },
    ] as BridgeDetail[]);
    vi.mocked(templateLibrary.content).mockResolvedValue(PARTNER);
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Partner" onClose={vi.fn()} />
      </MemoryRouter>
    );

    // `$first` is the running messaging app, so the channel is asked for.
    const channel = await screen.findByLabelText(/Channel name/);
    fireEvent.change(channel, { target: { value: "deals" } });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Messaging app" }));
    fireEvent.click(within(await screen.findByRole("listbox")).getByRole("option", { name: "Switch Rooms (Here)" }));

    await waitFor(() => expect(screen.queryByLabelText(/Channel name/)).toBeNull());
    const inputs = await sentInputs();
    expect(inputs.bridge).toBe("Switch Console");
    expect(inputs).not.toHaveProperty("channel");
  });

  it("folds the advanced inputs under the template's own label", async () => {
    vi.mocked(templateLibrary.content).mockResolvedValue(PARTNER);
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Partner" onClose={vi.fn()} />
      </MemoryRouter>
    );

    const fold = await screen.findByRole("button", { name: "Fine-tuning" });
    expect(fold.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByLabelText(/Seats/)).toBeNull();
    fireEvent.click(fold);
    const seats = (await screen.findByLabelText(/Seats/)) as HTMLInputElement;
    expect(seats.value).toBe("3");
    fireEvent.change(seats, { target: { value: "5" } });
    expect((await sentInputs()).seats).toBe(5);
  });

  it("offers a choice input's options and sends the one picked", async () => {
    vi.mocked(templateLibrary.content).mockResolvedValue(PARTNER);
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Partner" onClose={vi.fn()} />
      </MemoryRouter>
    );

    fireEvent.mouseDown(await screen.findByRole("combobox", { name: "Tier" }));
    const options = within(await screen.findByRole("listbox")).getAllByRole("option");
    // It has a default, so it may be left empty too.
    expect(options.map((o) => o.textContent)).toEqual(["None", "gold", "silver"]);
    fireEvent.click(options[2]);
    expect((await sentInputs()).tier).toBe("silver");
  });

  it("defaults the first messaging app to one that is running, not a dead one", async () => {
    vi.mocked(messagingClient.bridges).mockResolvedValue([
      { bridge_id: "b1", display_name: "Mattermost", status: "active", is_default: true, connected: false },
      { bridge_id: "b2", display_name: "Discord", status: "active", is_default: false, connected: true },
    ] as BridgeDetail[]);
    vi.mocked(templateLibrary.content).mockResolvedValue(PARTNER);
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Partner" onClose={vi.fn()} />
      </MemoryRouter>
    );

    const app = await screen.findByRole("combobox", { name: "Messaging app" });
    expect(app.textContent).toBe("Discord");
    fireEvent.mouseDown(app);
    const options = within(await screen.findByRole("listbox")).getAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual(["Discord", "Switch Rooms (Here)"]);
  });

  it("keeps every enabled messaging app when the server sees none connected", async () => {
    vi.mocked(messagingClient.bridges).mockResolvedValue([
      { bridge_id: "b1", display_name: "Mattermost", status: "active", is_default: true, connected: false },
      { bridge_id: "b2", display_name: "Discord", status: "active", is_default: false, connected: false },
    ] as BridgeDetail[]);
    vi.mocked(templateLibrary.content).mockResolvedValue(PARTNER);
    render(
      <MemoryRouter>
        <TemplateRunDialog templateId="t1" templateName="Partner" onClose={vi.fn()} />
      </MemoryRouter>
    );

    const app = await screen.findByRole("combobox", { name: "Messaging app" });
    expect(app.textContent).toBe("Mattermost");
  });
  function RoomPage() {
    const { roomId } = useParams();
    return <p>Room page {roomId}</p>;
  }

  /** The dialog on a page of its own, beside the pages a run can lead to. */
  function renderLeadingSomewhere() {
    render(
      <MemoryRouter initialEntries={["/templates"]}>
        <Routes>
          <Route
            path="/templates"
            element={<TemplateRunDialog templateId="t1" templateName="Test" onClose={vi.fn()} />}
          />
          <Route path="/chats/rooms/:roomId" element={<RoomPage />} />
          <Route path="/settings/room-groups" element={<p>Room groups page</p>} />
        </Routes>
      </MemoryRouter>
    );
  }

  const answering = (room: unknown) =>
    vi.mocked(gatewayFetch.gatewayFetch).mockResolvedValue(
      new Response(JSON.stringify({ created_agents: [], room }), { status: 201 })
    );

  it("opens the room a run made", async () => {
    answering({ room_id: "r9", room_name: "standup", failed_attachments: [] });
    renderLeadingSomewhere();

    fireEvent.click(await screen.findByRole("button", { name: "Run template" }));

    expect(await screen.findByText("Room page r9")).toBeTruthy();
  });

  it("opens the first room of a group a run made", async () => {
    answering({
      group_id: "g1",
      group_name: "Acme deal",
      rooms: [
        { room_id: "r1", room_name: "Acme buyer room" },
        { room_id: "r2", room_name: "Acme internal room" },
      ],
      errors: [],
    });
    renderLeadingSomewhere();

    fireEvent.click(await screen.findByRole("button", { name: "Run template" }));

    expect(await screen.findByText("Room page r1")).toBeTruthy();
  });

  it("says what part of a group failed before leading to what was made", async () => {
    answering({
      group_id: "g1",
      group_name: "Acme deal",
      rooms: [],
      errors: [{ room_index: 0, room_name: "Acme buyer room", error: "no such bridge" }],
    });
    renderLeadingSomewhere();

    fireEvent.click(await screen.findByRole("button", { name: "Run template" }));

    expect(await screen.findByText("Acme buyer room: no such bridge")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "See what was made" }));
    expect(await screen.findByText("Room groups page")).toBeTruthy();
  });
});
