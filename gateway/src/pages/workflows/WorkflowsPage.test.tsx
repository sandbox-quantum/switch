import type {
  SandboxEventResult,
  WorkflowDetailView,
  WorkflowPromoteResult,
  WorkflowSummaryView,
} from "@switch-console/chat-ui/model/workflow-types";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WORKFLOW_STARTERS } from "./starters";
import WorkflowsPage from "./WorkflowsPage";

const INCIDENT_STARTER = WORKFLOW_STARTERS[0];

function makeDetail(overrides: Partial<WorkflowDetailView> = {}): WorkflowDetailView {
  return {
    id: "wf-1",
    owner_id: "user-1",
    title: INCIDENT_STARTER.spec.title,
    lifecycle: "draft",
    revision: 1,
    parent_workflow_id: null,
    source_template_id: INCIDENT_STARTER.id,
    group_id: "grp-1",
    counts: { rooms: 2, agents: 3, skills: 2, handoffs: 1 },
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    spec: INCIDENT_STARTER.spec,
    compiled_yaml: "version: 2\nname: PagerDuty & Incident Response\nrooms:\n  triage: {}\n",
    rooms: [
      {
        key: "triage",
        room_id: "room-triage-1",
        name: "#alerts-triage",
        is_sandbox: true,
        require_private: false,
        message_count: 0,
      },
      {
        key: "incident",
        room_id: "room-incident-1",
        name: "#incident-room",
        is_sandbox: true,
        require_private: true,
        message_count: 0,
      },
    ],
    connectors: [
      {
        service: "pagerduty",
        connected: false,
        ceiling: null,
        external_identity: null,
        dry_run: true,
      },
      {
        service: "datadog",
        connected: true,
        ceiling: "read",
        external_identity: "ops@acme.io",
        dry_run: false,
      },
      {
        service: "github",
        connected: true,
        ceiling: "write",
        external_identity: "acme-org",
        dry_run: false,
      },
      {
        service: "notion",
        connected: true,
        ceiling: "write",
        external_identity: "Acme Wiki",
        dry_run: true,
      },
    ],
    ...overrides,
  };
}

function makeSummary(detail: WorkflowDetailView): WorkflowSummaryView {
  return {
    id: detail.id,
    owner_id: detail.owner_id,
    title: detail.title,
    lifecycle: detail.lifecycle,
    revision: detail.revision,
    parent_workflow_id: detail.parent_workflow_id,
    source_template_id: detail.source_template_id,
    group_id: detail.group_id,
    counts: detail.counts,
    created_at: detail.created_at,
    updated_at: detail.updated_at,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderWorkflows(initialPath = "/workflows") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/workflows" element={<WorkflowsPage />} />
        <Route path="/workflows/:workflowId" element={<WorkflowsPage />} />
        <Route path="/connectors/:slug" element={<div data-testid="connector-page">Connector page</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("WorkflowsPage (Spotlight Canvas)", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("renders Spotlight entry view with 3 starter cards and exact room/agent counts", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse([]));

    renderWorkflows("/workflows");

    expect(await screen.findByText("What should your agents handle?")).toBeTruthy();
    expect(screen.getByText("PagerDuty & Incident Response")).toBeTruthy();
    expect(screen.getByText("2 rooms · 3 agents")).toBeTruthy();
    expect(screen.getByText("PR Review Express")).toBeTruthy();
    expect(screen.getAllByText("1 room · 1 agent").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("Start from a blank board")).toBeTruthy();
  });

  it("creates a draft from a starter card and opens the Split Canvas board with logo orbs and YAML", async () => {
    const detail = makeDetail();
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows" && method === "GET") {
        return jsonResponse([makeSummary(detail)]);
      }
      if (url === "/gateway/workflows" && method === "POST") {
        return jsonResponse(detail, 201);
      }
      if (url === "/gateway/workflows/wf-1" && method === "GET") {
        return jsonResponse(detail);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows");

    const starterBtn = await screen.findByRole("button", { name: /PagerDuty & Incident Response/i });
    fireEvent.click(starterBtn);

    expect(await screen.findByText("#alerts-triage")).toBeTruthy();
    expect(screen.getByText("#incident-room")).toBeTruthy();
    expect(screen.getByText(/when 5xx error rate > 2% or 🚨/i)).toBeTruthy();

    // Collapsed secondary room shows quiet count whisper.
    expect(screen.getByText("2 agents · 1 skill")).toBeTruthy();

    // Toggle Live Compiled YAML preview.
    fireEvent.click(screen.getByRole("button", { name: /^YAML$/i }));
    const yamlRegion = await screen.findByLabelText("Compiled Template v2 YAML");
    expect(yamlRegion.textContent).toContain("version: 2");
  });

  it("enforces the Read-only account ceiling lock on ConnectorLogoOrb and sends tier updates", async () => {
    const detail = makeDetail();
    const updatedDetail = makeDetail({
      revision: 2,
      spec: {
        ...detail.spec,
        rooms: detail.spec.rooms.map((r) =>
          r.key === "incident"
            ? {
                ...r,
                connectors: r.connectors.map((c) =>
                  c.service === "datadog" ? { ...c, tier: "off" } : c,
                ),
              }
            : r,
        ),
      },
    });

    let putPayload: unknown = null;
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows" && method === "GET") return jsonResponse([makeSummary(detail)]);
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      if (url === "/gateway/workflows/wf-1/rooms/incident/connectors/datadog" && method === "PUT") {
        putPayload = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse(updatedDetail);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    const ddOrb = await screen.findByRole("button", { name: /Datadog connector/i });
    fireEvent.click(ddOrb);

    const dialog = await screen.findByRole("dialog", { name: /Datadog access settings/i });
    const writeBtn = within(dialog).getByRole("button", { name: "Write" }) as HTMLButtonElement;
    const destructiveBtn = within(dialog).getByRole("button", {
      name: "Destructive",
    }) as HTMLButtonElement;
    const offBtn = within(dialog).getByRole("button", { name: "Off" }) as HTMLButtonElement;

    expect(writeBtn.disabled).toBe(true);
    expect(destructiveBtn.disabled).toBe(true);
    expect(offBtn.disabled).toBe(false);
    expect(
      within(dialog).getByText(/Write and Destructive are locked by your Read-only account access/i),
    ).toBeTruthy();

    fireEvent.click(offBtn);
    await waitFor(() => {
      expect(putPayload).toEqual({ tier: "off", scope: null, expected_revision: 1 });
    });
  });

  it("injects a sample event in Sandbox Room, highlights handoff, and sweeps clean", async () => {
    const detail = makeDetail();
    const eventResult: SandboxEventResult = {
      workflow_id: "wf-1",
      room_key: "triage",
      room_id: "room-triage-1",
      message_id: "msg-1",
      event_id: "evt-1",
      seq: 1,
      matched_triggers: [
        {
          kind: "url_pattern",
          pattern: "pagerduty_incident",
          url: "https://acme.pagerduty.com/incidents/P98765",
          groups: { incident_id: "P98765" },
          dedupe_key: "url:pagerduty_incident:P98765",
        },
      ],
      matched_handoffs: [
        {
          from_room: "triage",
          to_room: "incident",
          label: "when 5xx error rate > 2% or 🚨",
          reaction: "rotating_light",
          dedupe_key: "handoff:triage->incident:rotating_light",
        },
      ],
    };

    let sweepCalls = 0;
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows" && method === "GET") return jsonResponse([makeSummary(detail)]);
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      if (url === "/gateway/workflows/wf-1/sandbox/events" && method === "POST") {
        return jsonResponse(eventResult, 201);
      }
      if (url === "/gateway/workflows/wf-1/sandbox/sweep" && method === "POST") {
        sweepCalls += 1;
        return jsonResponse({
          workflow_id: "wf-1",
          rooms_swept: ["triage", "incident"],
          messages_deleted: 1,
        });
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    const sandboxTab = await screen.findByRole("tab", { name: /Sandbox Room/i });
    fireEvent.click(sandboxTab);

    expect(await screen.findByText(/Sample data · Dry-run/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Simulate SEV-1 alert/i }));

    expect(await screen.findByText(/Matched trigger: pagerduty_incident/i)).toBeTruthy();
    expect(screen.getByText(/Handoff triggered: triage->incident/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Sweep clean/i }));
    await waitFor(() => {
      expect(sweepCalls).toBe(1);
    });
    expect(screen.queryByText(/Matched trigger: pagerduty_incident/i)).toBeNull();
  });

  it("blocks Go Live when connectors are unconnected and promotes with Save as Team Template when ready", async () => {
    const unconnected = makeDetail();
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows" && method === "GET") {
        return jsonResponse([makeSummary(unconnected)]);
      }
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(unconnected);
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    fireEvent.click(await screen.findByRole("button", { name: /Clean up & Go Live/i }));
    const sheet = await screen.findByRole("dialog", { name: /Clean up and Go Live/i });
    const promoteBtn = within(sheet).getByRole("button", {
      name: /Clean up & Go Live/i,
    }) as HTMLButtonElement;
    expect(promoteBtn.disabled).toBe(true);
    expect(within(sheet).getByText(/Not connected yet — required to go live/i)).toBeTruthy();

    cleanup();

    // Now test with all connectors connected.
    const ready = makeDetail({
      connectors: unconnected.connectors.map((c) => ({
        ...c,
        connected: true,
        ceiling: c.ceiling ?? "read",
        external_identity: c.external_identity ?? "ops@acme.io",
      })),
    });
    const liveWorkflow = makeDetail({
      ...ready,
      lifecycle: "live",
      revision: 2,
      rooms: ready.rooms.map((r) => ({ ...r, is_sandbox: false })),
    });
    const promoteResult: WorkflowPromoteResult = {
      workflow: liveWorkflow,
      messages_swept: 2,
      kickoffs_posted: { triage: "msg-k1", incident: "msg-k2" },
      saved_template_id: "tpl-99",
    };

    let promoteBody: unknown = null;
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows" && method === "GET") return jsonResponse([makeSummary(ready)]);
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(ready);
      if (url === "/gateway/workflows/wf-1/promote" && method === "POST") {
        promoteBody = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse(promoteResult);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");
    fireEvent.click(await screen.findByRole("button", { name: /Clean up & Go Live/i }));
    const readySheet = await screen.findByRole("dialog", { name: /Clean up and Go Live/i });

    // Quiet runtime disclosure toggles open.
    fireEvent.click(within(readySheet).getByRole("button", { name: /Runs on: Switch Cloud/i }));
    expect(within(readySheet).getByText(/online cloud device/i)).toBeTruthy();

    // Opt into Save as Team Template.
    fireEvent.click(within(readySheet).getByRole("checkbox", { name: /Save as Team Template/i }));
    const tplInput = within(readySheet).getByLabelText("Team template name");
    fireEvent.change(tplInput, { target: { value: "Acme Incident Playbook" } });

    const enabledPromote = within(readySheet).getByRole("button", {
      name: /Clean up & Go Live/i,
    }) as HTMLButtonElement;
    expect(enabledPromote.disabled).toBe(false);
    fireEvent.click(enabledPromote);

    await waitFor(() => {
      expect(promoteBody).toEqual({
        channel_bindings: {},
        save_as_template: true,
        template_name: "Acme Incident Playbook",
        expected_revision: 1,
      });
    });

    // Live workflow shows "Test change in Sandbox".
    expect(await screen.findByRole("button", { name: /Test change in Sandbox/i })).toBeTruthy();
  });

  it("supports post-live Fork Sandbox and Apply changes to Live", async () => {
    const live = makeDetail({
      id: "wf-live",
      lifecycle: "live",
      revision: 3,
      rooms: makeDetail().rooms.map((r) => ({ ...r, is_sandbox: false })),
    });
    const fork = makeDetail({
      id: "wf-fork",
      lifecycle: "sandbox_fork",
      parent_workflow_id: "wf-live",
      revision: 1,
    });
    const liveAfterApply = makeDetail({
      ...live,
      revision: 4,
    });

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows" && method === "GET") return jsonResponse([makeSummary(live)]);
      if (url === "/gateway/workflows/wf-live" && method === "GET") return jsonResponse(live);
      if (url === "/gateway/workflows/wf-live/fork-sandbox" && method === "POST") {
        return jsonResponse(fork, 201);
      }
      if (url === "/gateway/workflows/wf-fork" && method === "GET") return jsonResponse(fork);
      if (url === "/gateway/workflows/wf-fork/apply-to-live" && method === "POST") {
        return jsonResponse(liveAfterApply);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-live");

    fireEvent.click(await screen.findByRole("button", { name: /Test change in Sandbox/i }));
    const applyBtn = await screen.findByRole("button", { name: /Apply changes to Live/i });
    fireEvent.click(applyBtn);

    expect(await screen.findByRole("button", { name: /Test change in Sandbox/i })).toBeTruthy();
  });
});
