import {
  AgentConnectionsTab,
  keepFollowedConnector,
} from "@switch-console/chat-ui/components/agent-connections-tab";
import type { GrantableService } from "@switch-console/chat-ui/contracts/service-grants";
import { failureText } from "@switch-console/chat-ui/model/failures";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocation, useNavigate } from "react-router";
import {
  ApiError,
  fetchGitHubConnection,
  fetchServiceConnections,
  fetchServiceGrants,
  fetchToolLevels,
  OWNER_ONLY_POLICY,
  removeServiceGrant,
  type ServiceConnection,
  type ServiceGrants,
  setServiceGrant,
  updateAgentAddressingPolicy,
} from "../../data/api";
import ConnectorIcon from "../connectors/ConnectorIcon";
import { FixAccessDialog } from "../connectors/GrantReach";
import { GitHubGrantForm } from "./ServiceAccessSection";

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
        return await fetchServiceGrants(agentId);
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
    services.data.find((service) => service.slug === "github")
      ?.server_setup_needed !== true;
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
  const fixingGrant =
    grants.data?.grants.find((grant) => grant.service === fixing) ?? null;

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
        setGrant={async (service, access, resources) => {
          const { warning } = await setServiceGrant(agentId, service, {
            access,
            resources,
          });
          await reread();
          return warning;
        }}
        removeGrant={async (service) => {
          const { warning } = await removeServiceGrant(agentId, service);
          await reread();
          return warning;
        }}
        makeOwnerOnly={async () => {
          await updateAgentAddressingPolicy(agentId, OWNER_ONLY_POLICY);
          onAgentUpdated();
          await reread();
        }}
        openConnectors={() => navigate("/connectors")}
        openConnector={(slug) =>
          navigate(`/connectors/${encodeURIComponent(slug)}`, {
            state: {
              back: {
                label: agentName,
                to: `${location.pathname}${location.search}`,
              },
            },
          })
        }
        reconnectForWrite={(slug) => {
          keepFollowedConnector(agentId, slug);
          navigate(`/connectors/${encodeURIComponent(slug)}`, {
            state: {
              back: {
                label: agentName,
                to: `${location.pathname}${location.search}`,
              },
              raise: true,
            },
          });
        }}
        readToolLevels={fetchToolLevels}
        renderGitHubForm={(form) => (
          <GitHubGrantForm
            backLabel={agentName}
            agentName={agentName}
            github={github.data ?? null}
            githubError={
              github.isError
                ? failureText(
                    github.error,
                    "Could not load your GitHub repositories.",
                  )
                : null
            }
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
