import "@switch-console/chat-ui/theme.css";
import { Alert } from "@switch-console/chat-ui/primitives/alert";
import { SHARED_UI_CLASS } from "@switch-console/chat-ui/model/scope";
import { pickSubtitle } from "@switch-console/chat-ui/model/workspace-offers";
import { useEffect, useState } from "react";
import type { TenantMembership } from "@switch-console/switch-client/contracts/workspace";
import { useAuth } from "../../data/AuthContext";
import { type OrganizationName, loadOrganizationNames } from "../../data/workspaceSwitcher";
import CenteredCard from "./CenteredCard";
import { WorkspaceOfferRows, useWorkspaceOffers } from "./WorkspaceOffers";
import { failureReason } from "../../telemetry/failure";
import { reportDone, reportFailed, useOnboardingPage } from "../../telemetry/onboarding";

/** What a row is called. Where organizations are kept in the account every
 * Switch product shares, each has one workspace, so choosing one is choosing
 * the other: the row is the organization's, rather than a list of identical
 * "Default"s. Elsewhere, and until the names load, the workspace's own. */
export function rowLabel(
  workspace: TenantMembership,
  tenants: TenantMembership[],
  organizations: OrganizationName[] | null,
): string {
  if (organizations === null) return workspace.name;
  const organization = organizations.find((o) => o.id === workspace.organization_id);
  if (organization === undefined) return workspace.name;
  const alone = tenants.filter((t) => t.organization_id === workspace.organization_id).length === 1;
  return alone ? organization.name : `${organization.name} · ${workspace.name}`;
}

export default function WorkspacePickerPage() {
  const { session, switchTo } = useAuth();
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const offers = useWorkspaceOffers();
  const [joining, setJoining] = useState(false);
  const tenants = session?.tenants ?? [];
  useOnboardingPage("choose_workspace");
  const byOrganization = session?.organizations_in_directory ?? false;
  const [organizations, setOrganizations] = useState<OrganizationName[] | null>(null);
  const [namesError, setNamesError] = useState<string | null>(null);

  // No workspace is selected yet, so there is no current one to name.
  useEffect(() => {
    if (!byOrganization) return;
    let cancelled = false;
    loadOrganizationNames(null).then(
      (loaded) => {
        if (!cancelled) setOrganizations(loaded);
      },
      (err: unknown) => {
        if (!cancelled) {
          setNamesError(err instanceof Error ? err.message : "Could not load the organizations");
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [byOrganization]);

  const choose = async (tenantId: string) => {
    setPending(tenantId);
    setError(null);
    try {
      await switchTo(tenantId);
      reportDone("workspace_opened");
    } catch (err) {
      reportFailed("workspace_opened", failureReason(err));
      setError(err instanceof Error ? err.message : "Could not open that workspace");
      setPending(null);
    }
  };

  return (
    <div className={SHARED_UI_CLASS}>
      <CenteredCard
        title={byOrganization ? "Choose an organization" : "Choose a workspace"}
        subtitle={pickSubtitle(tenants.length, offers.count)}
      >
        {namesError && (
          <Alert className="mb-4">
            {`Could not load the organizations' names, so the workspaces' are shown: ${namesError}`}
          </Alert>
        )}
        {error && (
          <Alert variant="destructive" className="mb-4">
            {error}
          </Alert>
        )}
        <div className="space-y-1">
          {tenants.map((tenant) => (
            <button
              key={tenant.id}
              onClick={() => choose(tenant.id)}
              disabled={pending !== null || joining}
              className="w-full rounded-md border border-border bg-background px-4 py-3 text-left transition-colors hover:bg-background-3 hover:text-foreground disabled:opacity-50 disabled:cursor-not-allowed"
            >
              <div className="font-medium text-foreground">
                {rowLabel(tenant, tenants, organizations)}
              </div>
              <div className="text-xs capitalize text-muted-foreground">{tenant.role}</div>
            </button>
          ))}
        </div>
        <WorkspaceOfferRows offers={offers} landing="/" disabled={pending !== null} onBusy={setJoining} />
      </CenteredCard>
    </div>
  );
}
