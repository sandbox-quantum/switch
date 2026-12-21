import "@switch-console/chat-ui/theme.css";
import { AddressingPolicyControl } from "@switch-console/chat-ui/components/addressing-policy-control";
import {
  type NewAgentDevice,
  NewAgentDialog as SharedNewAgentDialog,
  type NewAgentHost,
} from "@switch-console/chat-ui/components/new-agent-dialog";
import {
  boxModelLogins,
  boxModelLoginsOffered,
  fittingBoxLogins,
  ownLogins,
  type ListedLogin,
} from "@switch-console/chat-ui/model/box-model-logins";
import { deviceRest } from "@switch-console/chat-ui/model/cloud-machine-state";
import { NO_PROVIDER_PERMISSIONS, type NewAgentFormState } from "@switch-console/chat-ui/model/new-agent-form";
import { defaultAgentPolicy } from "@switch-console/chat-ui/model/owner-policy";
import {
  cloudSupportOn,
  keptOffCloud,
  type ProviderSupport,
  providerReportSettled,
  supportWithFlag,
} from "@switch-console/chat-ui/model/provider-catalogue";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { Dialog, DialogContent } from "@switch-console/chat-ui/primitives/dialog";
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router";
import AgentIconPicker from "../../components/AgentIconPicker";
import { closeUnlessBusy } from "../../components/closeUnlessBusy";
import { AGENT_NAME_PATTERN, slugifyAgentName } from "../../data/agentNames";
import { agentPath } from "../../data/agentPaths";
import { agentDirectory } from "../../data/clients";
import { useAuth } from "../../data/AuthContext";
import { ADDITIONAL_AGENT_PROVIDERS } from "../../data/featureFlags";
import {
  fetchListedLogins,
  providerAutoModeUnreviewed,
  providerNewAgentAutoApprove,
  providerSupport,
  providerHasAutoMode,
} from "../../data/management";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import type { Controller } from "@switch-console/switch-client/contracts/management";
import { managementClient } from "../../data/clients";
import {
  DeviceLoginForm,
  PROVIDERS_KEY,
  REFRESH_MS,
  deviceName,
  loginOffered,
  providerReport,
  providersQueryClient,
  useOwnDevices,
} from "../ai-providers/DeviceProviders";
import {
  ensureCloudMachine,
  fetchHostedMachines,
  needsWaking,
  wakeCloudMachine,
} from "../get-started/onboarding";
import { ConsoleHint } from "../get-started/ConsoleHint";
import { ProviderIcon } from "../get-started/ProviderIcon";
import { WEB_SERVER_ID } from "../chats/webServer";
import AddMachineDialog from "../machines/AddMachineDialog";
import { useAddressingChoices } from "./addressingChoices";

const listProviders = () => managementClient.providers();

const loadAvatarSettings = () => agentDirectory.avatarSettings();
const listAgentEntries = () => agentDirectory.listEntries();

/** Who can talk to the agent: the control the agent's settings use, with its rule editor. */
function AddressingChoice({ form, onOpenMessagingApps }: { form: NewAgentFormState; onOpenMessagingApps: () => void }) {
  const { loadErrors, rooms, roomGroups, users, agents, unlinkedApps } = useAddressingChoices(true);
  return (
    <>
      <AddressingPolicyControl
        value={form.addressingPolicy}
        onChange={form.setAddressingPolicy}
        ownedByViewer
        rooms={rooms}
        roomGroups={roomGroups}
        users={users}
        agents={agents}
        unlinkedApps={unlinkedApps}
        onOpenMessagingApps={onOpenMessagingApps}
        inlineLabel={null}
        notice={null}
        // The agent is created for whoever creates it, and its owner may let anyone in.
        canWiden
        suggestedIndex={null}
      />
      {loadErrors.map((message) => (
        <span key={message} role="alert" className="text-xs text-destructive">
          {message}
        </span>
      ))}
    </>
  );
}

/**
 * A device as the form lists it; `cloudMachine` is the person's own, which
 * says whether it rests. `logins`: the logins Switch holds for a Switch Cloud
 * box offered model logins, so a provider says which of its model logins it
 * would use; null where none are offered.
 */
function deviceOf(
  device: Controller,
  cloudMachine: CloudMachine | null,
  now: number,
  logins: { listed: readonly ListedLogin[]; support: (provider: string) => ProviderSupport } | null,
): NewAgentDevice {
  const cloud = device.kind === "ec2";
  const own = logins ? ownLogins(logins.listed) : [];
  const boxLogins = logins ? boxModelLogins(logins.listed) : [];
  return {
    id: device.id,
    name: deviceName(device),
    cloud,
    online: device.state === "online",
    rest: cloudMachine ? deviceRest(device, [cloudMachine], now) : null,
    tag: cloud ? "cloud" : device.kind === "console" ? "Switch Console" : "computer",
    icon: cloud ? "cloud" : "server",
    os: device.platform?.os ?? null,
    workspacesDir: device.workspaces_dir ?? null,
    acceptsLogins: Boolean(device.public_key),
    providers: (device.status?.providers ?? []).map(providerReport),
    providersSettled: providerReportSettled(
      device.connection?.connected_at ?? null,
      device.status?.observed_at ?? null,
    ),
    ...(logins
      ? {
          modelLoginsFor: (provider: string) =>
            fittingBoxLogins(logins.support(provider), boxLogins, own.includes(provider)),
        }
      : {}),
  };
}

/** Where else agents can run than the person's Switch Cloud device. */
function CloudNote({ onAddDevice }: { onAddDevice: () => void }) {
  return (
    <div className="flex flex-col gap-1">
      <ConsoleHint lead={null} />
      <p className="text-xs text-foreground-muted">
        To run agents on any device, use{" "}
        <button
          type="button"
          onClick={onAddDevice}
          className="cursor-pointer underline underline-offset-2 hover:text-foreground"
        >
          the CLI
        </button>
        .
      </p>
    </div>
  );
}

function WebConfirmButton(props: { type: "button"; onClick: () => void; disabled: boolean; children: ReactNode }) {
  return <Button {...props} />;
}

/**
 * The New agent dialog Switch Console has, on the web: the agent runs on the
 * person's Switch Cloud machine where the server offers one (made and woken
 * here when needed, as Get started does) and they have added no device of
 * their own; with one, they pick Switch Cloud or a device; otherwise one of
 * their devices. It is created through the dashboard's own routes, and opens
 * once it exists. Its note on where else agents run opens Add device in its
 * place.
 */
export function NewAgentDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [guarded, setGuarded] = useState(false);
  const [addingDevice, setAddingDevice] = useState(false);
  const addDevice = () => {
    onClose();
    setAddingDevice(true);
  };
  return (
    <>
      <Dialog
        open={open}
        onOpenChange={closeUnlessBusy(guarded, onClose)}
      >
        <DialogContent className="sm:max-w-2xl">
          {open && (
            <QueryClientProvider client={providersQueryClient}>
              <NewAgent onClose={onClose} setGuarded={setGuarded} onAddDevice={addDevice} />
            </QueryClientProvider>
          )}
        </DialogContent>
      </Dialog>
      <AddMachineDialog open={addingDevice} onClose={() => setAddingDevice(false)} />
    </>
  );
}

function NewAgent({
  onClose,
  setGuarded,
  onAddDevice,
}: {
  onClose: () => void;
  setGuarded: (guarded: boolean) => void;
  onAddDevice: () => void;
}) {
  const navigate = useNavigate();
  const { capabilities } = useAuth();
  const additionalProviders = capabilities.features[ADDITIONAL_AGENT_PROVIDERS] === true;
  const devices = useOwnDevices();
  // The person's Switch Cloud machine, claimed when they have none; null where the server offers none.
  const hosted = useQuery({
    queryKey: [...PROVIDERS_KEY, "hosted-machine"],
    queryFn: async () => {
      const { available, machines } = await fetchHostedMachines();
      if (machines[0]) return machines[0];
      return available ? ensureCloudMachine() : null;
    },
    refetchInterval: REFRESH_MS,
  });
  const cloudMachine = hosted.data ?? null;
  // Switch Cloud is the only place offered until the person adds a device of
  // their own (from Switch Console or the CLI); then they choose, Switch Cloud first.
  const ownDevices = (devices.data ?? []).filter(
    (device) => device.kind !== "ec2" && device.id !== cloudMachine?.controller_id,
  );
  const cloudOnly = cloudMachine !== null && ownDevices.length === 0;
  const [wakeError, setWakeError] = useState<unknown>(null);
  const woken = useRef(false);
  useEffect(() => {
    if (!cloudMachine || woken.current || !needsWaking(cloudMachine)) return;
    woken.current = true;
    wakeCloudMachine(cloudMachine).catch((caught: unknown) => setWakeError(caught));
  }, [cloudMachine]);
  const providers = useQuery({ queryKey: [...PROVIDERS_KEY, "list"], queryFn: listProviders });
  const agents = useQuery({ queryKey: [...PROVIDERS_KEY, "agent-names"], queryFn: listAgentEntries });
  const avatars = useQuery({ queryKey: [...PROVIDERS_KEY, "avatars"], queryFn: loadAvatarSettings });
  const thirdParty = avatars.data?.third_party_avatars_enabled ?? null;
  const controllers = (devices.data ?? [])
    .filter((device) => !cloudOnly || device.id === cloudMachine?.controller_id)
    .sort((a, b) => Number(b.id === cloudMachine?.controller_id) - Number(a.id === cloudMachine?.controller_id));
  const providerName = (id: string) => providers.data?.find((each) => each.id === id)?.label ?? id;
  const supportOf = (id: string) => supportWithFlag(providerSupport(providers.data ?? [], id), additionalProviders);
  // The person's Switch Cloud box, where it takes model logins: its logins, so New agent says which it uses.
  const modelLoginBox = controllers.find((device) =>
    boxModelLoginsOffered({
      flag: additionalProviders,
      cloud: device.kind === "ec2",
      takesModelLogins: device.model_logins,
    }),
  );
  const boxLogins = useQuery({
    queryKey: [...PROVIDERS_KEY, "given-logins", modelLoginBox?.id],
    queryFn: () => fetchListedLogins(modelLoginBox!.id),
    enabled: modelLoginBox !== undefined,
    refetchInterval: REFRESH_MS,
  });
  const loginsOf = (device: Controller) =>
    device.id === modelLoginBox?.id && boxLogins.data
      ? {
          listed: boxLogins.data,
          support: (id: string) => cloudSupportOn(supportOf(id), { antigravityVertex: device.antigravity_vertex }),
        }
      : null;

  const host: NewAgentHost = {
    serverId: WEB_SERVER_ID,
    cloudOnly,
    cloudNote: <CloudNote onAddDevice={onAddDevice} />,
    devices:
      devices.data && (!cloudOnly || cloudMachine)
        ? controllers.map((device) => deviceOf(device, cloudMachine, Date.now(), loginsOf(device)))
        : undefined,
    devicesError: wakeError ?? hosted.error ?? devices.error,
    providers: providers.data?.map((each) => ({ id: each.id, name: each.label, fields: each.advanced_fields })),
    providersError: providers.error,
    keptOffCloud: (provider) => keptOffCloud(providerSupport(providers.data ?? [], provider)),
    takenNames: new Set((agents.data ?? []).map((agent) => agent.name)),
    machineWord: "device",
    takenWhere: "here",
    reportedTo: "Switch",
    formRules: { namePattern: AGENT_NAME_PATTERN, slugify: slugifyAgentName },
    permissionsFor: (provider, cloud) => {
      if (provider === null) return NO_PROVIDER_PERMISSIONS;
      const info = providers.data?.find((each) => each.id === provider);
      const supportsAutoMode = providerHasAutoMode(info);
      const unreviewed = providerAutoModeUnreviewed(info);
      return {
        autoApprove: providerNewAgentAutoApprove(info, cloud),
        autoMode: supportsAutoMode && !unreviewed,
        supportsAutoMode,
        unreviewedAutoMode: unreviewed ? providerName(provider) : null,
      };
    },
    initialPolicy: defaultAgentPolicy,
    thirdPartyAvatarsEnabled: thirdParty,
    iconPicker: (form) => (
      <AgentIconPicker
        name={form.agentName}
        iconUrl={form.iconUrl}
        onChange={form.setIconUrl}
        size={84}
        disabled={false}
        forNewAgent
      />
    ),
    addressing: (form) => (
      <AddressingChoice
        form={form}
        onOpenMessagingApps={() => {
          onClose();
          navigate("/settings/messaging-apps");
        }}
      />
    ),
    providerIcon: (provider) => <ProviderIcon provider={provider} size={22} />,
    loginOffered: (provider) => loginOffered(supportOf(provider)),
    giveLogin: (device, provider, close) => {
      const controller = controllers.find((each) => each.id === device.id);
      return (
        controller && (
          <DeviceLoginForm
            device={controller}
            provider={provider}
            providerName={providerName(provider)}
            support={supportOf(provider)}
            onClose={close}
            ready={() => Promise.resolve()}
          />
        )
      );
    },
    createAgent: async (request) => {
      const created = await managementClient.createManagedAgent({
        name: request.name,
        description: request.description,
        display_name: request.displayName,
        icon_url: request.iconUrl,
        controller_id: request.deviceId,
        desired_state: "running",
        definition: {
          provider: request.provider,
          model: request.model,
          instructions: request.instructions,
          auto_mode: request.autoMode,
          auto_approve: request.autoApprove,
          directory: request.directory,
          isolation: request.isolation,
          advanced_config: request.advancedConfig,
        },
      });
      return { agentId: created.agent_id };
    },
    finishSetup: async (agentId, { addressingPolicy, canManageAgents }) => {
      // Always set: Switch creates an agent that answers its owner alone.
      await agentDirectory.setAddressingPolicy(agentId, addressingPolicy);
      if (canManageAgents) await agentDirectory.setCanManageAgents(agentId, true);
    },
    openAgent: (agentId) => navigate(agentPath(agentId)),
    startFromTemplate: () => navigate("/templates"),
    addDevice: () => {
      onClose();
      navigate("/settings/devices");
    },
    setCloseGuard: setGuarded,
    onClose,
    ConfirmButton: WebConfirmButton,
  };

  return <SharedNewAgentDialog host={host} />;
}
