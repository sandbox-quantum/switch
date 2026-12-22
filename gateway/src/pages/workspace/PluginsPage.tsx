import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Divider,
  FormControlLabel,
  Link,
  Paper,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { type ChangeEvent, useCallback, useRef, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import PageHeader from "../../components/PageHeader";
import { useAuth } from "../../data/AuthContext";
import type {
  InstalledPlugin,
  Plugin,
  PluginDraft,
  PluginManifest,
  PluginVersion,
} from "@switch-console/switch-client/contracts/plugins";
import { pluginsClient } from "../../data/clients";
import {
  PackageFields,
  UploadVersionDialog,
  UploadedDialog,
  VersionsPanel,
  goLiveQuestion,
} from "./PluginVersions";
import { useLoad } from "./useLoad";

function describe(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "Something went wrong.";
}

function safeHttpUrl(value: string): string | null {
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

/** `text` read as a manifest, or a sentence saying why it is not one. */
export function parseManifest(text: string): PluginManifest | string {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (error) {
    return `This is not valid JSON: ${describe(error)}`;
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return "The manifest must be a JSON object, with a slug, a name and the parts the plug-in has: items, screens, rooms, agents, settings.";
  }
  return value as PluginManifest;
}

/**
 * The plug-ins installed in the workspace: each everything installed together
 * from one manifest, such as the design playground. A plug-in may have a store
 * keeping items in rooms, a web app with its screens, kinds of room and the
 * actions that make them, the agents it needs and its settings. Anyone in the
 * workspace sees them; an admin installs, changes and removes them, but for a
 * plug-in the server's configuration installs.
 *
 * A plug-in's web app is either served by whoever built it, and installed
 * from its manifest, or hosted by Switch, and uploaded as a package in
 * versions: a version is a draft until an admin makes it live, which is what
 * installs the plug-in. A slug with versions and none live yet is listed with
 * the installed plug-ins, as not live yet.
 */
export default function PluginsPage() {
  const { capabilities, session } = useAuth();
  const admin = capabilities.administersWorkspace;
  const load = useCallback(() => pluginsClient.plugins(), [session?.tenant?.id]);
  const { data: plugins, error, loading, refetch } = useLoad(load);
  const loadDrafts = useCallback(
    async (): Promise<PluginDraft[]> => (admin ? pluginsClient.drafts() : []),
    [admin, session?.tenant?.id],
  );
  const { data: drafts, error: draftsError, refetch: refetchDrafts } = useLoad(loadDrafts);
  const [versionsKey, setVersionsKey] = useState(0);
  const [installing, setInstalling] = useState(false);
  const [uploadingTo, setUploadingTo] = useState<string | null>(null);
  const [uploaded, setUploaded] = useState<PluginVersion | null>(null);
  const [goingLive, setGoingLive] = useState<{ version: PluginVersion; liveVersion: number | null } | null>(null);
  const [editing, setEditing] = useState<Plugin | null>(null);
  const [removing, setRemoving] = useState<Plugin | null>(null);
  const [rotating, setRotating] = useState<Plugin | null>(null);
  const [secret, setSecret] = useState<InstalledPlugin | null>(null);

  /** After a write: the list again, and the secret it made, if any, shown this once. */
  const written = (installed: InstalledPlugin) => {
    if (installed.secret !== null) setSecret(installed);
    void refetch();
  };

  /** After a version was uploaded, made live or deleted: every list that shows versions, again. */
  const versionsChanged = () => {
    setVersionsKey((key) => key + 1);
    void refetchDrafts();
  };

  const nameOf = (slug: string) =>
    plugins?.find((plugin) => plugin.slug === slug)?.name ?? drafts?.find((draft) => draft.slug === slug)?.name ?? slug;
  const liveVersionOf = (slug: string) => plugins?.find((plugin) => plugin.slug === slug)?.liveVersion ?? null;

  const onUploaded = (version: PluginVersion) => {
    setInstalling(false);
    setUploadingTo(null);
    setUploaded(version);
    versionsChanged();
  };

  const versionsOf = (slug: string, name: string) => (
    <VersionsPanel
      slug={slug}
      name={name}
      reloadKey={versionsKey}
      onUpload={() => setUploadingTo(slug)}
      onMakeLive={(version, liveVersion) => setGoingLive({ version, liveVersion })}
      onDeleted={versionsChanged}
    />
  );

  // The question outlives `goingLive`, so the dialog still reads right while it closes.
  const question = useRef<ReturnType<typeof goLiveQuestion> | null>(null);
  if (goingLive)
    question.current = goLiveQuestion(
      nameOf(goingLive.version.slug),
      goingLive.version.version,
      goingLive.liveVersion,
    );

  const installedSlugs = new Set(plugins?.map((plugin) => plugin.slug));
  const notLiveYet = (drafts ?? []).filter((draft) => !installedSlugs.has(draft.slug));

  return (
    <Box>
      <PageHeader
        title={
          <Typography variant="h5" sx={{ mb: 1 }}>
            Plug-ins
          </Typography>
        }
        description={
          <Typography variant="body2" sx={{ color: "text.secondary", mb: 3 }}>
            What is installed in this workspace on top of Switch, such as the design playground: a store keeping
            items in rooms, a web app, kinds of room and the actions that start them, and the agents it needs. A
            plug-in's web app is hosted by Switch, from a package you upload, or by whoever built it.
          </Typography>
        }
        actions={
          admin ? (
            <Button variant="contained" onClick={() => setInstalling(true)}>
              Add a plug-in
            </Button>
          ) : undefined
        }
      />
      {!admin && (
        <Alert severity="info" sx={{ mb: 2 }}>
          Only a workspace admin can install, change or remove plug-ins.
        </Alert>
      )}
      {loading && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's plug-ins: {error}</Alert>}
      {draftsError && (
        <Alert severity="error" sx={{ mb: 2 }}>
          Could not read the plug-ins that are uploaded and not live yet: {draftsError}
        </Alert>
      )}
      {plugins && plugins.length === 0 && notLiveYet.length === 0 && (
        <Typography sx={{ color: "text.secondary" }}>No plug-in is installed in this workspace.</Typography>
      )}
      <Stack spacing={2}>
        {plugins?.map((plugin) => (
          <PluginCard
            key={plugin.slug}
            plugin={plugin}
            admin={admin}
            versions={admin && plugin.hosted ? versionsOf(plugin.slug, plugin.name) : null}
            onEdit={() => setEditing(plugin)}
            onRotate={() => setRotating(plugin)}
            onRemove={() => setRemoving(plugin)}
          />
        ))}
        {notLiveYet.map((draft) => (
          <DraftCard key={`draft:${draft.slug}`} draft={draft} versions={versionsOf(draft.slug, draft.name)} />
        ))}
      </Stack>
      {installing && (
        <AddDialog
          onClose={() => setInstalling(false)}
          onInstalled={(installed) => {
            setInstalling(false);
            written(installed);
          }}
          onUploaded={onUploaded}
        />
      )}
      {uploadingTo !== null && (
        <UploadVersionDialog name={nameOf(uploadingTo)} onClose={() => setUploadingTo(null)} onDone={onUploaded} />
      )}
      {uploaded && !goingLive && (
        <UploadedDialog
          version={uploaded}
          name={nameOf(uploaded.slug)}
          liveVersion={liveVersionOf(uploaded.slug)}
          onMakeLive={() => setGoingLive({ version: uploaded, liveVersion: liveVersionOf(uploaded.slug) })}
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
          versionsChanged();
          written(installed);
        }}
        onClose={() => setGoingLive(null)}
      />
      {editing && (
        <EditDialog
          plugin={editing}
          onClose={() => setEditing(null)}
          onDone={(installed) => {
            setEditing(null);
            written(installed);
          }}
        />
      )}
      {secret && <SecretDialog installed={secret} onClose={() => setSecret(null)} />}
      <ConfirmDialog
        open={rotating !== null}
        title={`A new secret for ${rotating?.name ?? "the plug-in"}?`}
        description="Its store stops working with the old secret at once: put the new one in its configuration straight away."
        confirmLabel="Make a new secret"
        tone="destructive"
        onConfirm={async () => {
          if (!rotating) return;
          const installed = await pluginsClient.rotateSecret(rotating.slug);
          setRotating(null);
          written(installed);
        }}
        onClose={() => setRotating(null)}
      />
      <ConfirmDialog
        open={removing !== null}
        title={`Remove ${removing?.name ?? "the plug-in"}?`}
        description={
          "Every item its store keeps in a room is taken out of the room. The rooms stay, but nobody can start new ones through it, and signing in no longer lands on its addresses." +
          (removing?.hosted ? " Switch stops serving it, and every version uploaded for it is deleted." : "")
        }
        confirmLabel="Remove"
        tone="destructive"
        onConfirm={async () => {
          if (!removing) return;
          await pluginsClient.remove(removing.slug);
          setRemoving(null);
          versionsChanged();
          void refetch();
        }}
        onClose={() => setRemoving(null)}
      />
    </Box>
  );
}

function Line({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Stack direction="row" spacing={2} sx={{ alignItems: "baseline" }}>
      <Typography variant="body2" sx={{ color: "text.secondary", width: 110, flexShrink: 0 }}>
        {label}
      </Typography>
      <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>{children}</Box>
    </Stack>
  );
}

function PluginCard({
  plugin,
  admin,
  versions,
  onEdit,
  onRotate,
  onRemove,
}: {
  plugin: Plugin;
  admin: boolean;
  /** The versions of a plug-in Switch hosts, for an admin; null otherwise. */
  versions: React.ReactNode;
  onEdit: () => void;
  onRotate: () => void;
  onRemove: () => void;
}) {
  const settings = Object.entries(plugin.settings);
  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", mb: 1.5, flexWrap: "wrap" }}>
        <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
          {plugin.name}
        </Typography>
        <Typography variant="body2" sx={{ color: "text.secondary", fontFamily: "monospace" }}>
          {plugin.slug}
        </Typography>
        {plugin.declared && <Chip size="small" label="Set in Switch's configuration" />}
        {plugin.hosted && <Chip size="small" label="Hosted by Switch" />}
        <Box sx={{ flex: 1 }} />
        {admin && !plugin.declared && (
          <>
            <Button size="small" onClick={onEdit}>
              Change
            </Button>
            {plugin.store && (
              <Button size="small" onClick={onRotate}>
                New secret
              </Button>
            )}
            <Button size="small" color="error" onClick={onRemove}>
              Remove
            </Button>
          </>
        )}
      </Stack>
      {plugin.description && (
        <Typography variant="body2" sx={{ mb: 1.5 }}>
          {plugin.description}
        </Typography>
      )}
      <Stack spacing={0.75}>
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
        <Line label={plugin.hosted ? "Address" : "Screens"}>
          {plugin.urls.length === 0 ? (
            <Typography variant="body2">
              {plugin.hosted ? "None: this server has no address to serve plug-ins at" : "None"}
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
        {plugin.hosted && (
          <Line label="Live version">
            <Typography variant="body2">
              {plugin.liveVersion === null
                ? "None yet: nobody can open it until a version is made live"
                : `Version ${plugin.liveVersion}`}
            </Typography>
          </Line>
        )}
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
                  {action.params.length > 0 && ` · asks for ${action.params.map((p) => p.name.replace(/_/g, " ")).join(", ")}`}
                </Typography>
              </Typography>
            ))
          )}
        </Line>
        <Line label="Agents">
          {plugin.agents.length === 0 ? (
            <Typography variant="body2">None</Typography>
          ) : (
            plugin.agents.map((agent) => (
              <Typography key={agent.key} variant="body2">
                <Typography component="span" variant="body2" sx={{ fontFamily: "monospace" }}>
                  {agent.key}
                </Typography>{" "}
                <Typography component="span" variant="body2" sx={{ color: "text.secondary" }}>
                  · {agent.description}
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
      </Stack>
      {plugin.declared && (
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 1.5 }}>
          Switch's configuration installs this plug-in in every workspace, so it is changed there, not here.
        </Typography>
      )}
      {versions && (
        <>
          <Divider sx={{ my: 2 }} />
          {versions}
        </>
      )}
    </Paper>
  );
}

/** A plug-in uploaded for Switch to host, with no version made live yet: not installed, and seen by nobody. */
function DraftCard({ draft, versions }: { draft: PluginDraft; versions: React.ReactNode }) {
  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", mb: 1.5, flexWrap: "wrap" }}>
        <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
          {draft.name}
        </Typography>
        <Typography variant="body2" sx={{ color: "text.secondary", fontFamily: "monospace" }}>
          {draft.slug}
        </Typography>
        <Chip size="small" variant="outlined" label="Not live yet" />
        <Chip size="small" label="Hosted by Switch" />
      </Stack>
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        Uploaded, and not installed: nobody in the workspace sees it until you make a version live.
      </Typography>
      <Divider sx={{ my: 2 }} />
      {versions}
    </Paper>
  );
}

/** The secret a write made for a plug-in's store, shown this once. */
function SecretDialog({ installed, onClose }: { installed: InstalledPlugin; onClose: () => void }) {
  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>{installed.plugin.name}'s secret</DialogTitle>
      <DialogContent>
        <DialogContentText sx={{ mb: 2 }}>
          Put these in its store's configuration now. Switch keeps the secret encrypted and will not show it again;
          if it is lost, make a new one.
        </DialogContentText>
        <Stack spacing={1}>
          <TextField label="Plug-in id" value={installed.plugin.pluginId} fullWidth slotProps={{ htmlInput: { readOnly: true } }} />
          <TextField
            label="Secret"
            value={installed.secret ?? ""}
            fullWidth
            slotProps={{ htmlInput: { readOnly: true, style: { fontFamily: "monospace" } } }}
          />
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button variant="contained" onClick={onClose}>
          Done
        </Button>
      </DialogActions>
    </Dialog>
  );
}

function HostChoice({
  selected,
  title,
  children,
  onSelect,
}: {
  selected: boolean;
  title: string;
  children: React.ReactNode;
  onSelect: () => void;
}) {
  return (
    <ButtonBase
      role="radio"
      aria-checked={selected}
      onClick={onSelect}
      sx={{
        flex: 1,
        display: "block",
        textAlign: "left",
        p: 2,
        borderRadius: 2,
        border: "1px solid",
        borderColor: selected ? "primary.main" : "divider",
        boxShadow: selected ? (theme) => `inset 0 0 0 1px ${theme.palette.primary.main}` : "none",
      }}
    >
      <Typography variant="subtitle2" sx={{ mb: 0.5 }}>
        {title}
      </Typography>
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        {children}
      </Typography>
    </ButtonBase>
  );
}

/**
 * A plug-in added, after saying where its web app lives: hosted by Switch,
 * and uploaded as a package that stays a draft until it is made live, or
 * hosted by whoever built it, and installed from its manifest.
 */
function AddDialog({
  onClose,
  onInstalled,
  onUploaded,
}: {
  onClose: () => void;
  onInstalled: (installed: InstalledPlugin) => void;
  onUploaded: (version: PluginVersion) => void;
}) {
  const [host, setHost] = useState<"switch" | "self" | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [note, setNote] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const readFile = async (event: ChangeEvent<HTMLInputElement>) => {
    const chosen = event.target.files?.[0];
    if (chosen) setText(await chosen.text());
  };

  const choose = (next: "switch" | "self") => {
    if (busy) return;
    setHost(next);
    setError(null);
  };

  const add = async () => {
    let work: () => Promise<void>;
    if (host === "switch") {
      if (!file) return;
      work = async () => onUploaded(await pluginsClient.publishPackage(file, note.trim() || undefined));
    } else {
      const manifest = parseManifest(text);
      if (typeof manifest === "string") {
        setError(manifest);
        return;
      }
      work = async () => onInstalled(await pluginsClient.install(manifest));
    }
    setBusy(true);
    setError(null);
    try {
      await work();
    } catch (failure) {
      setError(describe(failure));
      setBusy(false);
    }
  };

  const ready = host === "switch" ? file !== null : host === "self" && text.trim() !== "";

  return (
    <Dialog open onClose={busy ? undefined : onClose} fullWidth maxWidth="md">
      <DialogTitle>Add a plug-in</DialogTitle>
      <DialogContent>
        <DialogContentText sx={{ mb: 2 }}>Where does the plug-in's web app live?</DialogContentText>
        <Stack
          role="radiogroup"
          aria-label="Where the plug-in's web app lives"
          direction={{ xs: "column", sm: "row" }}
          spacing={2}
          sx={{ mb: 3 }}
        >
          <HostChoice selected={host === "switch"} title="Switch hosts it" onSelect={() => choose("switch")}>
            You give the built web app as a package. Switch serves it at an address of its own.
          </HostChoice>
          <HostChoice selected={host === "self"} title="I host it" onSelect={() => choose("self")}>
            You run the web app yourself. Switch only needs its manifest, which names its address.
          </HostChoice>
        </Stack>
        {host === "switch" && (
          <>
            <PackageFields file={file} note={note} disabled={busy} onFile={setFile} onNote={setNote} />
            <Typography variant="body2" sx={{ color: "text.secondary", mt: 2 }}>
              The package is uploaded as a draft, version 1 of a new plug-in: nobody sees it until you make it live,
              and you can try it first.
            </Typography>
          </>
        )}
        {host === "self" && (
          <>
            <DialogContentText sx={{ mb: 2 }}>
              Paste the plug-in's manifest (its <code>plugin.json</code>), or read it from a file. A plug-in with a
              store gets a secret to share with it, shown once when it is installed.
            </DialogContentText>
            <Button component="label" size="small" sx={{ mb: 1 }}>
              Read from a file
              <input hidden type="file" accept="application/json,.json" onChange={(event) => void readFile(event)} />
            </Button>
            <TextField
              label="Manifest"
              value={text}
              onChange={(event) => setText(event.target.value)}
              multiline
              minRows={12}
              maxRows={24}
              fullWidth
              slotProps={{ htmlInput: { style: { fontFamily: "monospace", fontSize: 13 }, spellCheck: false } }}
            />
          </>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2, overflowWrap: "anywhere" }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button variant="contained" onClick={() => void add()} disabled={busy || !ready}>
          {host === "switch" ? (busy ? "Uploading…" : "Upload") : busy ? "Installing…" : "Install"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/**
 * An installed plug-in changed: its name, description, screens and settings
 * as fields, or the whole manifest as JSON, every part included.
 */
function EditDialog({
  plugin,
  onClose,
  onDone,
}: {
  plugin: Plugin;
  onClose: () => void;
  onDone: (installed: InstalledPlugin) => void;
}) {
  const load = useCallback(() => pluginsClient.manifest(plugin.slug), [plugin.slug]);
  const { data: manifest, error: loadError } = useLoad(load);
  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="md">
      <DialogTitle>Change {plugin.name}</DialogTitle>
      {loadError && (
        <DialogContent>
          <Alert severity="error">Could not read the plug-in's manifest: {loadError}</Alert>
        </DialogContent>
      )}
      {!manifest && !loadError && (
        <DialogContent>
          <CircularProgress size={24} />
        </DialogContent>
      )}
      {manifest && <EditForm manifest={manifest} onClose={onClose} onDone={onDone} />}
    </Dialog>
  );
}

function EditForm({
  manifest,
  onClose,
  onDone,
}: {
  manifest: PluginManifest;
  onClose: () => void;
  onDone: (installed: InstalledPlugin) => void;
}) {
  const [name, setName] = useState(manifest.name);
  const [description, setDescription] = useState(manifest.description ?? "");
  const hosted = manifest.screens?.hosted === true;
  const [urls, setUrls] = useState((manifest.screens?.urls ?? []).join("\n"));
  const [settings, setSettings] = useState(JSON.stringify(manifest.settings ?? {}, null, 2));
  const [asJson, setAsJson] = useState(false);
  const [json, setJson] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** The fields as a manifest, or a sentence saying what is wrong with them. */
  const fromFields = (): PluginManifest | string => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(settings || "{}");
    } catch (failure) {
      return `Settings are not valid JSON: ${describe(failure)}`;
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return "Settings must be a JSON object.";
    const screens = urls
      .split("\n")
      .map((url) => url.trim())
      .filter(Boolean);
    const { description: _description, screens: _screens, ...rest } = manifest;
    return {
      ...rest,
      name: name.trim(),
      ...(description.trim() ? { description: description.trim() } : {}),
      ...(hosted ? { screens: { hosted: true } } : screens.length > 0 ? { screens: { urls: screens } } : {}),
      settings: parsed as Record<string, unknown>,
    };
  };

  const switchMode = (next: boolean) => {
    setError(null);
    if (next) {
      const current = fromFields();
      if (typeof current === "string") {
        setError(current);
        return;
      }
      setJson(JSON.stringify(current, null, 2));
    } else {
      const current = parseManifest(json);
      if (typeof current === "string") {
        setError(current);
        return;
      }
      setName(current.name ?? "");
      setDescription(current.description ?? "");
      setUrls((current.screens?.urls ?? []).join("\n"));
      setSettings(JSON.stringify(current.settings ?? {}, null, 2));
    }
    setAsJson(next);
  };

  const save = async () => {
    const next = asJson ? parseManifest(json) : fromFields();
    if (typeof next === "string") {
      setError(next);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      onDone(await pluginsClient.replace(manifest.slug, next));
    } catch (failure) {
      setError(describe(failure));
      setBusy(false);
    }
  };

  return (
    <>
      <DialogContent>
        <FormControlLabel
          sx={{ mb: 2 }}
          control={<Switch checked={asJson} onChange={(event) => switchMode(event.target.checked)} />}
          label="Edit the whole manifest as JSON, every part included"
        />
        {asJson ? (
          <TextField
            label="Manifest"
            value={json}
            onChange={(event) => setJson(event.target.value)}
            multiline
            minRows={14}
            maxRows={28}
            fullWidth
            slotProps={{ htmlInput: { style: { fontFamily: "monospace", fontSize: 13 }, spellCheck: false } }}
          />
        ) : (
          <Stack spacing={2}>
            <TextField label="Name" value={name} onChange={(event) => setName(event.target.value)} fullWidth />
            <TextField
              label="Description"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              multiline
              fullWidth
            />
            {hosted ? (
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Switch hosts its screens: upload a version to change them. Making a version live changes the
                plug-in to that version's manifest, so a change made here lasts until then.
              </Typography>
            ) : (
              <TextField
                label="Screens"
                helperText="One address per line: where people open its web app. Signing in from one lands back there."
                value={urls}
                onChange={(event) => setUrls(event.target.value)}
                multiline
                minRows={2}
                fullWidth
              />
            )}
            <TextField
              label="Settings"
              helperText="A JSON object the plug-in reads, such as its default agent."
              value={settings}
              onChange={(event) => setSettings(event.target.value)}
              multiline
              minRows={3}
              fullWidth
              slotProps={{ htmlInput: { style: { fontFamily: "monospace", fontSize: 13 }, spellCheck: false } }}
            />
          </Stack>
        )}
        {error && (
          <Alert severity="error" sx={{ mt: 2 }}>
            {error}
          </Alert>
        )}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} disabled={busy}>
          Cancel
        </Button>
        <Button variant="contained" onClick={() => void save()} disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </Button>
      </DialogActions>
    </>
  );
}
