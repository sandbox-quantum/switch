import { Alert, Box, CircularProgress, Snackbar, Stack, Typography } from "@mui/material";
import { type ReactNode, useEffect, useState } from "react";
import type {
  ConnectorApp,
  ConnectorAppCheck,
  ConnectorAppScope,
} from "@switch-console/switch-client/contracts/connectors";
import { useConnectorApps } from "../../data/hooks";
import { formatDate } from "../../theme/format";
import { AppGroupList, AppPanel, type RowAction } from "./AppList";
import { type GitHubReturn, GitHubReturnNotice, useGitHubManifestReturn } from "./GitHubManifest";
import {
  attention,
  cardOrder,
  cardState,
  changeBlocked,
  missingPublicUrl,
  PUBLIC_URL_BANNER,
  sentBackTo,
  setUpLine,
} from "./connectorApps";
import { ConnectorAppScopeContext } from "./scope";
import SetupDialog from "./SetupDialog";

function Heading({ publicUrl }: { publicUrl: string | null }) {
  return (
    <Box sx={{ mb: 2 }}>
      <Typography variant="h5">Connector apps</Typography>
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        The apps Switch signs in through at each vendor, for every organization in Switch.
        Organizations can add their own under Connectors › Apps &amp; accounts.
        {publicUrl !== null && ` ${sentBackTo(publicUrl)}`}
      </Typography>
    </Box>
  );
}

type Group = "attention" | "ready" | "none";

const GROUPS: { group: Group; title: string; hint: string | null }[] = [
  { group: "attention", title: "Needs attention", hint: null },
  { group: "ready", title: "Ready", hint: "every workspace can connect these" },
  { group: "none", title: "Not set up", hint: "nobody can connect these until you register an app" },
];

function groupOf(app: ConnectorApp, checkFailure: string | null): Group {
  const state = cardState(app, checkFailure);
  if (state === "attention") return "attention";
  return state === "not_set_up" ? "none" : "ready";
}

function rowLine(app: ConnectorApp, checkFailure: string | null): string | null {
  const needs = attention(app, checkFailure);
  if (needs !== null) return needs.sentence;
  if (app.source === "configuration") return "Set in configuration";
  return setUpLine(app, formatDate);
}

function rowAction(app: ConnectorApp, group: Group, publicUrl: string | null): RowAction | null {
  if (group !== "none") return { label: "Manage", ariaLabel: `Manage ${app.name}`, opens: "panel" };
  // Held back for the same reasons as the panel's own button.
  if (changeBlocked(app, publicUrl)) return null;
  return { label: "Set up", ariaLabel: `Set up ${app.name}`, opens: "setup" };
}

/** Every app of `scope`, grouped by whether people can connect it, under
 * `heading`; one opens in a side panel. */
export function ConnectorAppsList({
  scope,
  heading: headingOf,
  setUp,
}: {
  scope: ConnectorAppScope;
  heading: (publicUrl: string | null) => ReactNode;
  /** The app whose setup opens on arrival, from a link that sent the operator here to set it up. */
  setUp: string | null;
}) {
  const { data, loading, error, refetch } = useConnectorApps(scope);
  const [checkFailures, setCheckFailures] = useState<Record<string, string>>({});
  const [toast, setToast] = useState<string | null>(null);
  const [openApp, setOpenApp] = useState<string | null>(null);
  const [settingUp, setSettingUp] = useState<string | null>(null);
  const [arrived, setArrived] = useState(false);
  const [savedChecks, setSavedChecks] = useState<ConnectorAppCheck[] | null>(null);
  const [github, dismissGitHub] = useGitHubManifestReturn(scope, refetch);
  const [routed, setRouted] = useState<GitHubReturn | null>(null);

  // Coming back from GitHub opens the app's panel, or its setup again when saving failed.
  useEffect(() => {
    if (github === null || github === routed || data === null) return;
    setRouted(github);
    const app = data.apps.find((candidate) => candidate.slug === github.service);
    if (app === undefined) return;
    setSavedChecks(null);
    if (github.kind === "failed" && app.source === "none" && !changeBlocked(app, data.public_url)) {
      setOpenApp(null);
      setSettingUp(app.slug);
    } else {
      setSettingUp(null);
      setOpenApp(app.slug);
    }
  }, [github, routed, data]);

  useEffect(() => {
    if (arrived || data === null || setUp === null) return;
    setArrived(true);
    const app = data.apps.find((candidate) => candidate.slug === setUp);
    if (app !== undefined && groupOf(app, null) === "none" && !changeBlocked(app, data.public_url))
      setSettingUp(app.slug);
    // One that can't be set up from here opens its panel, which says why.
    else if (app !== undefined) setOpenApp(app.slug);
  }, [arrived, data, setUp]);

  const heading = headingOf(data?.public_url ?? null);
  if (loading && data === null)
    return (
      <>
        {heading}
        <CircularProgress />
      </>
    );
  if (error !== null)
    return (
      <>
        {heading}
        <Alert severity="error">{error}</Alert>
      </>
    );
  if (data === null) return heading;

  const missingUrl = missingPublicUrl(data.apps, data.public_url);
  const failureOf = (app: ConnectorApp) => checkFailures[app.slug] ?? null;
  const opened = data.apps.find((app) => app.slug === openApp) ?? null;
  const setting = data.apps.find((app) => app.slug === settingUp) ?? null;
  return (
    <ConnectorAppScopeContext.Provider value={scope}>
      {heading}
      <Stack spacing={1.5}>
        {missingUrl && <Alert severity="warning">{PUBLIC_URL_BANNER}</Alert>}
        <AppGroupList
          groups={GROUPS.map(({ group, title, hint }) => ({
            key: group,
            title,
            hint,
            apps: cardOrder(data.apps, checkFailures).filter((app) => groupOf(app, failureOf(app)) === group),
          }))}
          openApp={openApp}
          lineOf={(app) => rowLine(app, failureOf(app))}
          actionOf={(app) => rowAction(app, groupOf(app, failureOf(app)), data.public_url)}
          onOpen={(app) => {
            setSavedChecks(null);
            setOpenApp(app.slug === openApp ? null : app.slug);
          }}
          onSetUp={(app) => {
            setOpenApp(null);
            setSavedChecks(null);
            setSettingUp(app.slug);
          }}
        />
        <Snackbar
          open={toast !== null}
          autoHideDuration={4000}
          onClose={() => setToast(null)}
          message={toast}
        />
      </Stack>
      <AppPanel
        app={opened}
        publicUrl={data.public_url}
        checkFailure={opened === null ? null : failureOf(opened)}
        savedChecks={savedChecks}
        onCheckFailure={(message) =>
          setCheckFailures((current) => {
            if (opened === null) return current;
            const next = { ...current };
            if (message === null) delete next[opened.slug];
            else next[opened.slug] = message;
            return next;
          })
        }
        onChecked={refetch}
        onChanged={(message) => {
          setToast(message);
          refetch();
        }}
        onClose={() => {
          setOpenApp(null);
          dismissGitHub();
        }}
        notice={github && opened?.slug === github.service ? <GitHubReturnNotice shown={github} /> : null}
      />
      {setting && (
        <SetupDialog
          app={setting}
          publicUrl={data.public_url}
          mode={setting.saved_client_id !== null ? "enter_again" : "set_up"}
          open
          onClose={() => {
            setSettingUp(null);
            dismissGitHub();
          }}
          notice={github && setting.slug === github.service ? <GitHubReturnNotice shown={github} /> : null}
          onSaved={(result) => {
            dismissGitHub();
            setSettingUp(null);
            setSavedChecks(result.checks.length > 0 ? result.checks : null);
            setOpenApp(result.app.slug);
            setToast(`${setting.name} is ready.`);
            refetch();
          }}
        />
      )}
    </ConnectorAppScopeContext.Provider>
  );
}

/** The deployment's connector apps, for whoever may set them up: the
 * operator, and the admins of its only organization while it has no other.
 * The route table lets no one else in (`connectorAppManagers`). */
export default function ConnectorAppsPage() {
  // Read once: a reload after saving finds the app set up, so nothing reopens.
  const [setUp] = useState(() => new URLSearchParams(window.location.search).get("set_up"));
  return (
    <Box>
      <ConnectorAppsList
        scope="server"
        setUp={setUp}
        heading={(publicUrl) => <Heading publicUrl={publicUrl} />}
      />
    </Box>
  );
}
