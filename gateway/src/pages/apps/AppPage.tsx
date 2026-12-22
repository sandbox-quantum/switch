import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Link,
  Stack,
  Tab,
  Tabs,
  TextField,
  Typography,
} from "@mui/material";
import { ChevronLeft, ExternalLink } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";
import { Link as RouterLink, useNavigate, useParams } from "react-router";
import type { InstalledPlugin, Plugin, PluginVersion } from "@switch-console/switch-client/contracts/plugins";
import ConfirmDialog from "../../components/ConfirmDialog";
import { useAuth } from "../../data/AuthContext";
import { pluginsClient } from "../../data/clients";
import AppArt from "./AppArt";
import { UploadVersionDialog, UploadedDialog, VersionsPanel, goLiveQuestion } from "./AppVersions";
import { EditDialog, Line, SecretDialog, describe, safeHttpUrl } from "./appDialogs";
import { type AppEntry, madeByLabel, useApps } from "./appModel";

type TabKey = "about" | "versions" | "settings" | "advanced";

const TAB_LABELS: Record<TabKey, string> = {
  about: "About",
  versions: "Versions",
  settings: "Settings",
  advanced: "Advanced",
};

/** The tabs `app` has for the signed-in person: About for everyone, the rest for whoever manages it. */
function tabsOf(app: AppEntry): TabKey[] {
  const hosted = app.draft !== null || app.plugin?.hosted === true;
  const tabs: TabKey[] = ["about"];
  if (app.canManage && hosted) tabs.push("versions");
  if (app.canManage && app.plugin !== null) tabs.push("settings");
  if (app.plugin !== null || app.canManage) tabs.push("advanced");
  return tabs;
}

/**
 * One app: what it is (About) and, for a workspace admin or whoever made it,
 * its versions, its name and description, and the details its builders need.
 */
export default function AppPage() {
  const { slug = "", tab } = useParams();
  const { data: apps, error, loading, refetch } = useApps();
  const app = apps?.find((entry) => entry.slug === slug) ?? null;

  return (
    <Box>
      <Button
        component={RouterLink}
        to="/apps"
        size="small"
        startIcon={<ChevronLeft size={16} />}
        sx={{ mb: 2, color: "text.secondary" }}
      >
        Apps
      </Button>
      {loading && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's apps: {error}</Alert>}
      {apps && app === null && (
        <Alert severity="info">
          There is no app <code>{slug}</code> in this workspace, or it is a draft only its maker and the workspace's
          admins can see.
        </Alert>
      )}
      {app && <AppView app={app} tab={tab} onChanged={() => void refetch()} />}
    </Box>
  );
}

function AppView({ app, tab, onChanged }: { app: AppEntry; tab: string | undefined; onChanged: () => void }) {
  const navigate = useNavigate();
  const tabs = tabsOf(app);
  const current = tabs.find((key) => key === tab) ?? "about";
  const { plugin } = app;
  const open = plugin && plugin.urls.length > 0 ? safeHttpUrl(plugin.urls[0]) : null;
  const by = madeByLabel(app);

  return (
    <Box>
      <Stack direction="row" spacing={3} sx={{ alignItems: "center", flexWrap: "wrap", rowGap: 2, mb: 3 }}>
        <AppArt app={app} glyph={40} sx={{ width: 148, height: 104, borderRadius: 3, flexShrink: 0 }} />
        <Box sx={{ flex: "1 1 260px", minWidth: 0 }}>
          <Typography variant="h4" sx={{ overflowWrap: "anywhere" }}>
            {app.name}
          </Typography>
          <Stack
            direction="row"
            spacing={1}
            sx={{ alignItems: "center", flexWrap: "wrap", rowGap: 0.5, mt: 1, color: "text.secondary" }}
          >
            {plugin ? (
              <Chip size="small" color="success" label="Live" />
            ) : (
              <Chip size="small" variant="outlined" label="Draft · not live yet" />
            )}
            {plugin?.hosted && plugin.liveVersion !== null && (
              <Typography variant="body2">Version {plugin.liveVersion}</Typography>
            )}
            {by && <Typography variant="body2">· By {by}</Typography>}
          </Stack>
        </Box>
        {open && (
          <Button
            component="a"
            href={open}
            target="_blank"
            rel="noreferrer"
            variant="contained"
            startIcon={<ExternalLink size={18} />}
          >
            Open app
          </Button>
        )}
      </Stack>
      <Tabs
        value={current}
        onChange={(_event, next: TabKey) => navigate(next === "about" ? `/apps/${app.slug}` : `/apps/${app.slug}/${next}`)}
        sx={{ borderBottom: 1, borderColor: "divider", mb: 3 }}
      >
        {tabs.map((key) => (
          <Tab key={key} value={key} label={TAB_LABELS[key]} />
        ))}
      </Tabs>
      {current === "about" && <AboutTab app={app} />}
      {current === "versions" && <VersionsTab app={app} onChanged={onChanged} />}
      {current === "settings" && plugin && <SettingsTab plugin={plugin} onChanged={onChanged} />}
      {current === "advanced" && <AdvancedTab app={app} onChanged={onChanged} />}
    </Box>
  );
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Box sx={{ py: 1.25, borderTop: 1, borderColor: "divider", "&:first-of-type": { borderTop: 0, pt: 0 } }}>
      <Typography variant="caption" sx={{ color: "text.secondary", display: "block" }}>
        {label}
      </Typography>
      <Box sx={{ overflowWrap: "anywhere" }}>{children}</Box>
    </Box>
  );
}

function AboutTab({ app }: { app: AppEntry }) {
  const { plugin } = app;
  const by = madeByLabel(app);
  const steps = app.about.howItWorks;
  return (
    <Box sx={{ display: "grid", gridTemplateColumns: { xs: "1fr", md: "minmax(0, 1fr) 300px" }, gap: 5, maxWidth: 1180 }}>
      <Box sx={{ minWidth: 0 }}>
        {!plugin && (
          <Alert severity="info" sx={{ mb: 3 }}>
            This app is a draft: only you and the workspace's admins see it. A workspace admin makes it live for
            everyone.
          </Alert>
        )}
        <Typography variant="h6" sx={{ mb: 1 }}>
          About
        </Typography>
        <Typography sx={{ color: app.description ? "text.primary" : "text.secondary", maxWidth: "62ch" }}>
          {app.description ?? "This app has no description yet."}
        </Typography>
        {steps.length > 0 && (
          <>
            <Typography variant="h6" sx={{ mt: 4, mb: 1.5 }}>
              How it works
            </Typography>
            <Stack component="ol" spacing={1.5} sx={{ listStyle: "none", p: 0, m: 0, maxWidth: "62ch" }}>
              {steps.map((step, index) => (
                <Stack component="li" key={`${index}:${step}`} direction="row" spacing={1.75} sx={{ alignItems: "center" }}>
                  <Box
                    aria-hidden
                    sx={{
                      flexShrink: 0,
                      width: 30,
                      height: 30,
                      borderRadius: "50%",
                      border: 1,
                      borderColor: "divider",
                      display: "grid",
                      placeItems: "center",
                      fontSize: 14,
                      fontWeight: 600,
                      color: "text.secondary",
                    }}
                  >
                    {index + 1}
                  </Box>
                  <Typography>{step}</Typography>
                </Stack>
              ))}
            </Stack>
          </>
        )}
      </Box>
      <Box component="aside">
        {by && (
          <Fact label="Made by">
            <Typography variant="body2">{by}</Typography>
          </Fact>
        )}
        <Fact label="Live version">
          <Typography variant="body2">
            {!plugin
              ? "None yet"
              : plugin.hosted
                ? plugin.liveVersion === null
                  ? "None yet"
                  : `Version ${plugin.liveVersion}`
                : "Served by whoever built it"}
          </Typography>
        </Fact>
        {plugin && (
          <Fact label="Agents it brings into a room">
            {plugin.agents.length === 0 ? (
              <Typography variant="body2">None</Typography>
            ) : (
              plugin.agents.map((agent) => (
                <Typography key={agent.key} variant="body2">
                  {agent.key}{" "}
                  <Typography component="span" variant="body2" sx={{ color: "text.secondary" }}>
                    · {agent.description}
                  </Typography>
                </Typography>
              ))
            )}
          </Fact>
        )}
      </Box>
    </Box>
  );
}

function VersionsTab({ app, onChanged }: { app: AppEntry; onChanged: () => void }) {
  const admin = useAuth().capabilities.administersWorkspace;
  const [reloadKey, setReloadKey] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [uploaded, setUploaded] = useState<PluginVersion | null>(null);
  const [goingLive, setGoingLive] = useState<{ version: PluginVersion; liveVersion: number | null } | null>(null);
  const [secret, setSecret] = useState<InstalledPlugin | null>(null);
  const liveVersion = app.plugin?.liveVersion ?? null;

  const changed = () => {
    setReloadKey((key) => key + 1);
    onChanged();
  };

  // The question outlives `goingLive`, so the dialog still reads right while it closes.
  const question = useRef<ReturnType<typeof goLiveQuestion> | null>(null);
  if (goingLive) question.current = goLiveQuestion(app.name, goingLive.version.version, goingLive.liveVersion);

  return (
    <Box sx={{ maxWidth: 1080 }}>
      {!admin && (
        <Alert severity="info" sx={{ mb: 2 }}>
          You can upload versions and try them. Making one live changes what everyone in the workspace gets, so a
          workspace admin does that: ask one when a version is ready.
        </Alert>
      )}
      <VersionsPanel
        slug={app.slug}
        name={app.name}
        reloadKey={reloadKey}
        canMakeLive={admin}
        onUpload={() => setUploading(true)}
        onMakeLive={(version, live) => setGoingLive({ version, liveVersion: live })}
        onDeleted={changed}
      />
      {uploading && (
        <UploadVersionDialog
          name={app.name}
          onClose={() => setUploading(false)}
          onDone={(version) => {
            setUploading(false);
            setUploaded(version);
            changed();
          }}
        />
      )}
      {uploaded && !goingLive && (
        <UploadedDialog
          version={uploaded}
          name={app.name}
          liveVersion={liveVersion}
          onMakeLive={admin ? () => setGoingLive({ version: uploaded, liveVersion }) : null}
          onClose={() => setUploaded(null)}
        />
      )}
      <ConfirmDialog
        open={goingLive !== null}
        title={question.current?.title ?? ""}
        description={question.current?.description}
        confirmLabel={question.current?.confirmLabel ?? "Make live"}
        tone="plain"
        onConfirm={async () => {
          if (!goingLive) return;
          const installed = await pluginsClient.makeLive(goingLive.version.slug, goingLive.version.version);
          setUploaded(null);
          setGoingLive(null);
          if (installed.secret !== null) setSecret(installed);
          changed();
        }}
        onClose={() => setGoingLive(null)}
      />
      {secret && <SecretDialog installed={secret} onClose={() => setSecret(null)} />}
    </Box>
  );
}

function SettingsTab({ plugin, onChanged }: { plugin: Plugin; onChanged: () => void }) {
  const [name, setName] = useState(plugin.name);
  const [description, setDescription] = useState(plugin.description ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  if (plugin.declared)
    return (
      <Typography sx={{ color: "text.secondary" }}>
        Switch's configuration installs this app in every workspace, so it is changed there, not here.
      </Typography>
    );

  const unchanged = name.trim() === plugin.name && description.trim() === (plugin.description ?? "");

  const save = async () => {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      await pluginsClient.changeDetails(plugin.slug, {
        name: name.trim(),
        description: description.trim() || null,
      });
      setSaved(true);
      onChanged();
    } catch (failure) {
      setError(describe(failure));
    }
    setBusy(false);
  };

  return (
    <Stack spacing={2.5} sx={{ maxWidth: 560 }}>
      <Typography variant="h6">About</Typography>
      <TextField label="Name" value={name} onChange={(event) => setName(event.target.value)} fullWidth />
      <TextField
        label="Description"
        helperText="Shown on the Apps page and on the app's own page."
        value={description}
        onChange={(event) => setDescription(event.target.value)}
        multiline
        minRows={2}
        fullWidth
      />
      {plugin.hosted && (
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          Each version brings its own name and description, so a change made here lasts until the next version is
          made live. The cover image, the tile's colour and the steps of how it works come with the package too.
        </Typography>
      )}
      {error && <Alert severity="error">{error}</Alert>}
      {saved && unchanged && <Alert severity="success">Saved.</Alert>}
      <Box>
        <Button variant="contained" onClick={() => void save()} disabled={busy || unchanged || name.trim() === ""}>
          {busy ? "Saving…" : "Save changes"}
        </Button>
      </Box>
    </Stack>
  );
}

function AdvancedTab({ app, onChanged }: { app: AppEntry; onChanged: () => void }) {
  const admin = useAuth().capabilities.administersWorkspace;
  const navigate = useNavigate();
  const { plugin } = app;
  const [editing, setEditing] = useState(false);
  const [rotating, setRotating] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [secret, setSecret] = useState<InstalledPlugin | null>(null);
  const changeable = plugin !== null && !plugin.declared;
  const settings = plugin ? Object.entries(plugin.settings) : [];

  const written = (installed: InstalledPlugin) => {
    if (installed.secret !== null) setSecret(installed);
    onChanged();
  };

  return (
    <Box sx={{ maxWidth: 860 }}>
      <Typography variant="body2" sx={{ color: "text.secondary", mb: 3 }}>
        The details the people who build the app need.
      </Typography>
      <Stack spacing={0.75}>
        <Line label="App id">
          <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
            {app.slug}
          </Typography>
        </Line>
        {!plugin && (
          <Line label="Hosting">
            <Typography variant="body2">Hosted by Switch, once a version is live</Typography>
          </Line>
        )}
        {plugin && (
          <>
            <Line label="Hosting">
              <Typography variant="body2">
                {plugin.declared
                  ? "Set in Switch's configuration"
                  : plugin.hosted
                    ? "Hosted by Switch"
                    : "Served by whoever built it"}
              </Typography>
            </Line>
            <Line label={plugin.hosted ? "Address" : "Screens"}>
              {plugin.urls.length === 0 ? (
                <Typography variant="body2">
                  {plugin.hosted ? "None: Switch has no address set to serve apps at" : "None"}
                </Typography>
              ) : (
                plugin.urls.map((url) => {
                  const href = safeHttpUrl(url);
                  return (
                    <Typography key={url} variant="body2">
                      {href ? (
                        <Link href={href} target="_blank" rel="noreferrer">
                          {url}
                        </Link>
                      ) : (
                        url
                      )}
                    </Typography>
                  );
                })
              )}
            </Line>
            <Line label="Store">
              {plugin.store ? (
                <>
                  {plugin.store.kept || plugin.store.baseUrl === null ? (
                    <Typography variant="body2">Items kept by Switch</Typography>
                  ) : (
                    <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
                      {plugin.store.baseUrl}
                    </Typography>
                  )}
                  <Typography variant="body2" sx={{ color: "text.secondary" }}>
                    Keeps {plugin.store.itemTypes.map((type) => type.name).join(", ")}
                  </Typography>
                  {!plugin.store.kept && (
                    <Typography variant="body2" sx={{ color: "text.secondary" }}>
                      Agents reach it through Switch
                      {plugin.store.relayUrl ? `, which forwards to ${plugin.store.relayUrl}` : ""}
                    </Typography>
                  )}
                </>
              ) : (
                <Typography variant="body2">None</Typography>
              )}
            </Line>
            <Line label="Room kinds">
              <Typography variant="body2">{plugin.roomKinds.join(", ") || "None"}</Typography>
            </Line>
            <Line label="Actions">
              {plugin.actions.length === 0 ? (
                <Typography variant="body2">None</Typography>
              ) : (
                plugin.actions.map((action) => (
                  <Typography key={action.name} variant="body2">
                    {action.title}{" "}
                    <Typography component="span" variant="body2" sx={{ color: "text.secondary" }}>
                      · {action.agentsMayRun ? "people and agents" : "people only"}
                      {action.params.length > 0 &&
                        ` · asks for ${action.params.map((p) => p.name.replace(/_/g, " ")).join(", ")}`}
                    </Typography>
                  </Typography>
                ))
              )}
            </Line>
            {settings.length > 0 && (
              <Line label="Settings">
                {settings.map(([key, value]) => (
                  <Typography key={key} variant="body2" sx={{ fontFamily: "monospace" }}>
                    {key}: {JSON.stringify(value)}
                  </Typography>
                ))}
              </Line>
            )}
          </>
        )}
      </Stack>
      {plugin?.declared && (
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 2 }}>
          Switch's configuration installs this app in every workspace, so it is changed there, not here.
        </Typography>
      )}
      {changeable && admin && (
        <Stack direction="row" spacing={1} sx={{ mt: 3, flexWrap: "wrap", rowGap: 1 }}>
          <Button variant="outlined" size="small" onClick={() => setEditing(true)}>
            Edit the manifest
          </Button>
          {plugin.store && !plugin.store.kept && (
            <Button variant="outlined" size="small" onClick={() => setRotating(true)}>
              Make a new secret
            </Button>
          )}
        </Stack>
      )}
      {app.canManage && (plugin === null || changeable) && (
        <Stack
          direction="row"
          spacing={2}
          sx={{
            mt: 4,
            p: 2,
            border: 1,
            borderColor: "error.light",
            borderRadius: 2,
            alignItems: "center",
            flexWrap: "wrap",
            rowGap: 1,
          }}
        >
          <Box sx={{ flex: "1 1 280px" }}>
            <Typography variant="subtitle2">Remove {app.name}</Typography>
            <Typography variant="body2" sx={{ color: "text.secondary" }}>
              {plugin
                ? "Its rooms stay, but nobody can start new ones through it and its pages stop opening."
                : "Every version uploaded for it is deleted."}
            </Typography>
          </Box>
          <Button color="error" variant="outlined" onClick={() => setRemoving(true)}>
            Remove app
          </Button>
        </Stack>
      )}
      {editing && plugin && (
        <EditDialog
          plugin={plugin}
          onClose={() => setEditing(false)}
          onDone={(installed) => {
            setEditing(false);
            written(installed);
          }}
        />
      )}
      {secret && <SecretDialog installed={secret} onClose={() => setSecret(null)} />}
      <ConfirmDialog
        open={rotating}
        title={`A new secret for ${app.name}?`}
        description="Its store stops working with the old secret at once: put the new one in its configuration straight away."
        confirmLabel="Make a new secret"
        tone="destructive"
        onConfirm={async () => {
          const installed = await pluginsClient.rotateSecret(app.slug);
          setRotating(false);
          written(installed);
        }}
        onClose={() => setRotating(false)}
      />
      <ConfirmDialog
        open={removing}
        title={`Remove ${app.name}?`}
        description={
          plugin
            ? "Every item its store keeps in a room is taken out of the room. The rooms stay, but nobody can start new ones through it, and signing in no longer lands on its addresses." +
              (plugin.hosted ? " Switch stops serving it, and every version uploaded for it is deleted." : "")
            : "Every version uploaded for it is deleted, and its preview addresses stop working. It cannot be brought back."
        }
        confirmLabel="Remove"
        tone="destructive"
        onConfirm={async () => {
          await pluginsClient.remove(app.slug);
          setRemoving(false);
          navigate("/apps");
        }}
        onClose={() => setRemoving(false)}
      />
    </Box>
  );
}
