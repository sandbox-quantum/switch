import { useCallback, useEffect, useState } from "react";
import type {
  Budget,
  CurrentTenant,
  EcosystemGraphData,
  UsageTotal,
} from "@switch-console/switch-client/contracts/workspace";
import { workspaceClient } from "./clients";
import type { ConnectorAppScope, ConnectorApps } from "@switch-console/switch-client/contracts/connectors";
import { connectorsClient } from "./clients";
import type {
  BridgeDetail,
  BridgeTypeInfo,
  ExternalUserSummary,
  InstallablePlatforms,
  InstalledApp,
  LinkedIdentity,
} from "@switch-console/switch-client/contracts/messaging";
import { messagingClient } from "./clients";
import type {
  DocumentSummary,
  PackageDetail,
  PackageDocument,
  PackageReference,
  ReferenceDetail,
  ReferenceTypeDetail,
  ReferenceTypeInfo,
  ResourceRoom,
} from "@switch-console/switch-client/contracts/resources";
import { resourcesClient } from "./clients";
import type { TemplateFilter, TemplateSummary } from "@switch-console/switch-client/contracts/templates";
import { templateLibrary } from "./clients";
import type {
  AgentDetail,
  AgentSummary,
  KnownAgentType,
} from "@switch-console/switch-client/contracts/agents";
import { agentDirectory } from "./clients";
import type { RoomGroupDetail, RoomSummary } from "@switch-console/switch-client/contracts/rooms";
import type { RoomDocument } from "@switch-console/switch-client/contracts/room-settings";
import { roomGroupsClient, roomSettingsClient, roomsClient } from "./clients";
import { ApiError } from "./gatewayCall";

const fetchCurrentTenant = (...args: Parameters<typeof workspaceClient.currentTenant>) => workspaceClient.currentTenant(...args);
const fetchEcosystemGraph = (...args: Parameters<typeof workspaceClient.ecosystemGraph>) => workspaceClient.ecosystemGraph(...args);

const fetchAllExternalUsers = (...args: Parameters<typeof messagingClient.allExternalUsers>) => messagingClient.allExternalUsers(...args);
const fetchBridges = (...args: Parameters<typeof messagingClient.bridges>) => messagingClient.bridges(...args);
const fetchMyIdentities = (...args: Parameters<typeof messagingClient.myIdentities>) => messagingClient.myIdentities(...args);
const fetchBridgeTypes = (...args: Parameters<typeof messagingClient.bridgeTypes>) => messagingClient.bridgeTypes(...args);
const fetchInstallablePlatforms = (...args: Parameters<typeof messagingClient.installablePlatforms>) => messagingClient.installablePlatforms(...args);
const fetchInstalledApps = (...args: Parameters<typeof messagingClient.installedApps>) => messagingClient.installedApps(...args);

const listDocuments = () => resourcesClient.documents();
const listPackages = () => resourcesClient.packages();
const listOwnedReferenceTypes = () => resourcesClient.ownedReferenceTypes();
const listReferenceTypes = () => resourcesClient.referenceTypes();
const listReferences = () => resourcesClient.references();

const listAgentEntries = () => agentDirectory.listEntries();
const listKnownAgentTypes = () => agentDirectory.knownTypes();

export interface UseQueryResult<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  // The status the server refused the load with, so a page can tell "not
  // found" and "not allowed" from a fault; null when it loaded, or when the
  // server never answered. Optional only so a test's stand-in result may
  // leave it out; both hooks here always set it.
  errorStatus?: number | null;
  refetch: () => void;
}

function useQuery<T>(fetcher: () => Promise<T | null>): UseQueryResult<T> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [errorStatus, setErrorStatus] = useState<number | null>(null);
  const [tick, setTick] = useState(0);

  const refetch = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);

    fetcher().then(
      (result) => {
        if (cancelled) return;
        if (result === null) {
          setError("Failed to fetch data");
        } else {
          setData(result);
          setError(null);
        }
        setErrorStatus(null);
        setLoading(false);
      },
      // A fetcher that raises carries the server's own reason; show that.
      (e: unknown) => {
        if (cancelled) return;
        setError(e instanceof Error ? e.message : String(e));
        setErrorStatus(e instanceof ApiError ? e.status : null);
        setLoading(false);
      },
    );

    return () => {
      cancelled = true;
    };
  }, [fetcher, tick]);

  return { data, loading, error, errorStatus, refetch };
}

const listRooms = () => roomsClient.list({ includeArchived: false });

export function useRooms(): UseQueryResult<RoomSummary[]> {
  return useQuery(listRooms);
}

export function useAgents(): UseQueryResult<AgentSummary[]> {
  return useQuery(listAgentEntries);
}

export function useAgent(
  agentId: string | undefined,
): UseQueryResult<AgentDetail> {
  const fetcher = useCallback(
    () => (agentId ? agentDirectory.get(agentId) : Promise.resolve(null)),
    [agentId],
  );
  return useQuery(fetcher);
}

const listRoomGroups = () => roomGroupsClient.list();

export function useRoomGroups(): UseQueryResult<RoomGroupDetail[]> {
  return useQuery(listRoomGroups);
}

export function useBridges(): UseQueryResult<BridgeDetail[]> {
  return useQuery(fetchBridges);
}
/** The accounts linked to the signed-in person, on every connection. */
export function useMyIdentities(): UseQueryResult<LinkedIdentity[]> {
  return useQuery(fetchMyIdentities);
}
export function useBridgeTypes(): UseQueryResult<BridgeTypeInfo[]> {
  return useQuery(fetchBridgeTypes);
}

export function useBridgeUsers(
  bridgeId: string | undefined,
): UseQueryResult<ExternalUserSummary[]> {
  const fetcher = useCallback(
    () => (bridgeId ? messagingClient.bridgeUsers(bridgeId) : Promise.resolve(null)),
    [bridgeId],
  );
  return useQuery(fetcher);
}

export function useAllExternalUsers(): UseQueryResult<ExternalUserSummary[]> {
  return useQuery(fetchAllExternalUsers);
}

// Empty on every deployment that registered no app of its own, which is most
// of them — the page reads that as "there is nothing to install here", not as
// a failure.
export function useInstallablePlatforms(): UseQueryResult<InstallablePlatforms> {
  return useQuery(fetchInstallablePlatforms);
}

export function useInstalledApps(): UseQueryResult<InstalledApp[]> {
  return useQuery(fetchInstalledApps);
}

export function useKnownAgentTypes(): UseQueryResult<KnownAgentType[]> {
  return useQuery(listKnownAgentTypes);
}

/** The connector apps of `scope`: the server's, which only its operator
 * reads, or the current organization's, which only its org admins do. */
export function useConnectorApps(scope: ConnectorAppScope): UseQueryResult<ConnectorApps> {
  const [data, setData] = useState<ConnectorApps | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [errorStatus, setErrorStatus] = useState<number | null>(null);
  const [tick, setTick] = useState(0);
  const refetch = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    connectorsClient.connectorApps(scope).then(
      (result) => {
        if (cancelled) return;
        setData(result);
        setError(null);
        setErrorStatus(null);
        setLoading(false);
      },
      (err: unknown) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : String(err));
        setErrorStatus(err instanceof ApiError ? err.status : null);
        setLoading(false);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [scope, tick]);

  return { data, loading, error, errorStatus, refetch };
}

export function useReferences(): UseQueryResult<ReferenceDetail[]> {
  return useQuery(listReferences);
}

export function useDocuments(): UseQueryResult<DocumentSummary[]> {
  return useQuery(listDocuments);
}

export function useReferenceTypes(): UseQueryResult<ReferenceTypeInfo[]> {
  return useQuery(listReferenceTypes);
}

export function useOwnedReferenceTypes(): UseQueryResult<ReferenceTypeDetail[]> {
  return useQuery(listOwnedReferenceTypes);
}

export function useEcosystemGraph(): UseQueryResult<EcosystemGraphData> {
  return useQuery(fetchEcosystemGraph);
}

export function useRoomDocument(
  roomId: string | undefined,
  documentId: string | undefined,
): UseQueryResult<RoomDocument> {
  const fetcher = useCallback(
    () =>
      roomId && documentId
        ? roomSettingsClient.getDocument(roomId, documentId)
        : Promise.resolve(null),
    [roomId, documentId],
  );
  return useQuery(fetcher);
}

export function useReferenceRooms(
  referenceId: string | undefined,
): UseQueryResult<ResourceRoom[]> {
  const fetcher = useCallback(
    () => (referenceId ? resourcesClient.rooms("references", referenceId) : Promise.resolve(null)),
    [referenceId],
  );
  return useQuery(fetcher);
}

export function useDocumentRooms(
  documentId: string | undefined,
): UseQueryResult<ResourceRoom[]> {
  const fetcher = useCallback(
    () => (documentId ? resourcesClient.rooms("documents", documentId) : Promise.resolve(null)),
    [documentId],
  );
  return useQuery(fetcher);
}

export function usePackages(): UseQueryResult<PackageDetail[]> {
  return useQuery(listPackages);
}

export function usePackage(
  packageId: string | undefined,
): UseQueryResult<PackageDetail> {
  const fetcher = useCallback(
    () => (packageId ? resourcesClient.getPackage(packageId) : Promise.resolve(null)),
    [packageId],
  );
  return useQuery(fetcher);
}

export function usePackageRooms(
  packageId: string | undefined,
): UseQueryResult<ResourceRoom[]> {
  const fetcher = useCallback(
    () => (packageId ? resourcesClient.rooms("packages", packageId) : Promise.resolve(null)),
    [packageId],
  );
  return useQuery(fetcher);
}

export function usePackageReferences(
  packageId: string | undefined,
): UseQueryResult<PackageReference[]> {
  const fetcher = useCallback(
    () => (packageId ? resourcesClient.packageReferences(packageId) : Promise.resolve(null)),
    [packageId],
  );
  return useQuery(fetcher);
}

export function usePackageDocuments(
  packageId: string | undefined,
): UseQueryResult<PackageDocument[]> {
  const fetcher = useCallback(
    () => (packageId ? resourcesClient.packageDocuments(packageId) : Promise.resolve(null)),
    [packageId],
  );
  return useQuery(fetcher);
}

export function useTemplates(
  filter: TemplateFilter = {},
): UseQueryResult<TemplateSummary[]> {
  const { q, kind, owner_id } = filter;
  const fetcher = useCallback(
    () => templateLibrary.list({ q, kind, owner_id }),
    [q, kind, owner_id],
  );
  return useQuery(fetcher);
}

export function useCurrentTenant(): UseQueryResult<CurrentTenant> {
  return useQuery(fetchCurrentTenant);
}

export function useBudgets(tenantId: string): UseQueryResult<Budget[]> {
  const fetcher = useCallback(() => workspaceClient.budgets(tenantId), [tenantId]);
  return useQuery(fetcher);
}

export function useUsage(
  tenantId: string,
  since: Date,
  until: Date,
): UseQueryResult<UsageTotal[]> {
  const fetcher = useCallback(
    () => workspaceClient.usage(tenantId, since, until),
    [tenantId, since, until],
  );
  return useQuery(fetcher);
}
