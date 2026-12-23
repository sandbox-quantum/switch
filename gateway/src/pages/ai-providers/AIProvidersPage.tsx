import { Alert, Box, Button, Card, CircularProgress, Stack, Typography } from "@mui/material";
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { MACHINE_REST_BADGE, cloudRest, deviceRest } from "@switch-console/chat-ui/model/cloud-machine-state";
import { supportWithFlag } from "@switch-console/chat-ui/model/provider-catalogue";
import { Link as RouterLink } from "react-router";
import PageBanner from "../../components/PageBanner";
import PageHeader from "../../components/PageHeader";
import { useAuth } from "../../data/AuthContext";
import { ADDITIONAL_AGENT_PROVIDERS } from "../../data/featureFlags";
import { providerLabel, providerSupport } from "../../data/management";
import type { CloudMachine } from "@switch-console/switch-client/contracts/cloud-machines";
import { managementClient } from "../../data/clients";
import { fetchHostedMachines } from "../get-started/onboarding";
import { GET_STARTED } from "../get-started/paths";
import { DeviceProviders, PROVIDERS_KEY, deviceName, providersQueryClient, useOwnDevices } from "./DeviceProviders";

const listProviders = () => managementClient.providers();

const STATE: Record<string, string> = {
  online: "Online",
  offline: "Offline",
  unknown: "Never connected",
};

/**
 * Switch Cloud asleep or waking, said instead of Offline: it is not broken,
 * and the person being here wakes it (`CloudWarmUp`). Null when it is neither.
 */
export function cloudRestLabel(machine: CloudMachine | undefined): string | null {
  // The same rule as Switch Console's sidebar (`cloudRest`).
  const rest = cloudRest(machine, Date.now());
  if (rest === "asleep") return "Asleep · it wakes as soon as you are back";
  if (rest === "waking") return "Waking up · back in about half a minute";
  return null;
}

/** The person's devices, each with its AI providers: where they connect a
 *  provider account to a device, as Switch Console does for a machine. */
export default function AIProvidersPage() {
  return (
    <QueryClientProvider client={providersQueryClient}>
      <AIProviders />
    </QueryClientProvider>
  );
}

function AIProviders() {
  const { capabilities } = useAuth();
  const signedInWarnings = capabilities.features[ADDITIONAL_AGENT_PROVIDERS];
  const additionalProviders = capabilities.features[ADDITIONAL_AGENT_PROVIDERS] === true;
  const devices = useOwnDevices();
  const providers = useQuery({ queryKey: [...PROVIDERS_KEY, "list"], queryFn: listProviders });
  const hosted = useQuery({
    queryKey: [...PROVIDERS_KEY, "hosted"],
    queryFn: fetchHostedMachines,
    // While it sleeps or wakes, so the card follows it back to Online.
    refetchInterval: (query) =>
      query.state.data?.machines.some((machine) => cloudRestLabel(machine) !== null) ? 5000 : false,
  });
  const restLabel = (deviceId: string) =>
    cloudRestLabel(hosted.data?.machines.find((machine) => machine.controller_id === deviceId));
  const label = (provider: string) => providerLabel(providers.data ?? [], provider);
  const support = (provider: string) =>
    supportWithFlag(providerSupport(providers.data ?? [], provider), additionalProviders);
  const offered = (providers.data ?? []).map((provider) => provider.id);
  const list = devices.data ?? [];
  const cloudToSetUp = hosted.data?.available === true && !list.some((device) => device.kind === "ec2");
  const now = Date.now();

  let body;
  if (devices.isPending) body = <CircularProgress aria-label="Loading your devices" />;
  else if (devices.isError && list.length === 0)
    body = (
      <Alert
        severity="error"
        action={
          <Button color="inherit" size="small" onClick={() => void devices.refetch()}>
            Retry
          </Button>
        }
      >
        Couldn't load your devices: {devices.error.message}
      </Alert>
    );
  else
    body = (
      <Stack spacing={2}>
        {list.length === 0 && !cloudToSetUp && (
          <Card variant="outlined" sx={{ borderRadius: "16px", px: 3, py: 4 }}>
            <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
              You have no devices yet
            </Typography>
            <Typography variant="body2" sx={{ color: "text.secondary", mb: 1.5 }}>
              Add a computer that runs your agents, then connect its AI providers here.
            </Typography>
            <Button variant="outlined" component={RouterLink} to="/settings/devices">
              Go to Devices
            </Button>
          </Card>
        )}
        {list.map((device) => {
          const rest = deviceRest(device, hosted.data?.machines, now);
          const shown =
            (device.state !== "online" && restLabel(device.id)) ||
            (rest ? MACHINE_REST_BADGE[rest].label : (STATE[device.state] ?? device.state));
          return (
            <Card key={device.id} variant="outlined" sx={{ borderRadius: "16px", p: 2.5 }}>
              <Stack direction="row" spacing={1.5} sx={{ alignItems: "baseline", mb: 1.5 }}>
                <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600 }}>
                  {deviceName(device)}
                </Typography>
                <Typography
                  variant="body2"
                  title={rest ? MACHINE_REST_BADGE[rest].title : undefined}
                  sx={{ color: "text.secondary" }}
                >
                  {shown}
                </Typography>
              </Stack>
              <DeviceProviders
                device={device}
                label={label}
                support={support}
                signedInWarnings={signedInWarnings}
                additionalProviders={additionalProviders}
                offered={offered}
              />
            </Card>
          );
        })}
        {cloudToSetUp && (
          <Card variant="outlined" sx={{ borderRadius: "16px", p: 2.5 }}>
            <Typography variant="subtitle1" component="h2" sx={{ fontWeight: 600 }}>
              Switch Cloud
            </Typography>
            <Typography variant="body2" sx={{ color: "text.secondary", mb: 1.5 }}>
              Your Switch Cloud device isn't set up yet. Set it up, then connect an AI provider to it here.
            </Typography>
            <Button variant="outlined" component={RouterLink} to={GET_STARTED}>
              Set up Switch Cloud
            </Button>
          </Card>
        )}
      </Stack>
    );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1, minHeight: 0 }}>
      <PageHeader
        sx={{ mb: 3 }}
        title={<Typography variant="h5">AI providers</Typography>}
        description={
          <Typography variant="body2" sx={{ color: "text.secondary", mt: 1 }}>
            Connect your AI provider accounts to your devices, so the agents there can use them. A login you give is
            sealed in this browser for that one device: Switch only passes it on.
          </Typography>
        }
      />
      <Stack spacing={2} sx={{ mb: 2, "&:empty": { display: "none" } }}>
        {devices.isError && list.length > 0 && (
          <PageBanner tone="warning">
            Couldn't refresh your devices: {devices.error.message}. This is the list as last loaded.
          </PageBanner>
        )}
        {providers.isError && (
          <PageBanner tone="warning">
            Couldn't load the names of the AI providers, so they show by id: {providers.error.message}
          </PageBanner>
        )}
        {hosted.isError && (
          <PageBanner tone="warning">
            Couldn't check for Switch Cloud, so it may be missing: {hosted.error.message}
          </PageBanner>
        )}
      </Stack>
      {body}
    </Box>
  );
}
