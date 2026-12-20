import { Alert, Stack, Typography } from "@mui/material";
import { useCallback, useEffect, useState } from "react";
import type {
  ConnectorApp,
  ConnectorAppCheck,
  ConnectorApps,
} from "@switch-console/switch-client/contracts/connectors";
import { formatDate } from "../../../theme/format";
import { AppGroupList, AppPanel, type RowAction } from "../../connector-apps/AppList";
import {
  type GitHubReturn,
  GitHubReturnNotice,
  useGitHubManifestReturn,
} from "../../connector-apps/GitHubManifest";
import {
  PUBLIC_URL_BANNER,
  attention,
  cardState,
  changeBlocked,
  missingPublicUrl,
  sentBackTo,
  setUpLine,
} from "../../connector-apps/connectorApps";
import { ConnectorAppScopeContext } from "../../connector-apps/scope";
import SetupDialog from "../../connector-apps/SetupDialog";

type Group = "attention" | "own" | "switchs" | "none";

const GROUPS: { group: Group; title: string; hint: string | null }[] = [
  { group: "attention", title: "Needs attention", hint: null },
  { group: "own", title: "Your organization's apps", hint: null },
  { group: "switchs", title: "Using Switch's app", hint: "works now, set up your own any time" },
  { group: "none", title: "Not set up", hint: "people can't connect these yet" },
];

function groupOf(app: ConnectorApp, checkFailure: string | null): Group {
  const state = cardState(app, checkFailure);
  if (state === "attention") return "attention";
  if (state !== "not_set_up") return "own";
  return app.server_app === true ? "switchs" : "none";
}

/** The line under an app's name where the heading doesn't already say it:
 * what needs someone, or who set it up and when. */
function rowLine(app: ConnectorApp, checkFailure: string | null): string | null {
  const needs = attention(app, checkFailure);
  if (needs !== null) return needs.sentence;
  if (app.source === "none") return null;
  return setUpLine(app, formatDate);
}

function rowAction(app: ConnectorApp, group: Group, publicUrl: string | null): RowAction | null {
  if (group === "attention" || group === "own")
    return { label: "Manage", ariaLabel: `Manage ${app.name}`, opens: "panel" };
  // Held back for the same reasons as the panel's own button.
  if (changeBlocked(app, publicUrl)) return null;
  return group === "switchs"
    ? { label: "Use your own app", ariaLabel: `Use your own app for ${app.name}`, opens: "setup" }
    : { label: "Set up", ariaLabel: `Set up ${app.name}`, opens: "setup" };
}

/**
 * Organization settings › Connectors › Apps & accounts: the vendor
 * apps the organization's workspaces sign in through, one row each, and the
 * row's detail in a panel beside the page. The panel is today's card, with
 * its checks, secret updates, switching and removal: the job is done rarely,
 * so it has no place in the list someone scans. Setting one up is today's
 * wizard.
 */
export default function AppsTab({
  apps,
  openApp,
  setupFor,
  onOpenApp,
  onSetupDone,
  onChanged,
}: {
  apps: ConnectorApps;
  openApp: string | null;
  /** An app whose setup to open at once: the Connectors tab sent someone here for it. */
  setupFor: string | null;
  onOpenApp: (slug: string | null) => void;
  onSetupDone: () => void;
  onChanged: (message: string | null) => void;
}) {
  const [checkFailures, setCheckFailures] = useState<Record<string, string>>({});
  const [settingUp, setSettingUp] = useState<ConnectorApp | null>(null);
  const [savedChecks, setSavedChecks] = useState<ConnectorAppCheck[] | null>(null);
  const opened = apps.apps.find((app) => app.slug === openApp) ?? null;
  const missingUrl = missingPublicUrl(apps.apps, apps.public_url);

  useEffect(() => {
    if (setupFor === null) return;
    const app = apps.apps.find((candidate) => candidate.slug === setupFor);
    // One that can't be set up yet opens its panel, which says why.
    if (app !== undefined && !changeBlocked(app, apps.public_url)) setSettingUp(app);
    else if (app !== undefined) onOpenApp(app.slug);
    onSetupDone();
  }, [setupFor, apps.apps, apps.public_url, onOpenApp, onSetupDone]);

  const reread = useCallback(() => onChanged(null), [onChanged]);
  const [github, dismissGitHub] = useGitHubManifestReturn("organization", reread);
  const [routed, setRouted] = useState<GitHubReturn | null>(null);

  // Coming back from GitHub opens the app's panel, or its setup again when saving failed.
  useEffect(() => {
    if (github === null || github === routed) return;
    setRouted(github);
    const app = apps.apps.find((candidate) => candidate.slug === github.service);
    if (app === undefined) return;
    setSavedChecks(null);
    if (github.kind === "failed" && app.source === "none" && !changeBlocked(app, apps.public_url)) {
      onOpenApp(null);
      setSettingUp(app);
    } else {
      setSettingUp(null);
      onOpenApp(app.slug);
    }
  }, [github, routed, apps.apps, apps.public_url, onOpenApp]);

  return (
    <ConnectorAppScopeContext.Provider value="organization">
      <Stack spacing={1.5}>
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          Your organization can register its own app at a vendor, and every workspace in it signs in
          through that one instead of Switch&apos;s.
          {apps.public_url !== null && ` ${sentBackTo(apps.public_url)}`}
        </Typography>
        {missingUrl && <Alert severity="warning">{PUBLIC_URL_BANNER}</Alert>}
        <AppGroupList
          groups={GROUPS.map(({ group, title, hint }) => ({
            key: group,
            title,
            hint,
            apps: apps.apps.filter((app) => groupOf(app, checkFailures[app.slug] ?? null) === group),
          }))}
          openApp={openApp}
          lineOf={(app) => rowLine(app, checkFailures[app.slug] ?? null)}
          actionOf={(app) =>
            rowAction(app, groupOf(app, checkFailures[app.slug] ?? null), apps.public_url)
          }
          onOpen={(app) => {
            setSavedChecks(null);
            onOpenApp(app.slug === openApp ? null : app.slug);
          }}
          onSetUp={(app) => {
            onOpenApp(null);
            setSavedChecks(null);
            setSettingUp(app);
          }}
        />
      </Stack>
      <AppPanel
        app={opened}
        publicUrl={apps.public_url}
        checkFailure={opened === null ? null : (checkFailures[opened.slug] ?? null)}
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
        onChecked={() => onChanged(null)}
        onChanged={onChanged}
        onClose={() => {
          onOpenApp(null);
          dismissGitHub();
        }}
        notice={github && opened?.slug === github.service ? <GitHubReturnNotice shown={github} /> : null}
      />
      {settingUp && (
        <SetupDialog
          app={settingUp}
          publicUrl={apps.public_url}
          mode={settingUp.saved_client_id !== null ? "enter_again" : "set_up"}
          open
          onClose={() => {
            setSettingUp(null);
            dismissGitHub();
          }}
          notice={github && settingUp.slug === github.service ? <GitHubReturnNotice shown={github} /> : null}
          onSaved={(result) => {
            dismissGitHub();
            const name = settingUp.name;
            setSettingUp(null);
            setSavedChecks(result.checks.length > 0 ? result.checks : null);
            onOpenApp(result.app.slug);
            onChanged(`${name} is set up for your organization.`);
          }}
        />
      )}
    </ConnectorAppScopeContext.Provider>
  );
}
