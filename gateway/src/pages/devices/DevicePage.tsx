import "@switch-console/chat-ui/theme.css";
import { Alert, Box, CircularProgress, Stack } from "@mui/material";
import { Card } from "@switch-console/chat-ui/components/detail-card";
import { CloudUpdateSection } from "@switch-console/chat-ui/components/cloud-update";
import { DeviceDetails } from "@switch-console/chat-ui/components/device-details";
import { type MachineProviderRow, MachineProvidersTable } from "@switch-console/chat-ui/components/machine-providers";
import type { DeviceCloudUpdate, DeviceDetail } from "@switch-console/chat-ui/contracts/devices";
import { type MachineAction, machinePresentation } from "@switch-console/chat-ui/model/cloud-machine-state";
import { failureText } from "@switch-console/switch-client/model/failures";
import type { ProviderSupport } from "@switch-console/chat-ui/model/provider-catalogue";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { Button } from "@switch-console/chat-ui/primitives/button";
import { TonePill } from "@switch-console/chat-ui/primitives/tone-pill";
import { QueryClientProvider } from "@tanstack/react-query";
import { ChevronLeft } from "lucide-react";
import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { useAuth } from "../../data/AuthContext";
import { ADDITIONAL_AGENT_PROVIDERS } from "../../data/featureFlags";
import { providerSupport } from "../../data/management";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import { managementClient } from "../../data/clients";
import { listScopeOf } from "../../data/listScope";
import { absoluteTitle, formatRelative } from "../../theme/format";
import { DeviceProviders, providersQueryClient } from "../ai-providers/DeviceProviders";
import { ProviderIcon } from "../get-started/ProviderIcon";
import { type Notice, type WebDevice, useDevicesData, useWebDevicesHost } from "./webDevices";

/** One device's page: Switch Console's, read and acted on through the browser's sign-in. */
export default function DevicePage() {
  const { session, capabilities } = useAuth();
  const { deviceId } = useParams();
  const tenant = session?.tenant;
  if (!session || !tenant || deviceId === undefined) return <CircularProgress />;
  return (
    <QueryClientProvider client={providersQueryClient}>
      <Device
        deviceId={deviceId}
        showOwner={listScopeOf(capabilities) === "workspace"}
        signedInWarnings={capabilities.features[ADDITIONAL_AGENT_PROVIDERS]}
        user={{ id: session.user.id, name: session.user.name }}
      />
    </QueryClientProvider>
  );
}

function Device({
  deviceId,
  showOwner,
  signedInWarnings,
  user,
}: {
  deviceId: string;
  showOwner: boolean;
  /** As `providerRows`: with the experimental providers on. */
  signedInWarnings: boolean;
  user: { id: string; name: string };
}) {
  const navigate = useNavigate();
  const data = useDevicesData(user);
  const [notice, setNotice] = useState<Notice | null>(null);
  const { host, dialogs } = useWebDevicesHost({
    userId: user.id,
    devices: data.devices,
    label: data.label,
    showOwner,
    setNotice,
    refresh: data.refresh,
    onRemoved: () => navigate("/settings/devices"),
  });
  const device = data.devices?.find((each) => each.detail.id === deviceId);

  let body;
  if (data.devices === undefined)
    body =
      data.errors.workspace === null ? (
        <CircularProgress aria-label="Loading the device" />
      ) : (
        <Alert severity="error">Couldn't load the device: {data.errors.workspace}</Alert>
      );
  else if (device === undefined)
    body = <Alert severity="info">This device is no longer one you can see in this workspace.</Alert>;
  else
    body = (
      <div className={SHARED_UI_CLASS}>
        <DeviceDetails
          machine={device.detail}
          managed={{ data: data.agents, isError: false }}
          owner={device.owner}
          host={host}
          cloudMachine={
            device.cloud && (
              <CloudMachinePanel
                machine={device.cloud}
                update={host.cloudUpdate(device.detail)}
                setNotice={setNotice}
                refresh={data.refresh}
              />
            )
          }
          providers={
            <ProvidersCard
              device={device}
              label={data.label}
              support={(provider) => providerSupport(data.providers ?? [], provider)}
              signedInWarnings={signedInWarnings}
            />
          }
          extra={null}
        />
      </div>
    );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0 }}>
      <Box sx={{ mb: 2 }}>
        <Link to="/settings/devices" style={{ display: "inline-flex", alignItems: "center", gap: 4 }}>
          <ChevronLeft size={16} aria-hidden />
          Devices
        </Link>
      </Box>
      <Stack spacing={2} sx={{ mb: 2, "&:empty": { display: "none" } }}>
        {data.devices !== undefined && data.errors.workspace !== null && (
          <Alert severity="warning">
            Couldn't refresh the device: {data.errors.workspace}. This is it as last loaded.
          </Alert>
        )}
        {data.errors.controllers !== null && (
          <Alert severity="warning">
            Couldn't read your own devices in full, so this shows what the workspace's list has: {data.errors.controllers}
          </Alert>
        )}
        {data.errors.providers !== null && <Alert severity="warning">{data.errors.providers}</Alert>}
        {notice && notice.severity !== "success" && (
          <Alert severity={notice.severity} onClose={() => setNotice(null)}>
            {notice.text}
          </Alert>
        )}
      </Stack>
      {body}
      {dialogs}
      <SuccessSnackbar message={notice?.severity === "success" ? notice.text : null} onClose={() => setNotice(null)} />
    </Box>
  );
}

/**
 * The device's AI providers: the person's own device's with Sign in and
 * Recheck, as on AI providers; anyone else's as it reported them, for an
 * admin to read.
 */
function ProvidersCard({
  device,
  label,
  support,
  signedInWarnings,
}: {
  device: WebDevice;
  label: (provider: string) => string;
  support: (provider: string) => ProviderSupport;
  signedInWarnings: boolean;
}) {
  if (device.controller)
    return (
      <Card title="AI providers">
        <DeviceProviders device={device.controller} label={label} support={support} signedInWarnings={signedInWarnings} />
      </Card>
    );
  return (
    <Card title="AI providers" subtitle={`Only ${device.owner} can sign in to its providers or recheck them.`}>
      <MachineProvidersTable
        machineName={device.detail.name}
        rows={reportedRows(device.detail, label)}
        host={{
          queryKey: ["device-providers", device.detail.id],
          recheck: () => Promise.reject(new Error("Only the device's owner can recheck its providers.")),
          recheckOutcome: () => Promise.reject(new Error("Only the device's owner can recheck its providers.")),
          giveLogin: () => null,
          failureText,
        }}
        access={{ kind: "online" }}
      />
    </Card>
  );
}

/** Each provider someone else's device reported, as the shared table shows it, with nothing to do to it. */
export function reportedRows(device: DeviceDetail, label: (provider: string) => string): MachineProviderRow[] {
  return device.providers.map((provider) => {
    const installed = provider.problem !== "not installed";
    return {
      provider: provider.provider,
      name: label(provider.provider),
      icon: <ProviderIcon provider={provider.provider} size={14} />,
      installed,
      version: provider.version,
      signIn: {
        tone: provider.ready ? "ok" : provider.problem === "sign-in not checked yet" ? "idle" : "warning",
        label: provider.ready ? "Signed in" : `${(provider.problem ?? "not ready").charAt(0).toUpperCase()}${(provider.problem ?? "not ready").slice(1)}`,
        detail: provider.detail,
      },
      source:
        installed && provider.ready && provider.authSource
          ? provider.authSource === "sealed"
            ? "Given through Switch"
            : "On the device"
          : null,
      checked: provider.checkedAt
        ? { label: formatRelative(provider.checkedAt), title: absoluteTitle(provider.checkedAt) }
        : null,
      canGive: false,
      givesOwnLogin: false,
      canRecheck: false,
      canRemove: false,
      removesGivenOnly: false,
    };
  });
}

const CLOUD_ACTIONS: Record<MachineAction, { label: string; done: string }> = {
  stop: { label: "Stop", done: "Stopping your cloud device." },
  start: { label: "Start", done: "Starting your cloud device." },
  retry: { label: "Retry", done: "Retrying your cloud device." },
};

/**
 * The person's Switch Cloud device as Switch runs it: what it is doing, its
 * disk, stopping, starting or retrying it, and its version and updating it.
 * One change at a time: another sent before it answers would name the
 * revision it had before, and be refused.
 */
function CloudMachinePanel({
  machine,
  update,
  setNotice,
  refresh,
}: {
  machine: CloudMachine;
  /** Its version and updating it; null where its server says nothing of its version. */
  update: DeviceCloudUpdate | null;
  setNotice: (notice: Notice) => void;
  refresh: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const { session } = useAuth();
  const workspace = session?.tenant?.name ?? null;
  const shown = machinePresentation(machine, Date.now());
  // While it restarts onto a new version it is neither stopped nor started by hand.
  const restarting = machine.version?.update?.state === "restarting" || machine.version?.update?.state === "starting";
  const act = async (action: MachineAction) => {
    setBusy(true);
    try {
      await managementClient.cloudMachineLifecycle(machine.machine_id, action, machine.revision);
      setNotice({ severity: "success", text: CLOUD_ACTIONS[action].done });
    } catch (err) {
      setNotice({ severity: "error", text: failureText(err, "Couldn't change your cloud device.") });
    } finally {
      setBusy(false);
      void refresh();
    }
  };
  return (
    <Card title="Switch Cloud">
      <div className="flex items-start gap-3">
        <div className="min-w-0 flex-1 space-y-1 text-[13px]">
          {restarting ? (
            <TonePill tone="warning" label="Updating" />
          ) : (
            <TonePill
              tone={shown.problem ? "warning" : shown.label === "Ready" ? "ok" : "idle"}
              label={shown.label}
              title={shown.problem ?? undefined}
            />
          )}
          {shown.problem && <p className="text-foreground-warning">{shown.problem}</p>}
          {/* Each workspace has its own cloud device: say whose this one is. */}
          {workspace && (
            <p className="text-[var(--fg-dim)]">
              This cloud device belongs to {workspace}. Its files stay in this workspace.
            </p>
          )}
          {shown.disk && (
            <p className="text-[var(--fg-dim)]">
              Disk {shown.disk.usedPercent}% used{shown.disk.low ? ", running low" : ""}
            </p>
          )}
        </div>
        <div className="flex shrink-0 gap-2">
          {shown.actions.map((action) => (
            <Button
              key={action}
              size="sm"
              variant="outline"
              disabled={busy || restarting}
              title={
                busy
                  ? "Waiting for your cloud device to answer."
                  : restarting
                    ? "Your cloud device is updating. This takes about a minute."
                    : undefined
              }
              onClick={() => void act(action)}
            >
              {CLOUD_ACTIONS[action].label}
            </Button>
          ))}
        </div>
      </div>
      {update && (
        <div className="mt-4">
          <CloudUpdateSection {...update} layout="panel" />
        </div>
      )}
    </Card>
  );
}
