import { AgentConnectionsTab } from "@switch-console/chat-ui/components/agent-connections-tab";
import type { GrantableService } from "@switch-console/chat-ui/contracts/service-grants";
import { failureText } from "@switch-console/switch-client/model/failures";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocation, useNavigate } from "react-router";
import type { ServiceConnection, ServiceGrants } from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "../../data/clients";
import { OWNER_ONLY_POLICY } from "@switch-console/switch-client/contracts/addressing";
import { agentDirectory } from "../../data/clients";
import { ApiError } from "../../data/gatewayCall";
import ConnectorIcon from "../connectors/ConnectorIcon";
import { FixAccessDialog } from "../connectors/GrantReach";
import { GitHubGrantForm } from "./ServiceAccessSection";

const fetchGitHubConnection = (...args: Parameters<typeof connectorsClient.gitHubConnection>) => connectorsClient.gitHubConnection(...args);
const fetchServiceConnections = (...args: Parameters<typeof connectorsClient.serviceConnections>) => connectorsClient.serviceConnections(...args);
const fetchToolLevels = (...args: Parameters<typeof connectorsClient.toolLevels>) => connectorsClient.toolLevels(...args);

/** A service as the shared page reads it: the dashboard calls a working connection active. */
function grantable(service: ServiceConnection): GrantableService {
  return {
    ...service,
    status: service.status === "active" ? "connected" : service.status,
    replaced_by: service.replaced_by ?? [],
    connect_levels: service.connect_levels ?? [],
  };
}

/**
 * An agent's Connectors tab: Switch Console's page, read and changed through
 * the dashboard's API. Someone else's agent's grants are its owner's
 * business, so for them the page shows nothing.
 */
export default function AgentConnectorsTab({
  agentId,
  agentName,
  onAgentUpdated,
}: {
  agentId: string;
  agentName: string;
  onAgentUpdated: () => void;
}) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  const grantsKey = ["agent-service-grants", agentId];
  const grants = useQuery({
    queryKey: grantsKey,
    queryFn: async (): Promise<ServiceGrants | null> => {
      try {
        return await connectorsClient.serviceGrants(agentId);
      } catch (err) {
        if (err instanceof ApiError && err.status === 404) return null;
        throw err;
      }
    },
    retry: false,
  });
  const own = grants.data != null;
  const services = useQuery({
    queryKey: ["service-connections"],
    queryFn: fetchServiceConnections,
    enabled: own,
    retry: false,
  });
  // Until GitHub is set up here the server has no connection to answer with.
  const githubReady =
    services.data !== undefined &&
    services.data.find((service) => service.slug === "github")?.server_setup_needed !== true;
  const github = useQuery({
    queryKey: ["github-connection"],
    queryFn: fetchGitHubConnection,
    enabled: own && githubReady,
    retry: false,
  });
  const reread = () => queryClient.invalidateQueries({ queryKey: grantsKey });
  // The grant being fixed, by its service: the dialog reads it from the
  // grants as they stand, which it reads again as it checks.
  const [fixing, setFixing] = useState<string | null>(null);
  const fixingGrant = grants.data?.grants.find((grant) => grant.service === fixing) ?? null;

  return (
    <>
    <AgentConnectionsTab
      agentId={agentId}
      agentName={agentName}
      cloud={false}
      Icon={ConnectorIcon}
      grants={grants}
      services={{ ...services, data: services.data?.map(grantable) }}
      github={github.data}
      setGrant={async (service, access, resources, destructive) => {
        const { warning } = await connectorsClient.setServiceGrant(agentId, service, {
          access,
          resources,
          ...(destructive
            ? {
                destructive_mode: destructive.mode,
                allowed_destructive_tools: destructive.allowedTools,
              }
            : {}),
        });
        await reread();
        return warning;
      }}
      removeGrant={async (service) => {
        const { warning } = await connectorsClient.removeServiceGrant(agentId, service);
        await reread();
        return warning;
      }}
      makeOwnerOnly={async () => {
        await agentDirectory.setAddressingPolicy(agentId, OWNER_ONLY_POLICY);
        onAgentUpdated();
        await reread();
      }}
      openConnectors={() => navigate("/connectors")}
      openConnector={(slug) =>
        navigate(`/connectors/${encodeURIComponent(slug)}`, {
          state: { back: { label: agentName, to: `${location.pathname}${location.search}` } },
        })
      }
      readToolLevels={fetchToolLevels}
      renderGitHubForm={(form) => (
        <GitHubGrantForm
          backLabel={agentName}
          agentName={agentName}
          github={github.data ?? null}
          githubError={github.isError ? failureText(github.error, "Could not load your GitHub repositories.") : null}
          {...form}
        />
      )}
      fixAccess={(grant) => setFixing(grant.service)}
    />
    {fixingGrant && (
      <FixAccessDialog
        agentId={agentId}
        agentName={agentName}
        grant={fixingGrant}
        onReconnect={null}
        onClose={() => setFixing(null)}
        onChanged={() => void reread()}
      />
    )}
    </>
  );
}
