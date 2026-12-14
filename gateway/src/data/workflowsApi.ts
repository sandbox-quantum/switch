import type {
  ConnectorTier,
  RoomChannelBinding,
  SandboxAgentsProvisionResult,
  SandboxEventResult,
  SandboxSweepResult,
  WorkflowConnectorResourcesView,
  WorkflowDetailView,
  WorkflowExportView,
  WorkflowPromoteResult,
  WorkflowSpec,
  WorkflowSpecPatch,
  WorkflowStarterView,
  WorkflowSummaryView,
} from "@switch-console/chat-ui/model/workflow-types";
import { gatewayFetch } from "./gatewayFetch";

const BASE = "/gateway/workflows";

export class WorkflowApiError extends Error {
  status: number;
  code: string;
  missingConnectors: string[];
  privateChannelViolations: string[];
  currentRevision?: number;

  constructor(
    status: number,
    payload: {
      detail?: string;
      code?: string;
      missing_connectors?: string[];
      private_channel_violations?: string[];
      current_revision?: number;
    },
  ) {
    super(payload.detail || `Workflow request failed (${status})`);
    this.status = status;
    this.code = payload.code || "workflow_error";
    this.missingConnectors = payload.missing_connectors ?? [];
    this.privateChannelViolations = payload.private_channel_violations ?? [];
    this.currentRevision = payload.current_revision;
  }
}

async function parseOrThrow<T>(res: Response): Promise<T> {
  if (res.ok) {
    return (await res.json()) as T;
  }
  const body = (await res.json().catch(() => ({}))) as {
    detail?: string;
    code?: string;
    missing_connectors?: string[];
    private_channel_violations?: string[];
    current_revision?: number;
  };
  throw new WorkflowApiError(res.status, body);
}

export async function listWorkflowStarters(): Promise<WorkflowStarterView[]> {
  const res = await gatewayFetch(`${BASE}/starters`);
  return parseOrThrow<WorkflowStarterView[]>(res);
}

export async function listWorkflows(includeArchived = false): Promise<WorkflowSummaryView[]> {
  const qs = includeArchived ? "?include_archived=true" : "";
  const res = await gatewayFetch(`${BASE}${qs}`);
  return parseOrThrow<WorkflowSummaryView[]>(res);
}

export async function getWorkflow(workflowId: string): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}`);
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function createWorkflow(
  spec: WorkflowSpec,
  sourceTemplateId?: string | null,
): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(BASE, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ spec, source_template_id: sourceTemplateId ?? null }),
  });
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function patchWorkflow(
  workflowId: string,
  expectedRevision: number,
  patch: WorkflowSpecPatch,
): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ expected_revision: expectedRevision, patch }),
  });
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function archiveWorkflow(
  workflowId: string,
  permanent = false,
): Promise<WorkflowSummaryView> {
  const qs = permanent ? "?permanent=true" : "";
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}${qs}`, {
    method: "DELETE",
  });
  return parseOrThrow<WorkflowSummaryView>(res);
}

export async function restoreWorkflow(workflowId: string): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/restore`, {
    method: "POST",
  });
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function importWorkflowYaml(yamlText: string): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(`${BASE}/import`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ yaml_text: yamlText }),
  });
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function exportWorkflowYaml(workflowId: string): Promise<WorkflowExportView> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/export`);
  return parseOrThrow<WorkflowExportView>(res);
}

export async function listConnectorResources(
  serviceSlug: string,
): Promise<WorkflowConnectorResourcesView> {
  const res = await gatewayFetch(
    `${BASE}/connectors/${encodeURIComponent(serviceSlug)}/resources`,
  );
  return parseOrThrow<WorkflowConnectorResourcesView>(res);
}

export async function setWorkflowConnector(
  workflowId: string,
  roomKey: string,
  serviceSlug: string,
  tier: ConnectorTier,
  opts?: { scope?: string | null; expectedRevision?: number },
): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(
    `${BASE}/${encodeURIComponent(workflowId)}/rooms/${encodeURIComponent(roomKey)}/connectors/${encodeURIComponent(serviceSlug)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        tier,
        scope: opts?.scope ?? null,
        expected_revision: opts?.expectedRevision ?? null,
      }),
    },
  );
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function injectSandboxEvent(
  workflowId: string,
  roomKey: string,
  body: string,
  reaction?: string | null,
): Promise<SandboxEventResult> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/sandbox/events`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ room_key: roomKey, body, reaction: reaction ?? null }),
  });
  return parseOrThrow<SandboxEventResult>(res);
}

export async function sweepWorkflowSandbox(workflowId: string): Promise<SandboxSweepResult> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/sandbox/sweep`, {
    method: "POST",
  });
  return parseOrThrow<SandboxSweepResult>(res);
}

export async function provisionSandboxAgents(
  workflowId: string,
  controllerId?: string | null,
): Promise<SandboxAgentsProvisionResult> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/sandbox/agents`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ controller_id: controllerId ?? null }),
  });
  return parseOrThrow<SandboxAgentsProvisionResult>(res);
}

export async function promoteWorkflow(
  workflowId: string,
  opts?: {
    channelBindings?: Record<string, RoomChannelBinding>;
    saveAsTemplate?: boolean;
    templateName?: string | null;
    expectedRevision?: number;
  },
): Promise<WorkflowPromoteResult> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/promote`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      channel_bindings: opts?.channelBindings ?? {},
      save_as_template: opts?.saveAsTemplate ?? false,
      template_name: opts?.templateName ?? null,
      expected_revision: opts?.expectedRevision ?? null,
    }),
  });
  return parseOrThrow<WorkflowPromoteResult>(res);
}

export async function forkWorkflowSandbox(workflowId: string): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(workflowId)}/fork-sandbox`, {
    method: "POST",
  });
  return parseOrThrow<WorkflowDetailView>(res);
}

export async function applyWorkflowForkToLive(
  forkWorkflowId: string,
  expectedLiveRevision?: number,
): Promise<WorkflowDetailView> {
  const res = await gatewayFetch(`${BASE}/${encodeURIComponent(forkWorkflowId)}/apply-to-live`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ expected_live_revision: expectedLiveRevision ?? null }),
  });
  return parseOrThrow<WorkflowDetailView>(res);
}
