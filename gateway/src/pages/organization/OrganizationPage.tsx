import { Alert, Box, CircularProgress, Stack, Typography } from "@mui/material";
import { useCallback, useEffect, useState } from "react";
import {
  ORGANIZATION_NAME_MAX,
  fetchCurrentOrganization,
  needsOrganizationSignIn,
  organizationToSignInTo,
  renameOrganization,
} from "../../data/api";
import { useAuth } from "../../data/AuthContext";
import { announceOrganizationRenamed } from "../../data/organizationEvents";
import { normalizedOrgName, orgNameProblem } from "@switch-console/chat-ui/model/org-name";
import EditableField from "../../components/EditableField";
import SuccessSnackbar from "../../components/SuccessSnackbar";
import { useLoad } from "../workspace/useLoad";
import { signInThenMake, takeKeptChange } from "./afterSignIn";
import OrganizationAuditSection from "./OrganizationAuditSection";
import { FreeBetaPanel } from "../../components/FreeBeta";
import OrganizationConnectorsSettings from "./connectors/OrganizationConnectorsSettings";
import OrganizationIssuesNotice from "./OrganizationIssuesNotice";
import OrganizationSkillsSettingsSection from "./OrganizationSkillsSettingsSection";
import OrganizationDevicesSettings from "./devices/OrganizationDevicesSettings";
import OrganizationGuardrails from "./guardrails/OrganizationGuardrails";
import OrganizationUsersSettings from "./users/OrganizationUsersSettings";
import OrganizationWorkspacesSettings from "./workspaces/OrganizationWorkspacesSettings";

const PENDING_RENAME_KEY = "switch.pendingOrganizationRename";

function useOrganization() {
  const load = useCallback(() => fetchCurrentOrganization(), []);
  return useLoad(load);
}

// Organization settings. The route table admits the organization's admins,
// and the operator to General, Workspaces and Users.

export function OrganizationGeneralPage() {
  const { data: organization, error, refetch } = useOrganization();
  const [notice, setNotice] = useState<string | null>(null);
  const [renameError, setRenameError] = useState<string | null>(null);
  const organizationId = organization?.id;
  const { session } = useAuth();
  const selfId = session?.user.id ?? "";

  // If a linked rename needs a WorkOS sign-in, redirect and retry once on return.
  const rename = useCallback(
    async (draft: string, replayed = false) => {
      try {
        const { name } = await renameOrganization(draft);
        announceOrganizationRenamed();
        await refetch();
        setNotice(`Organization renamed to ${name}.`);
      } catch (err) {
        if (needsOrganizationSignIn(err) && !replayed && organizationId !== undefined) {
          signInThenMake(PENDING_RENAME_KEY, draft, organizationId, selfId, organizationToSignInTo(err));
          return;
        }
        throw err;
      }
    },
    [organizationId, refetch, selfId],
  );

  useEffect(() => {
    if (organizationId === undefined) return;
    const kept = takeKeptChange<string>(PENDING_RENAME_KEY, organizationId, selfId);
    if (kept === null) return;
    rename(kept, true).catch((err: unknown) =>
      setRenameError(err instanceof Error ? err.message : "The rename failed"),
    );
  }, [organizationId, rename, selfId]);

  // True when WorkOS keeps the name and Switch has no service to rename it.
  const keptElsewhere =
    organization !== null &&
    organization.members_from_directory &&
    !organization.directory_takes_changes;

  return (
    <Box>
      <Stack spacing={0.5} sx={{ mb: 3 }}>
        <Typography variant="h5">General</Typography>
      </Stack>
      {error && <Alert severity="error">{error}</Alert>}
      {renameError && (
        <Alert severity="error" onClose={() => setRenameError(null)} sx={{ mb: 2 }}>
          {renameError}
        </Alert>
      )}
      {organization === null ? (
        !error && <CircularProgress />
      ) : (
        <Stack spacing={4}>
          {organization.can_manage_members && <OrganizationIssuesNotice />}
          <EditableField
            label="Organization name"
            value={organization.name}
            canEdit={organization.administers && !keptElsewhere}
            readOnlyHelper={
              organization.administers
                ? "Rename this organization in your organization's account settings."
                : "Only an org admin can change this."
            }
            editLabel="Rename organization"
            maxLength={ORGANIZATION_NAME_MAX}
            width={420}
            onSave={(draft) =>
              rename(organization.members_from_directory ? normalizedOrgName(draft) : draft)
            }
            validate={organization.members_from_directory ? orgNameProblem : undefined}
          />
          <OrganizationSkillsSettingsSection
            administers={organization.administers}
            organizationName={organization.name}
          />
        </Stack>
      )}
      <SuccessSnackbar message={notice} onClose={() => setNotice(null)} />
    </Box>
  );
}

export function OrganizationWorkspacesPage() {
  return <OrganizationWorkspacesSettings />;
}

export function OrganizationUsersPage() {
  const { data: organization, error, refetch: refetchOrganization } = useOrganization();
  // A change to the members can make an issue or settle one, and change what
  // the server says the viewer may do (the operator who makes an admin can
  // manage the members no more): both are read again after each.
  const [membersChanged, setMembersChanged] = useState(0);
  const onMembersChanged = useCallback(() => {
    setMembersChanged((n) => n + 1);
    void refetchOrganization();
  }, [refetchOrganization]);
  if (error) return <Alert severity="error">{error}</Alert>;
  if (organization === null) return <CircularProgress />;
  return (
    <Stack spacing={4}>
      {organization.can_manage_members && <OrganizationIssuesNotice key={membersChanged} />}
      <OrganizationUsersSettings organization={organization} onChanged={onMembersChanged} />
    </Stack>
  );
}

export function OrganizationGuardrailsPage() {
  const { data: organization, error } = useOrganization();
  if (error) return <Alert severity="error">{error}</Alert>;
  if (organization === null) return <CircularProgress />;
  return <OrganizationGuardrails organizationName={organization.name} />;
}

export function OrganizationDevicesPage() {
  const { data: organization, error } = useOrganization();
  if (error) return <Alert severity="error">{error}</Alert>;
  if (organization === null) return <CircularProgress />;
  return <OrganizationDevicesSettings organizationName={organization.name} />;
}

export function OrganizationConnectorsPage() {
  return <OrganizationConnectorsSettings />;
}

export function OrganizationAuditLogPage() {
  const { data: organization, error } = useOrganization();
  if (error) return <Alert severity="error">{error}</Alert>;
  if (organization === null) return <CircularProgress />;
  return (
    <OrganizationAuditSection
      organizationName={organization.name}
      membersFromDirectory={organization.members_from_directory}
    />
  );
}

/** What the organization's plan is: for now, the Free Beta of Switch Cloud,
 *  shown on any server. */
export function OrganizationBillingPage() {
  return (
    <Box>
      <Typography variant="h5" sx={{ mb: 3 }}>
        Plans & billing
      </Typography>
      <FreeBetaPanel />
    </Box>
  );
}
