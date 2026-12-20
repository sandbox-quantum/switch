import { Alert, Box, Button, CircularProgress, Stack } from "@mui/material";
import {
  type DeviceFilter,
  DevicesGrid,
  DevicesHeader,
  shownFilter,
} from "@switch-console/chat-ui/components/devices-settings";
import type { MachineCategory } from "@switch-console/chat-ui/model/device-state";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { Navigate, useSearchParams } from "react-router";
import PageBanner from "../../components/PageBanner";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { useAuth } from "../../data/AuthContext";
import type { Capabilities } from "../../data/capabilities";
import { providersQueryClient } from "../ai-providers/DeviceProviders";
import AddMachineDialog from "../machines/AddMachineDialog";
import { type Notice, devicePath, useDevicesData, useWebDevicesHost } from "./webDevices";

/** The person's own devices in the workspace, whatever their role. The
 *  devices are Switch Console's list, each opening its own page. */
export default function DevicesPage() {
  const { session, capabilities } = useAuth();
  const tenant = session?.tenant;
  if (!session || !tenant) return <CircularProgress />;

  return (
    <QueryClientProvider client={providersQueryClient}>
      <Devices
        user={{ id: session.user.id, name: session.user.name }}
        workspace={tenant.name}
        capabilities={capabilities}
      />
    </QueryClientProvider>
  );
}

function Devices({
  user,
  workspace,
  capabilities,
}: {
  user: { id: string; name: string };
  workspace: string;
  capabilities: Capabilities;
}) {
  const [params] = useSearchParams();
  const data = useDevicesData(user);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [filter, setFilter] = useState<DeviceFilter>("all");
  const categories: MachineCategory[] = capabilities.features.hosted_agents ? ["cloud", "computer"] : ["computer"];
  const { refresh, label } = data;
  const { host, dialogs } = useWebDevicesHost({
    userId: user.id,
    devices: data.devices,
    label,
    showOwner: false,
    setNotice,
    refresh,
    onRemoved: null,
  });

  const deepLink = params.get("device");
  if (deepLink) return <Navigate to={devicePath(deepLink)} replace />;

  const loadError = data.errors.workspace;

  let body: ReactNode;
  if (data.devices === undefined || data.agents === undefined) {
    body =
      loadError === null ? (
        <CircularProgress aria-label="Loading devices" />
      ) : (
        <Alert
          severity="error"
          action={
            <Button color="inherit" size="small" onClick={() => void refresh()}>
              Retry
            </Button>
          }
        >
          Couldn't load the devices: {loadError}
        </Alert>
      );
  } else {
    body = (
      <div className={SHARED_UI_CLASS}>
        <DevicesGrid
          machines={data.devices.map((device) => device.detail)}
          managed={{ data: data.agents, isError: false }}
          filter={shownFilter(filter, categories)}
          notices={null}
          emptyText={{
            none: `You have no devices in ${workspace} yet. Add one to start running agents.`,
            category: (category) =>
              category === "cloud"
                ? "Your Switch Cloud device shows here once you create an agent with Switch Cloud as its run location."
                : "A computer joins once it is enrolled with Add device.",
          }}
          host={host}
        />
      </div>
    );
  }

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0 }}>
      <div className={SHARED_UI_CLASS}>
        <DevicesHeader
          description={`Devices that host your agents in ${workspace}.`}
          categories={categories}
          filter={filter}
          onFilterChange={setFilter}
          onAddDevice={() => setAddOpen(true)}
        />
      </div>

      <Stack spacing={2} sx={{ my: 2, "&:empty": { display: "none" } }}>
        {data.devices !== undefined && loadError !== null && (
          <PageBanner
            tone="warning"
            action={
              <Button color="inherit" size="small" onClick={() => void refresh()}>
                Retry
              </Button>
            }
          >
            Couldn't refresh the devices: {loadError}. This is the list as last loaded.
          </PageBanner>
        )}
        {data.errors.controllers !== null && (
          <PageBanner tone="warning">Couldn't read your own devices in full, so they show as the list has them: {data.errors.controllers}</PageBanner>
        )}
        {data.errors.cloud !== null && (
          <PageBanner tone="warning">Couldn't read your cloud device, so it may be missing: {data.errors.cloud}</PageBanner>
        )}
        {data.errors.providers !== null && <PageBanner tone="warning">{data.errors.providers}</PageBanner>}
        {notice && notice.severity !== "success" && (
          <Alert severity={notice.severity} onClose={() => setNotice(null)}>
            {notice.text}
          </Alert>
        )}
      </Stack>

      {body}

      <AddMachineDialog open={addOpen} onClose={() => setAddOpen(false)} />

      {dialogs}

      <SuccessSnackbar
        message={notice?.severity === "success" ? notice.text : null}
        onClose={() => setNotice(null)}
      />
    </Box>
  );
}
