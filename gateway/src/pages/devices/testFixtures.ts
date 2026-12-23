import type {
  WorkspaceDevice,
  WorkspaceManagedAgent,
} from "@switch-console/switch-client/contracts/management";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import type { Controller } from "@switch-console/switch-client/contracts/management";
import { answer } from "../../test/signedIn";

export function device(id: string, extra: Partial<WorkspaceDevice> = {}): WorkspaceDevice {
  return {
    id,
    name: id,
    description: null,
    kind: "console",
    type: "computer",
    platform: { os: "macos", arch: "arm64", os_version: "15" },
    version: "0.9.14",
    state: "online",
    last_seen_at: "2026-11-12T10:00:00Z",
    created_at: "2026-11-01T10:00:00Z",
    owner_id: "u1",
    owner_name: "Ada",
    providers: ["claude"],
    agents_total: 1,
    agents_running: 1,
    connection: { connected_at: "2026-11-12T09:00:00Z", disconnected_at: null, disconnect_reason: null },
    release: null,
    update: null,
    updated_by_console: true,
    provider_reports: [
      {
        provider: "claude",
        installed: true,
        version: "2.0.1",
        auth: "ok",
        auth_source: "local",
        checked_at: "2026-11-12T10:00:00Z",
      },
    ],
    can_edit: true,
    can_recheck: true,
    can_remove: true,
    cloud_rest: null,
    ...extra,
  };
}

export function managed(id: string, extra: Partial<WorkspaceManagedAgent> = {}): WorkspaceManagedAgent {
  return {
    agent_id: id,
    name: id,
    display_name: null,
    provider: "claude",
    controller_id: "laptop",
    controller_name: "laptop",
    controller_kind: "console",
    controller_state: "online",
    desired_state: "running",
    process: "running",
    process_reason: null,
    process_detail: null,
    updating: false,
    owner_id: "u1",
    owner_name: "Ada",
    can_edit: true,
    can_delete: true,
    ...extra,
  };
}

export function cloud(extra: Partial<CloudMachine> = {}): CloudMachine {
  return {
    machine_id: "m1",
    state: "ready",
    desired_state: "running",
    stop_reason: null,
    stopped_by_admin: false,
    sleeping: false,
    revision: 3,
    instance_type: null,
    error: null,
    error_code: null,
    retain_until: null,
    heartbeat_at: "2026-11-12T10:00:00Z",
    disk: null,
    memory: null,
    agents: [],
    controller_id: null,
    ...extra,
  };
}

export const THEIRS = device("grace-laptop", {
  owner_id: "u2",
  owner_name: "Grace",
  can_edit: false,
  can_recheck: false,
});

/** The person's own device in full, as `/controllers` has it, from its row in the workspace's list. */
export function controller(row: WorkspaceDevice, extra: Partial<Controller> = {}): Controller {
  return {
    id: row.id,
    name: row.name,
    description: row.description,
    kind: row.kind,
    platform: row.platform,
    version: row.version,
    state: row.state,
    last_seen_at: row.last_seen_at,
    connection: row.connection,
    status: {
      seq: 1,
      observed_at: "2026-11-12T10:00:00Z",
      controller: { version: row.version ?? "0.9.14", protocol: 1, assignment_revision: 1, updated_by: "self" },
      machine: {
        platform: row.platform ?? { os: "macos", arch: "arm64", os_version: "15" },
        disk_free_bytes: 100 * 1024 ** 3,
        disk_total_bytes: 500 * 1024 ** 3,
        mem_free_bytes: 8 * 1024 ** 3,
        mem_total_bytes: 32 * 1024 ** 3,
        sessions_running: 1,
        sessions_max: 4,
      },
      providers: row.provider_reports,
      tools: [],
      agents: [],
    },
    release: row.release,
    assignment_revision: 1,
    created_at: row.created_at,
    revoked_at: null,
    can_edit: row.can_edit,
    can_remove: row.can_remove,
    public_key: { alg: "x25519", key: "a2V5", key_id: "k1" },
    workspaces_dir: "/Users/ada/switch-workspaces",
    browser_sign_in: true,
    ...extra,
  };
}

/** Answers the routes the devices pages read, and those they act through. */
export function serve(
  devices: WorkspaceDevice[],
  agents: WorkspaceManagedAgent[] = [],
  machines: CloudMachine[] = [],
  removed: Controller[] = [],
  more: Record<string, [number, unknown] | [number, unknown][]> = {},
) {
  return answer({
    "GET /management/workspace": [200, { devices, managed_agents: agents, operations: [] }],
    "GET /hosted-machines": [200, { available: machines.length > 0, machines }],
    "GET /management/providers": [200, { providers: [{ id: "claude", label: "Claude Code", advanced_fields: [] }] }],
    "GET /management/agents": [200, []],
    "GET /agents/avatar-settings": [200, { third_party_avatars_enabled: false }],
    "DELETE /management/controllers/grace-laptop": [200, { ok: true }],
    "DELETE /management/controllers/laptop": [200, { ok: true }],
    "DELETE /agents/theirs": [200, { ok: true, bridge_cleanup_failures: [] }],
    "POST /management/operations": [201, { id: "op1" }],
    "GET /management/controllers": [
      200,
      [...devices.filter((each) => each.owner_id === "u1").map((each) => controller(each)), ...removed],
    ],
    ...more,
  });
}
