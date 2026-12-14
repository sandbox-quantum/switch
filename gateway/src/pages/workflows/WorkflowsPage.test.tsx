import type {
  SandboxEventResult,
  WorkflowDetailView,
  WorkflowPromoteResult,
  WorkflowStarterView,
  WorkflowSummaryView,
} from "@switch-console/chat-ui/model/workflow-types";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WORKFLOW_STARTERS } from "./starters";
import WorkflowsPage from "./WorkflowsPage";

const INCIDENT_STARTER = WORKFLOW_STARTERS[0];
const API_STARTERS: WorkflowStarterView[] = WORKFLOW_STARTERS.filter((s) => s.id !== "blank").map(
  (s) => ({
    id: s.id,
    title: s.title,
    subtitle: s.subtitle,
    logos: s.logos,
    sample_event: {
      room_key: s.sampleEvent.roomKey,
      label: s.sampleEvent.label,
      body: s.sampleEvent.body,
      reaction: s.sampleEvent.reaction ?? null,
    },
    spec: s.spec,
  }),
);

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
    fetchMock.mockImplementation(async (input) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/gateway/workflows/starters") return jsonResponse(API_STARTERS);
      if (url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") return jsonResponse([]);
      throw new Error(`Unexpected fetch: ${url}`);
    });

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
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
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

    // Multi-room workflows start all collapsed showing clean @agent chips (no "0 skills" noise).
    expect(screen.getByText("@triage-bot")).toBeTruthy();
    expect(screen.getByText("@deploy-investigator")).toBeTruthy();
    expect(screen.getByText("@postmortem-scribe")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Expand first/i })).toBeTruthy();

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
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") return jsonResponse([makeSummary(detail)]);
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      if (url === "/gateway/workflows/connectors/datadog/resources" && method === "GET") {
        return jsonResponse({ service: "datadog", resource_kind: "monitor", items: [], hint: null });
      }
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
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") return jsonResponse([makeSummary(detail)]);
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

    expect(await screen.findByText(/Sandbox · Dry-run/i)).toBeTruthy();

    const input = screen.getByLabelText("Send test message to sandbox room");
    fireEvent.change(input, { target: { value: "SEV-1 checkout 5xx spike" } });
    fireEvent.submit(input.closest("form")!);

    expect(await screen.findByText(/Matched trigger: pagerduty_incident/i)).toBeTruthy();
    expect(screen.getByText(/Handoff triggered: triage->incident/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /^Reset$/i }));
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
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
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
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") return jsonResponse([makeSummary(ready)]);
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
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") return jsonResponse([makeSummary(live)]);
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

  it("toggles the resizable right-hand Switch Buddy drawer from the circular avatar button", async () => {
    const detail = makeDetail();
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([makeSummary(detail)]);
      }
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    // Opens directly with Switch Buddy open so the user can chat & continue right away.
    expect(await screen.findByRole("separator", { name: /Resize Switch Buddy panel/i })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Close Switch Buddy panel/i }));
    expect(screen.queryByRole("separator", { name: /Resize Switch Buddy panel/i })).toBeNull();
    expect(screen.getByRole("button", { name: /Chat with Switch/i })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Chat with Switch/i }));
    expect(await screen.findByRole("separator", { name: /Resize Switch Buddy panel/i })).toBeTruthy();
  });

  it("deletes a workflow draft from the entry list and restores it via Undo", async () => {
    const detail = makeDetail();
    let listItems = [makeSummary(detail)];
    let deleteCalls = 0;
    let restoreCalls = 0;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse(listItems);
      }
      if (url === "/gateway/workflows/wf-1" && method === "DELETE") {
        deleteCalls += 1;
        listItems = [];
        return jsonResponse({ ...makeSummary(detail), lifecycle: "archived" });
      }
      if (url === "/gateway/workflows/wf-1/restore" && method === "POST") {
        restoreCalls += 1;
        listItems = [makeSummary(detail)];
        return jsonResponse(detail);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows");

    const delBtn = await screen.findByRole("button", {
      name: /Delete PagerDuty & Incident Response/i,
    });
    fireEvent.click(delBtn);

    await waitFor(() => {
      expect(deleteCalls).toBe(1);
    });
    const undoBtn = await screen.findByRole("button", { name: /Undo/i });
    fireEvent.click(undoBtn);

    await waitFor(() => {
      expect(restoreCalls).toBe(1);
    });
  });

  it("imports a portable .workflow.yaml bundle directly into the non-blocking Board", async () => {
    const imported = makeDetail({
      id: "wf-imported",
      title: "Imported PR Reviewer",
      source_template_id: null,
      spec: WORKFLOW_STARTERS[1].spec,
      rooms: [
        {
          key: "reviews",
          room_id: "room-rev-1",
          name: "#pr-reviews",
          is_sandbox: true,
          require_private: false,
          message_count: 0,
        },
      ],
    });

    let importedBody: unknown = null;
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([]);
      }
      if (url === "/gateway/workflows/import" && method === "POST") {
        importedBody = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse(imported, 201);
      }
      if (url === "/gateway/workflows/wf-imported" && method === "GET") {
        return jsonResponse(imported);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows");

    fireEvent.click(await screen.findByRole("button", { name: /Import YAML/i }));
    const dialog = await screen.findByRole("dialog", { name: /Import workflow YAML/i });
    const textarea = within(dialog).getByLabelText("Workflow YAML content");
    fireEvent.change(textarea, {
      target: { value: "schema: switch.workflow/v1\ntitle: Imported PR Reviewer\nrooms: []\n" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: /Import workflow/i }));

    await waitFor(() => {
      expect(importedBody).toEqual({
        yaml_text: "schema: switch.workflow/v1\ntitle: Imported PR Reviewer\nrooms: []",
      });
    });
    expect(await screen.findByText("#pr-reviews")).toBeTruthy();

    // Switch to Sandbox Room and confirm Pure Stage top bar (Reset only; no synthetic React/Sample buttons).
    fireEvent.click(screen.getByRole("tab", { name: /Sandbox Room/i }));
    expect(await screen.findByRole("button", { name: /^Reset$/i })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /React/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /Send sample event/i })).toBeNull();
  });

  it("removes a handoff on the Board and restores it via Undo", async () => {
    const detail = makeDetail();
    const afterRemove = makeDetail({
      revision: 2,
      spec: { ...detail.spec, handoffs: [] },
    });
    const afterUndo = makeDetail({
      revision: 3,
      spec: detail.spec,
    });

    let patchCalls = 0;
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([makeSummary(detail)]);
      }
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      if (url === "/gateway/workflows/wf-1" && method === "PATCH") {
        patchCalls += 1;
        return jsonResponse(patchCalls === 1 ? afterRemove : afterUndo);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    const removeHandoffBtn = await screen.findByRole("button", { name: /Remove handoff/i });
    fireEvent.click(removeHandoffBtn);

    await waitFor(() => {
      expect(patchCalls).toBe(1);
    });
    expect(screen.queryByText(/when 5xx error rate > 2% or 🚨/i)).toBeNull();

    const undoButtons = await screen.findAllByRole("button", { name: /^Undo$/i });
    fireEvent.click(undoButtons[undoButtons.length - 1]);

    await waitFor(() => {
      expect(patchCalls).toBe(2);
    });
    expect(await screen.findByText(/when 5xx error rate > 2% or 🚨/i)).toBeTruthy();
  });

  it("binds Slack or Discord channels inside GoLiveSheet while enforcing Private only on private rooms", async () => {
    const ready = makeDetail({
      connectors: makeDetail().connectors.map((c) => ({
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
    let promoteBody: unknown = null;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse(API_STARTERS);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") return jsonResponse([makeSummary(ready)]);
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(ready);
      if (url === "/gateway/collaborations" && method === "GET") {
        return jsonResponse([
          {
            bridge_id: "br-slack-1",
            bridge_type: "slack",
            display_name: "Acme Slack",
            status: "connected",
            channel_creation_supported: true,
            channel_creation_enabled: true,
            private_channels_supported: true,
            channel_ids_refused: false,
          },
        ]);
      }
      if (url === "/gateway/workflows/wf-1/promote" && method === "POST") {
        promoteBody = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse({
          workflow: liveWorkflow,
          messages_swept: 0,
          kickoffs_posted: {},
          saved_template_id: null,
        });
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");
    fireEvent.click(await screen.findByRole("button", { name: /Clean up & Go Live/i }));
    const sheet = await screen.findByRole("dialog", { name: /Clean up and Go Live/i });

    const triageSelect = await within(sheet).findByLabelText("Destination channel for #alerts-triage");
    fireEvent.change(triageSelect, { target: { value: "existing:br-slack-1" } });
    const channelInput = await within(sheet).findByLabelText("Channel ID for #alerts-triage");
    fireEvent.change(channelInput, { target: { value: "C09876543" } });

    const incidentSelect = within(sheet).getByLabelText("Destination channel for #incident-room");
    fireEvent.change(incidentSelect, { target: { value: "create:br-slack-1" } });

    fireEvent.click(within(sheet).getByRole("button", { name: /Clean up & Go Live/i }));

    await waitFor(() => {
      expect(promoteBody).toEqual({
        channel_bindings: {
          triage: {
            bridge_id: "br-slack-1",
            channel_type: "channel_public",
            external_channel_id: "C09876543",
          },
          incident: {
            bridge_id: "br-slack-1",
            channel_type: "channel_private",
            external_channel_id: null,
          },
        },
        save_as_template: false,
        template_name: null,
        expected_revision: 1,
      });
    });

    expect(await screen.findByRole("button", { name: /Open Live Room/i })).toBeTruthy();
  });

  it("shows Active · Drafts · Archived tabs, hides applied test copies from Archived, and renders Saved Templates", async () => {
    const liveWf = makeDetail({
      id: "wf-live",
      title: "Live PR Triage",
      lifecycle: "live",
    });
    const archivedDraft = makeDetail({
      id: "wf-arch-draft",
      title: "Old Draft Flow",
      lifecycle: "archived",
      parent_workflow_id: null,
    });
    const archivedFork = makeDetail({
      id: "wf-arch-fork",
      title: "Live PR Triage (Test Copy)",
      lifecycle: "archived",
      parent_workflow_id: "wf-live",
    });
    const restoredDraft = makeDetail({
      ...archivedDraft,
      lifecycle: "draft",
    });

    const savedTemplate: WorkflowStarterView = {
      id: "template:tpl-1",
      title: "Team PR Template",
      subtitle: "Reusable team workflow template",
      logos: ["github"],
      source: "template",
      template_id: "tpl-1",
      sample_event: {
        room_key: "triage",
        label: "Test",
        body: "Sample event",
        reaction: null,
      },
      spec: INCIDENT_STARTER.spec,
    };

    let restored = false;
    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") {
        return jsonResponse([...API_STARTERS, savedTemplate]);
      }
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([
          {
            ...makeSummary(liveWf),
            room_summaries: [
              {
                key: "triage",
                room_id: "room-live-1",
                name: "#pr-reviews",
                platform: "slack",
              },
            ],
            agent_names: ["pr-reviewer"],
          },
          makeSummary(restored ? restoredDraft : archivedDraft),
          makeSummary(archivedFork),
        ]);
      }
      if (url === "/gateway/workflows/wf-arch-draft/restore" && method === "POST") {
        restored = true;
        return jsonResponse(restoredDraft);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows");

    // Saved templates appear directly inside the unified starter grid with a quiet Saved badge.
    expect(await screen.findByText("Team PR Template")).toBeTruthy();
    expect(screen.getByText("Saved")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Manage templates/i })).toBeTruthy();

    // Active tab shows Live workflow with clickable Slack room chip.
    expect(screen.getByText("Live PR Triage")).toBeTruthy();
    expect(screen.getByRole("button", { name: /#pr-reviews · Slack/i })).toBeTruthy();

    // Archived tab shows ONLY user-archived workflow (1), hiding the completed applied test copy.
    const archivedTab = screen.getByRole("tab", { name: /Archived \(1\)/i });
    fireEvent.click(archivedTab);
    expect(await screen.findByText("Old Draft Flow")).toBeTruthy();
    expect(screen.queryByText("Live PR Triage (Test Copy)")).toBeNull();

    // Restore moves it back into Drafts.
    fireEvent.click(screen.getByRole("button", { name: /^Restore$/i }));
    await waitFor(() => {
      expect(screen.getByRole("tab", { name: /Drafts \(1\)/i }).getAttribute("aria-selected")).toBe("true");
    });
  });

  it("renders a read-only Archived banner and hides Sync agents on an archived workflow URL", async () => {
    const archivedFork = makeDetail({
      id: "wf-arch-fork",
      title: "Switch PR Triage",
      lifecycle: "archived",
      parent_workflow_id: "wf-live-parent",
    });

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") return jsonResponse(API_STARTERS);
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([makeSummary(archivedFork)]);
      }
      if (url === "/gateway/workflows/wf-arch-fork" && method === "GET") {
        return jsonResponse(archivedFork);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-arch-fork");

    expect(
      await screen.findByText(/These changes were published to your live workflow\./i),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: /Go to Live Workflow/i })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Sync agents/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /Start agents/i })).toBeNull();
  });

  it("supports generic collapsible multi-resource selection inside ConnectorLogoOrb", async () => {
    const detail = makeDetail();
    let putBody: unknown = null;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") return jsonResponse(API_STARTERS);
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([makeSummary(detail)]);
      }
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      if (url === "/gateway/workflows/connectors/github/resources" && method === "GET") {
        return jsonResponse({
          service: "github",
          resource_kind: "repositories",
          resource_label: "Repositories",
          single_group_only: true,
          items: [
            { id: "1", label: "acme/api", group: "Personal · acme" },
            { id: "2", label: "acme/web", group: "Personal · acme" },
            { id: "3", label: "other/svc", group: "Org · other" },
          ],
        });
      }
      if (url === "/gateway/workflows/wf-1/rooms/incident/connectors/github" && method === "PUT") {
        putBody = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse(detail);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    const ghOrb = await screen.findByRole("button", { name: /GitHub connector/i });
    fireEvent.click(ghOrb);

    const dialog = await screen.findByRole("dialog", { name: /GitHub access settings/i });
    expect(within(dialog).getByRole("button", { name: /Manage GitHub in Connectors/i })).toBeTruthy();

    // Disclosure starts collapsed; expanding reveals checkboxes & single-group lock.
    const disclosure = await within(dialog).findByRole("button", { name: /Repositories \(1\)/i });
    fireEvent.click(disclosure);

    const webCheckbox = await within(dialog).findByLabelText("acme/web");
    const otherOrgCheckbox = within(dialog).getByLabelText("other/svc") as HTMLInputElement;
    expect(otherOrgCheckbox.disabled).toBe(true);

    fireEvent.click(webCheckbox);
    fireEvent.click(within(dialog).getByRole("button", { name: /Save & sync/i }));

    await waitFor(() => {
      expect(putBody).toEqual({
        tier: "read",
        scope: "acme/api, acme/web",
        expected_revision: 1,
      });
    });
  });

  it("opens connector popover from the Access row pill and allows adding a new connector via + Connector", async () => {
    const detail = makeDetail();
    let addedService: string | null = null;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") return jsonResponse(API_STARTERS);
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([makeSummary(detail)]);
      }
      if (url === "/gateway/workflows/wf-1" && method === "GET") return jsonResponse(detail);
      if (url.startsWith("/gateway/workflows/connectors/") && method === "GET") {
        return jsonResponse({ service: "pagerduty", resource_kind: "account", items: [] });
      }
      if (url === "/gateway/workflows/wf-1/rooms/triage/connectors/linear" && method === "PUT") {
        addedService = "linear";
        return jsonResponse(detail);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-1");

    // Multi-room board starts collapsed; expand #alerts-triage first, then click its Access pill.
    fireEvent.click(await screen.findByText("#alerts-triage"));
    const accessPill = await screen.findByRole("button", { name: /pagerduty: read/i });
    fireEvent.click(accessPill);
    expect(await screen.findByRole("dialog", { name: /PagerDuty access settings/i })).toBeTruthy();

    // Clicking + Connector lets you attach a new connector directly from the Board.
    const addConnBtn = screen.getByRole("button", { name: /^Connector$/i });
    fireEvent.click(addConnBtn);
    const picker = await screen.findByRole("dialog", { name: /Add connector to room/i });
    fireEvent.click(within(picker).getByRole("button", { name: /Linear/i }));

    await waitFor(() => {
      expect(addedService).toBe("linear");
    });
  });

  it("starts a clean blank New Workflow canvas when typing a custom prompt containing 'program'", async () => {
    let createdPayload: { spec: { title: string; rooms: { name: string; connectors: unknown[] }[] } } | null = null;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") return jsonResponse(API_STARTERS);
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([]);
      }
      if (url === "/gateway/workflows" && method === "POST") {
        createdPayload = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse(
          makeDetail({
            id: "wf-custom",
            title: "New Workflow",
            source_template_id: "custom-prompt",
            spec: {
              ...WORKFLOW_STARTERS[2].spec,
              title: "New Workflow",
            },
            connectors: [],
          }),
          201,
        );
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows");

    const input = await screen.findByPlaceholderText(/escalate SEV-1/i);
    fireEvent.change(input, {
      target: { value: "I am a technical program manager organizing weekly status digests." },
    });
    fireEvent.click(screen.getByRole("button", { name: /Start workflow draft/i }));

    await waitFor(() => {
      expect(createdPayload).not.toBeNull();
    });
    expect(createdPayload!.spec.title).toBe("New Workflow");
    expect(createdPayload!.spec.rooms[0].name).toBe("#workflow-room");
    expect(createdPayload!.spec.rooms[0].connectors).toEqual([]);
    expect(await screen.findByText(/Shaping your workflow from your requirements\./i)).toBeTruthy();
  });

  it("permanently deletes an archived workflow after inline confirmation", async () => {
    const archivedDraft = makeDetail({
      id: "wf-arch-del",
      title: "Retired Draft",
      lifecycle: "archived",
      parent_workflow_id: null,
    });
    let deletedPermanently = false;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") return jsonResponse(API_STARTERS);
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse(deletedPermanently ? [] : [makeSummary(archivedDraft)]);
      }
      if (url === "/gateway/workflows/wf-arch-del?permanent=true" && method === "DELETE") {
        deletedPermanently = true;
        return jsonResponse(makeSummary(archivedDraft));
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows");

    const archivedTab = await screen.findByRole("tab", { name: /Archived \(1\)/i });
    fireEvent.click(archivedTab);
    expect(await screen.findByText("Retired Draft")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Delete Retired Draft permanently/i }));
    fireEvent.click(await screen.findByRole("button", { name: /Confirm delete/i }));

    await waitFor(() => {
      expect(deletedPermanently).toBe(true);
    });
  });

  it("saves any live workflow as a reusable template from the actions menu", async () => {
    const liveWf = makeDetail({ id: "wf-live-tpl", title: "Live TPM Digest", lifecycle: "live" });
    let createdTemplateBody: unknown = null;

    fetchMock.mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url === "/gateway/workflows/starters" && method === "GET") return jsonResponse(API_STARTERS);
      if ((url === "/gateway/workflows?include_archived=true" || url === "/gateway/workflows") && method === "GET") {
        return jsonResponse([makeSummary(liveWf)]);
      }
      if (url === "/gateway/workflows/wf-live-tpl" && method === "GET") return jsonResponse(liveWf);
      if (url === "/gateway/templates" && method === "POST") {
        createdTemplateBody = JSON.parse(String(init?.body ?? "{}"));
        return jsonResponse({ id: "tpl-new", name: "Live TPM Digest" }, 201);
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    renderWorkflows("/workflows/wf-live-tpl");

    fireEvent.click(await screen.findByRole("button", { name: /Workflow actions/i }));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Save as template/i }));

    const dialog = await screen.findByRole("dialog", { name: /Save workflow as template/i });
    fireEvent.click(within(dialog).getByRole("button", { name: /^Save template$/i }));

    await waitFor(() => {
      expect(createdTemplateBody).toMatchObject({
        name: "Live TPM Digest",
        kind: "group",
        read_visibility: "public",
      });
    });
  });
});
