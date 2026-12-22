import "@switch-console/chat-ui/theme.css";
import type {
  DeviceAgent,
  DeviceDetail,
  DeviceNotice,
  DeviceProvider,
  DevicesHost,
  DeviceWords,
} from "@switch-console/chat-ui/contracts/devices";
import {
  type MachineRest,
  cloudMachineRest,
  deviceRest,
} from "@switch-console/chat-ui/model/cloud-machine-state";
import { machinesPollMs } from "@switch-console/chat-ui/model/cloud-update";
import type { Tone } from "@switch-console/chat-ui/primitives/tone-pill";
import { useQuery } from "@tanstack/react-query";
import { Alert, AlertTitle } from "@mui/material";
import { type ReactNode, useCallback, useMemo, useState } from "react";
import { useNavigate } from "react-router";
import AgentPicture from "../../components/AgentPicture";
import ConfirmDialog from "../../components/ConfirmDialog";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { agentPath } from "../../data/agentPaths";
import { agentDirectory } from "../../data/clients";
import {
  type OperationOutcome,
  operationOutcome,
  providerLabel,
  updateCloudMachine,
} from "../../data/management";
import type {
  WorkspaceDevice,
  WorkspaceManagedAgent,
} from "@switch-console/switch-client/contracts/management";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import type {
  Controller,
  ManagedAgent,
  ProviderStatus,
} from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import { PROVIDERS_KEY, REFRESH_MS, providerReport } from "../ai-providers/DeviceProviders";
import EditMachineDialog from "../machines/EditMachineDialog";
import { type RestOf, agentDeviceRest, withListedRests } from "./cloudRests";
import { actualState } from "./ManagedAgentsTable";

const listCloudMachines = async () => (await managementClient.cloudMachines()).machines;
const listWorkspaceDevices = () => managementClient.workspaceDevices();

const listControllers = () => managementClient.controllers();
const listManagedAgents = () => managementClient.managedAgents();
const listProviders = () => managementClient.providers();

const loadAvatarSettings = () => agentDirectory.avatarSettings();

/** Where a device's own page is. */
export function devicePath(deviceId: string): string {
  return `/settings/devices/${encodeURIComponent(deviceId)}`;
}

/** Why a device can't be asked anything now, or null when it can. */
export function unreachable(name: string, state: string): string | null {
  if (state === "online") return null;
  if (state === "unknown") return `${name} has never connected.`;
  if (state === "revoked") return `${name} was removed.`;
  return `${name} is offline.`;
}

function errorMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

/** A provider as the shared device page reads it, from what the device last reported. */
function deviceProvider(report: ProviderStatus): DeviceProvider {
  const { ready, problem } = providerReport(report);
  return {
    provider: report.provider,
    ready,
    problem,
    detail: ready ? null : (report.auth_problem ?? report.reason ?? null),
    version: report.version,
    authSource: report.auth_source === "local" || report.auth_source === "sealed" ? report.auth_source : null,
    checkedAt: report.checked_at,
  };
}

/** One of the person's own devices, with all it last reported; `rest` as `deviceRest` says. */
export function controllerDetail(controller: Controller, rest: MachineRest | null): DeviceDetail {
  const status = controller.status;
  const cloud = controller.kind === "ec2";
  return {
    id: controller.id,
    // Older servers named the cloud device "Switch cloud"; it is shown by the product's name.
    name: cloud ? "Switch Cloud" : controller.name,
    description: controller.description,
    kind: controller.kind,
    state: controller.state,
    cloud,
    rest,
    local: null,
    acceptsLogins: Boolean(controller.public_key),
    workspacesDir: controller.workspaces_dir ?? null,
    providers: (status?.providers ?? []).map(deviceProvider),
    platform: controller.platform
      ? { os: controller.platform.os, arch: controller.platform.arch, osVersion: controller.platform.os_version }
      : null,
    version: controller.version,
    connection: controller.connection
      ? {
          connectedAt: controller.connection.connected_at,
          disconnectedAt: controller.connection.disconnected_at,
          disconnectReason: controller.connection.disconnect_reason,
        }
      : null,
    release: controller.release,
    releaseWithheld: controller.release_withheld ?? null,
    updatedBy: status?.controller.updated_by ?? null,
    update: status?.update
      ? { target: status.update.target, state: status.update.state, problem: status.update.problem ?? null }
      : null,
    resources: status
      ? {
          diskFreeBytes: status.machine.disk_free_bytes,
          diskTotalBytes: status.machine.disk_total_bytes,
          memFreeBytes: status.machine.mem_free_bytes,
          memTotalBytes: status.machine.mem_total_bytes,
          sessionsRunning: status.machine.sessions_running,
          sessionsMax: status.machine.sessions_max,
        }
      : null,
    agents: (status?.agents ?? []).map((agent) => ({
      agentId: agent.agent_id,
      process: agent.process,
      reason: agent.reason ?? null,
      detail: agent.detail ?? null,
    })),
    lastSeenAt: controller.last_seen_at,
    createdAt: controller.created_at,
    revokedAt: controller.revoked_at,
  };
}

/**
 * A device in the workspace's list, as much of it as an admin is shown.
 * `rest` as `deviceRest` says, from the machine the list says a cloud device
 * runs on, whoever's it is (`withListedRests`).
 */
export function workspaceDeviceDetail(device: WorkspaceDevice, rest: MachineRest | null): DeviceDetail {
  const cloud = device.type === "cloud";
  return {
    id: device.id,
    name: cloud ? "Switch Cloud" : device.name,
    description: device.description,
    kind: device.kind,
    state: device.state,
    cloud,
    rest,
    local: null,
    acceptsLogins: false,
    workspacesDir: null,
    providers: device.provider_reports.map(deviceProvider),
    platform: device.platform
      ? { os: device.platform.os, arch: device.platform.arch, osVersion: device.platform.os_version }
      : null,
    version: device.version,
    connection: device.connection
      ? {
          connectedAt: device.connection.connected_at,
          disconnectedAt: device.connection.disconnected_at,
          disconnectReason: device.connection.disconnect_reason,
        }
      : null,
    release: device.release,
    releaseWithheld: device.release_withheld ?? null,
    // The workspace list says only whether Console updates it. One Switch
    // names a release to (or withholds one from) follows the release itself:
    // Switch names none to a controller Console updates.
    updatedBy: device.updated_by_console
      ? "console"
      : device.release || device.release_withheld
        ? "self"
        : null,
    update: device.update
      ? { target: device.update.target, state: device.update.state, problem: device.update.problem ?? null }
      : null,
    resources: null,
    agents: [],
    lastSeenAt: device.last_seen_at,
    createdAt: device.created_at,
    revokedAt: null,
  };
}

/** The person's cloud device before it has enrolled here: Switch is still setting it up. */
function unenrolledCloud(machine: CloudMachine, now: number): DeviceDetail {
  return {
    id: `cloud:${machine.machine_id}`,
    name: "Switch Cloud",
    description: null,
    kind: "ec2",
    state: "unknown",
    cloud: true,
    rest: cloudMachineRest(machine, now),
    local: null,
    acceptsLogins: false,
    workspacesDir: null,
    providers: [],
    platform: null,
    version: null,
    connection: null,
    release: null,
    releaseWithheld: null,
    updatedBy: null,
    update: null,
    resources: null,
    agents: [],
    lastSeenAt: machine.heartbeat_at,
    createdAt: null,
    revokedAt: null,
  };
}

const AGENT_TONE: Record<string, Tone> = { success: "ok", warning: "warning", error: "problem", default: "idle" };

/**
 * A managed agent as a device's page lists it, with its folder and picture
 * when it is the person's own. `rest` is why its device rests (`deviceRest`).
 */
function deviceAgent(
  agent: WorkspaceManagedAgent,
  own: ManagedAgent | undefined,
  label: (id: string) => string,
  rest: MachineRest | null,
): DeviceAgent {
  const state = actualState(agent, rest);
  return {
    agentId: agent.agent_id,
    name: agent.display_name ?? agent.name,
    iconUrl: own?.icon_url ?? null,
    machine: agent.controller_id === null ? null : { id: agent.controller_id },
    state: state
      ? { tone: AGENT_TONE[state.color] ?? "idle", label: state.label, detail: state.detail }
      : { tone: "idle", label: "Not on a device", detail: null },
    folder: own?.definition.directory ?? null,
    provider: label(agent.provider),
    providerId: agent.provider,
  };
}

/** A device as the web shows it: what the shared pages draw, and what the web acts on. */
export interface WebDevice {
  detail: DeviceDetail;
  /** Its row in the workspace's list; null for a removed one and a cloud device not enrolled yet. */
  row: WorkspaceDevice | null;
  /** The person's own device in full; null for anyone else's. */
  controller: Controller | null;
  /** The person's cloud machine, on the device it enrolled as. */
  cloud: CloudMachine | null;
  owner: string;
}

/**
 * The workspace's devices as the caller may see them (everyone's to an admin,
 * their own to anyone else), their own removed ones and their cloud device
 * among them, and the managed agents on them. Kept under the AI providers'
 * key, so a recheck or a login given on a device's page reads them again.
 */
export function useDevicesData(user: { id: string; name: string }) {
  const workspace = useQuery({
    queryKey: [...PROVIDERS_KEY, "workspace"],
    queryFn: listWorkspaceDevices,
    refetchInterval: REFRESH_MS,
  });
  const controllers = useQuery({
    queryKey: [...PROVIDERS_KEY, "controllers"],
    queryFn: listControllers,
    refetchInterval: REFRESH_MS,
  });
  const clouds = useQuery({
    queryKey: [...PROVIDERS_KEY, "cloud"],
    queryFn: listCloudMachines,
    refetchInterval: (query) => machinesPollMs(query.state.data, REFRESH_MS),
  });
  const ownAgents = useQuery({
    queryKey: [...PROVIDERS_KEY, "managed-agents"],
    queryFn: listManagedAgents,
    refetchInterval: REFRESH_MS,
  });
  const providers = useQuery({ queryKey: [...PROVIDERS_KEY, "catalogue"], queryFn: listProviders });
  const catalogue = providers.data;
  const label = useMemo(() => (provider: string) => providerLabel(catalogue ?? [], provider), [catalogue]);

  const { refetch: refetchWorkspace } = workspace;
  const { refetch: refetchControllers } = controllers;
  const { refetch: refetchClouds } = clouds;
  const { refetch: refetchOwnAgents } = ownAgents;
  const refresh = useCallback(async () => {
    await Promise.all([refetchWorkspace(), refetchControllers(), refetchClouds(), refetchOwnAgents()]);
  }, [refetchWorkspace, refetchControllers, refetchClouds, refetchOwnAgents]);

  const ownRestOf: RestOf = useCallback((device) => deviceRest(device, clouds.data, Date.now()), [clouds.data]);
  const restOf = useMemo(() => withListedRests(workspace.data?.devices, ownRestOf), [workspace.data, ownRestOf]);

  const devices = useMemo((): WebDevice[] | undefined => {
    if (workspace.data === undefined) return undefined;
    const mine = controllers.data ?? [];
    const machines = clouds.data ?? [];
    const now = Date.now();
    const listed: WebDevice[] = workspace.data.devices.map((row) => {
      const controller = row.owner_id === user.id ? (mine.find((each) => each.id === row.id) ?? null) : null;
      const cloud = row.owner_id === user.id ? (machines.find((each) => each.controller_id === row.id) ?? null) : null;
      const rest = restOf(row);
      return {
        detail: controller ? controllerDetail(controller, rest) : workspaceDeviceDetail(row, rest),
        row,
        controller,
        cloud,
        owner: row.owner_name,
      };
    });
    const removed: WebDevice[] = mine
      .filter((controller) => controller.state === "revoked")
      .map((controller) => ({ detail: controllerDetail(controller, null), row: null, controller, cloud: null, owner: user.name }));
    const settingUp: WebDevice[] = machines
      .filter((machine) => !listed.some((each) => each.row?.id === machine.controller_id))
      .map((machine) => ({ detail: unenrolledCloud(machine, now), row: null, controller: null, cloud: machine, owner: user.name }));
    return [...listed, ...removed, ...settingUp];
  }, [workspace.data, controllers.data, clouds.data, restOf, user.id, user.name]);

  const agents = useMemo((): DeviceAgent[] | undefined => {
    if (workspace.data === undefined) return undefined;
    return workspace.data.managed_agents.map((agent) =>
      deviceAgent(
        agent,
        ownAgents.data?.find((own) => own.agent_id === agent.agent_id),
        label,
        agentDeviceRest(agent, restOf),
      ),
    );
  }, [workspace.data, ownAgents.data, label, restOf]);

  return {
    workspace,
    devices,
    agents,
    restOf,
    label,
    providers: catalogue ?? null,
    errors: {
      workspace: workspace.error ? errorMessage(workspace.error) : null,
      controllers: controllers.error ? errorMessage(controllers.error) : null,
      cloud: clouds.error ? errorMessage(clouds.error) : null,
      providers: providers.error
        ? `Couldn't load the list of agent providers, so they show by id: ${errorMessage(providers.error)}`
        : null,
    },
    refresh,
  };
}

const NOTICE_SEVERITY: Record<Tone, "success" | "info" | "warning" | "error"> = {
  ok: "success",
  idle: "info",
  warning: "warning",
  problem: "error",
};

function DeviceNoticeBanner({ notice }: { notice: DeviceNotice }) {
  return (
    <Alert severity={NOTICE_SEVERITY[notice.tone]}>
      <AlertTitle>{notice.title}</AlertTitle>
      {notice.body}
    </Alert>
  );
}

const RESTART_POLL_MS = 1_500;
/** How long a restart is waited on before the page stops asking how it went. */
const RESTART_WAIT_MS = 60_000;

/**
 * How the device took up the restart it was asked for: read until it says,
 * as a recheck is. A device run by hand refuses, saying why.
 */
async function restartOutcome(
  controllerId: string,
  name: string,
  operationId: string,
): Promise<Exclude<OperationOutcome, { state: "pending" }>> {
  const deadline = Date.now() + RESTART_WAIT_MS;
  for (;;) {
    const outcome = await operationOutcome(controllerId, operationId, {
      expired: `${name} did not restart in time. Is it online?`,
      failed: `${name} could not restart.`,
    });
    if (outcome.state !== "pending") return outcome;
    if (Date.now() >= deadline) return { state: "failed", message: `${name} has not taken up the restart yet. Is it online?` };
    await new Promise((resolve) => setTimeout(resolve, RESTART_POLL_MS));
  }
}

/** A page's word to the person on what it did: done, or why not. */
export interface Notice {
  severity: "success" | "warning" | "error";
  text: string;
}

/**
 * The devices list's and a device's page's way to Switch from the browser:
 * the web's wording, rename (the person's own devices), remove (theirs, or
 * anyone's to an admin), restart, opening a device or an agent. Returns the
 * host and the dialogs it opens, for the page to draw.
 */
export function useWebDevicesHost({
  userId,
  devices,
  label,
  showOwner,
  setNotice,
  refresh,
  onRemoved,
}: {
  userId: string;
  devices: WebDevice[] | undefined;
  label: (provider: string) => string;
  showOwner: boolean;
  setNotice: (notice: Notice) => void;
  refresh: () => Promise<void>;
  onRemoved: (() => void) | null;
}): { host: DevicesHost; dialogs: ReactNode } {
  const navigate = useNavigate();
  const [editing, setEditing] = useState<Controller | null>(null);
  const [removing, setRemoving] = useState<WebDevice | null>(null);
  const [removeOpen, setRemoveOpen] = useState(false);
  const [restarting, setRestarting] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const find = (machine: DeviceDetail) => devices?.find((each) => each.detail.id === machine.id);

  const words: DeviceWords = useMemo(
    () => ({ machineWord: "device", switchLost: "Switch", loginsRow: "Takes logins", providerName: label }),
    [label],
  );

  const host: DevicesHost = {
    words,
    useDeviceActions(machine: DeviceDetail) {
      const device = find(machine);
      const row = device?.row ?? null;
      const live = machine.state !== "revoked";
      return {
        renamable: live && device?.controller != null && (row?.can_edit ?? device.controller.can_edit) && !machine.cloud,
        removable: live && row !== null && row.can_remove,
        // Hidden only where the device says it runs by hand; one too old to say either way keeps the button.
        restartable:
          live && row !== null && row.can_recheck && !machine.cloud && device?.controller?.can_restart !== false,
        restarting: restarting === machine.id,
        restartRefusal: unreachable(machine.name, machine.state),
        rename: () => {
          if (device?.controller) setEditing(device.controller);
        },
        remove: () => {
          if (!device) return;
          setRemoving(device);
          setRemoveOpen(true);
        },
        restart: async () => {
          setRestarting(machine.id);
          try {
            const operation = await managementClient.createOperation({
              controller_id: machine.id,
              agent_id: null,
              kind: "controller.restart",
              params: {},
            });
            const outcome = await restartOutcome(machine.id, machine.name, operation.id);
            setNotice(
              outcome.state === "succeeded"
                ? { severity: "success", text: `${machine.name} is restarting. Its agents come back with it.` }
                : { severity: "error", text: outcome.message },
            );
          } catch (err) {
            setNotice({ severity: "error", text: errorMessage(err) });
          } finally {
            setRestarting(null);
          }
        },
        error: null,
      };
    },
    openDevice: (machine) => navigate(devicePath(machine.id)),
    ownerOf: showOwner ? (machine) => find(machine)?.owner ?? null : null,
    openAgent: (agent) => navigate(agentPath(agent.agentId)),
    moveAgent: null,
    newAgent: null,
    AgentAvatar: DeviceAgentPicture,
    Notice: DeviceNoticeBanner,
    cloudUpdate: (machine) => {
      const cloud = find(machine)?.cloud;
      if (!cloud?.version) return null;
      return {
        version: cloud.version,
        sleeping: cloud.sleeping,
        start: (request) => updateCloudMachine(cloud.machine_id, request),
        onChanged: () => void refresh(),
        notify: setToast,
      };
    },
  };

  const removingRow = removing?.row ?? null;
  const removingOthers = removingRow !== null && removingRow.owner_id !== userId;
  const removingReach = removing ? unreachable(removing.detail.name, removing.detail.state) : null;
  const agentsTotal = removingRow?.agents_total ?? 0;

  const dialogs = (
    <>
      <SuccessSnackbar message={toast} onClose={() => setToast(null)} />
      <EditMachineDialog
        machine={editing}
        onClose={() => setEditing(null)}
        onSaved={(saved) => {
          setNotice({ severity: "success", text: `Saved ${saved.name}.` });
          void refresh();
        }}
      />
      <ConfirmDialog
        open={removeOpen}
        title="Remove device"
        tone="destructive"
        confirmLabel="Remove"
        description={
          removing && (
            <>
              {removingOthers ? `${removing.owner}'s device ` : ""}
              {removing.detail.name} stops running agents and can't reconnect to Switch.{" "}
              {agentsTotal === 0
                ? "No agents are placed on it."
                : agentsTotal === 1
                  ? "The agent on it stops, and runs again once it's put on another device."
                  : `The ${agentsTotal} agents on it stop, and run again once they're put on another device.`}{" "}
              {removingReach && `${removingReach} It finds out when it next connects. `}
              This can't be undone.
            </>
          )
        }
        onClose={() => setRemoveOpen(false)}
        onConfirm={async () => {
          if (!removing) return;
          try {
            await managementClient.revokeController(removing.detail.id);
          } finally {
            void refresh();
          }
          setNotice({ severity: "success", text: `Removed ${removing.detail.name}.` });
          onRemoved?.();
        }}
      />
    </>
  );

  return { host, dialogs };
}

function DeviceAgentPicture({ agent, size }: { agent: DeviceAgent; size: number }) {
  const settings = useQuery({ queryKey: ["avatar-settings"], queryFn: loadAvatarSettings, staleTime: Infinity });
  return (
    <AgentPicture
      name={agent.name}
      iconUrl={agent.iconUrl}
      size={size}
      thirdParty={settings.data?.third_party_avatars_enabled ?? null}
    />
  );
}
