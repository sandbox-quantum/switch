import { BookOpen, ChevronDown, ChevronLeft, CircleHelp } from "lucide-react";
import { Alert, Box, Button, IconButton, Snackbar, Stack, Tooltip } from "@mui/material";
import { useCallback, useEffect, useState } from "react";
import type { MouseEvent, ReactNode } from "react";
import { Link as RouterLink, useLocation, useNavigate } from "react-router";
import ContactSupportDialog, { DOCS_URL } from "../components/ContactSupportDialog";
import { FreeBetaButton } from "../components/FreeBeta";
import { useAuth } from "../data/AuthContext";
import { SWITCH_CLOUD } from "../data/featureFlags";
import { useOrganizationRenamed } from "../data/organizationEvents";
import {
  type OrganizationName,
  goesByOrganization,
  loadOrganizationNames,
  organizationName,
  switcherWorkspaces,
} from "../data/workspaceSwitcher";
import { areaOf, outsideWorkspace } from "../routes/routeTable";
import { DevRoleSlot } from "./DevRoleSlot";
import { useInvitePeople } from "./useInvitePeople";
import ProductSwitcher from "./ProductSwitcher";
import { useWayBackToWorkspace } from "./wayBack";
import WorkspaceMenu from "./WorkspaceMenu";

const HELP_URL = "https://docs.switchagents.ai/switch-rooms/resources/troubleshooting";

const CRUMB_TEXT = { fontSize: "0.9375rem", fontWeight: 500, letterSpacing: "-0.02em" };

function Separator() {
  return (
    <Box component="span" sx={{ opacity: 0.4, mx: 1 }}>
      /
    </Box>
  );
}

/** The breadcrumb: "Organization / Workspace", or the organization alone
 * where the workspace goes by its name (`goesByOrganization`), which opens
 * the workspace switcher. In organization settings, an area
 * outside the workspace, the way back to it instead: back to the page it was
 * entered from, or, when it was opened directly, to workspace settings. */
function WorkspaceCrumbs({
  outside,
  wayBack,
  fallback,
}: {
  outside: boolean;
  wayBack: { href: string; delta: number } | null;
  fallback: string;
}) {
  const { session, switchTo } = useAuth();
  const navigate = useNavigate();
  const [organizations, setOrganizations] = useState<OrganizationName[]>([]);
  const [organizationsError, setOrganizationsError] = useState<string | null>(null);
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const invite = useInvitePeople();
  const [switchError, setSwitchError] = useState<string | null>(null);

  const tenant = session?.tenant ?? null;
  const currentOrganizationId = tenant?.organization_id ?? null;
  // Bumped when the organization is renamed, so its name is read again.
  const [renames, setRenames] = useState(0);
  useOrganizationRenamed(useCallback(() => setRenames((n) => n + 1), []));
  useEffect(() => {
    let cancelled = false;
    loadOrganizationNames(currentOrganizationId).then(
      (rows) => {
        if (!cancelled) setOrganizations(rows);
      },
      (err: unknown) => {
        if (!cancelled) {
          setOrganizationsError(err instanceof Error ? err.message : "Could not load them");
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [currentOrganizationId, renames]);

  const switchWorkspace = async (tenantId: string) => {
    setAnchor(null);
    try {
      await switchTo(tenantId);
    } catch (err) {
      setSwitchError(err instanceof Error ? err.message : "Could not switch workspace");
    }
  };

  const organization = organizationName(currentOrganizationId, organizations);
  const alone =
    tenant !== null &&
    goesByOrganization(tenant, organization, switcherWorkspaces(tenant, session?.tenants ?? []));

  let crumbs: ReactNode;
  if (outside) {
    crumbs = (
      <Button
        component={RouterLink}
        to={wayBack?.href ?? fallback}
        onClick={(e: MouseEvent<HTMLElement>) => {
          if (wayBack === null || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) {
            return;
          }
          e.preventDefault();
          void navigate(wayBack.delta);
        }}
        color="inherit"
        startIcon={<ChevronLeft size={18} />}
        sx={{ ...CRUMB_TEXT, px: 1 }}
      >
        Back to workspace
      </Button>
    );
  } else {
    crumbs = (
      <Button
        color="inherit"
        aria-haspopup="menu"
        aria-expanded={anchor !== null}
        data-testid="workspace-switcher"
        onClick={(e: MouseEvent<HTMLElement>) => setAnchor(e.currentTarget)}
        endIcon={<ChevronDown size={18} />}
        sx={{ ...CRUMB_TEXT, px: 1, textTransform: "none", minWidth: 0 }}
      >
        {organization !== null && !alone && (
          <>
            {organization}
            <Separator />
          </>
        )}
        <Box component="span" sx={{ fontWeight: 700 }}>
          {alone ? organization : tenant?.name}
        </Box>
      </Button>
    );
  }

  return (
    <Stack direction="row" sx={{ alignItems: "center", px: 1, minWidth: 0 }}>
      {crumbs}

      <WorkspaceMenu
        anchor={anchor}
        onClose={() => setAnchor(null)}
        organizations={organizations}
        organizationsError={organizationsError}
        onSwitch={switchWorkspace}
        inviteTarget={invite.canInvite ? invite.target : null}
        onInvite={() => {
          setAnchor(null);
          invite.open();
        }}
      />
      {invite.dialog}
      <Snackbar
        open={switchError !== null}
        onClose={() => setSwitchError(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
      >
        <Alert severity="error" onClose={() => setSwitchError(null)}>
          {switchError}
        </Alert>
      </Snackbar>
    </Stack>
  );
}

function LinkButton({ href, icon, label }: { href: string; icon: ReactNode; label: string }) {
  return (
    <Tooltip title={label}>
      <IconButton color="inherit" href={href} target="_blank" rel="noreferrer" aria-label={label}>
        {icon}
      </IconButton>
    </Tooltip>
  );
}

/** "?": on Switch Cloud it opens Contact support, which e-mails the Switch
 * team; anywhere else the server has no one to send it to, so it opens the
 * troubleshooting guide. */
function HelpButton() {
  const { capabilities } = useAuth();
  const [open, setOpen] = useState(false);
  if (capabilities.features[SWITCH_CLOUD] !== true) {
    return <LinkButton href={HELP_URL} icon={<CircleHelp size={20} />} label="Help" />;
  }
  return (
    <>
      <Tooltip title="Contact support">
        <IconButton
          color="inherit"
          aria-label="Contact support"
          aria-haspopup="dialog"
          onClick={() => setOpen(true)}
        >
          <CircleHelp size={20} />
        </IconButton>
      </Tooltip>
      <ContactSupportDialog open={open} onClose={() => setOpen(false)} />
    </>
  );
}

export default function TopBar({
  slotRef,
}: {
  slotRef?: (el: HTMLDivElement | null) => void;
}) {
  const { pathname } = useLocation();
  const { capabilities } = useAuth();
  const outside = outsideWorkspace(pathname, capabilities);
  const fallback = areaOf(pathname) === "organization" ? "/settings" : "/";
  const wayBack = useWayBackToWorkspace();

  return (
    <Stack
      direction="row"
      sx={{
        height: "var(--top-bar-height)",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 1.5,
        flexShrink: 0,
        color: "text.primary",
        // The badge's mark sits on the rail's centre line, above the nav icons:
        // half the rail, less the badge's 10px padding and half its 24px slot.
        pl: "calc(var(--nav-rail-width) / 2 - 22px)",
        pr: "calc(var(--surface-gutter) + 8px)",
      }}
    >
      <Stack direction="row" sx={{ alignItems: "center", gap: 1, minWidth: 0, flexShrink: 0 }}>
        <ProductSwitcher />
        <WorkspaceCrumbs outside={outside} wayBack={wayBack} fallback={fallback} />
      </Stack>

      <Box
        ref={slotRef}
        sx={{
          flex: 1,
          minWidth: 0,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1.5,
          "&:empty": { display: "none" },
        }}
      />

      <Stack direction="row" sx={{ alignItems: "center", gap: 1, flexShrink: 0 }}>
        <DevRoleSlot />
        <FreeBetaButton />
        <HelpButton />
        <LinkButton
          href={DOCS_URL}
          icon={<BookOpen size={20} />}
          label="Documentation"
        />
      </Stack>
    </Stack>
  );
}
