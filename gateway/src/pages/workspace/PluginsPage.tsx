import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControlLabel,
  Link,
  Paper,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { type ChangeEvent, useCallback, useState } from "react";
import ConfirmDialog from "../../components/ConfirmDialog";
import PageHeader from "../../components/PageHeader";
import { useAuth } from "../../data/AuthContext";
import type { InstalledPlugin, Plugin, PluginManifest } from "@switch-console/switch-client/contracts/plugins";
import { pluginsClient } from "../../data/clients";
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
 */
export default function PluginsPage() {
  const { capabilities, session } = useAuth();
  const admin = capabilities.administersWorkspace;
  const load = useCallback(() => pluginsClient.plugins(), [session?.tenant?.id]);
  const { data: plugins, error, loading, refetch } = useLoad(load);
  const [installing, setInstalling] = useState(false);
  const [editing, setEditing] = useState<Plugin | null>(null);
  const [removing, setRemoving] = useState<Plugin | null>(null);
  const [rotating, setRotating] = useState<Plugin | null>(null);
  const [secret, setSecret] = useState<InstalledPlugin | null>(null);

  /** After a write: the list again, and the secret it made, if any, shown this once. */
  const written = (installed: InstalledPlugin) => {
    if (installed.secret !== null) setSecret(installed);
    void refetch();
  };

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
            items in rooms, a web app, kinds of room and the actions that start them, and the agents it needs.
          </Typography>
        }
        actions={
          admin ? (
            <Button variant="contained" onClick={() => setInstalling(true)}>
              Install plug-in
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
      {plugins && plugins.length === 0 && (
        <Typography sx={{ color: "text.secondary" }}>No plug-in is installed in this workspace.</Typography>
      )}
      <Stack spacing={2}>
        {plugins?.map((plugin) => (
          <PluginCard
            key={plugin.slug}
            plugin={plugin}
            admin={admin}
            onEdit={() => setEditing(plugin)}
            onRotate={() => setRotating(plugin)}
            onRemove={() => setRemoving(plugin)}
          />
        ))}
      </Stack>
      {installing && (
        <InstallDialog
          onClose={() => setInstalling(false)}
          onDone={(installed) => {
            setInstalling(false);
            written(installed);
          }}
        />
      )}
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
        description="Every item its store keeps in a room is taken out of the room. The rooms stay, but nobody can start new ones through it, and signing in no longer lands on its addresses."
        confirmLabel="Remove"
        tone="destructive"
        onConfirm={async () => {
          if (!removing) return;
          await pluginsClient.remove(removing.slug);
          setRemoving(null);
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
  onEdit,
  onRotate,
  onRemove,
}: {
  plugin: Plugin;
  admin: boolean;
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
              <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
                {plugin.store.baseUrl}
              </Typography>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Keeps {plugin.store.itemTypes.map((type) => type.name).join(", ")}
              </Typography>
              <Typography variant="body2" sx={{ color: "text.secondary" }}>
                Agents reach it through Switch
                {plugin.store.relayUrl ? `, which forwards to ${plugin.store.relayUrl}` : ""}
              </Typography>
            </>
          ) : (
            <Typography variant="body2">None</Typography>
          )}
        </Line>
        <Line label="Screens">
          {plugin.urls.length === 0 ? (
            <Typography variant="body2">None</Typography>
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

/** A manifest pasted or read from a file, installed as a new plug-in. */
function InstallDialog({
  onClose,
  onDone,
}: {
  onClose: () => void;
  onDone: (installed: InstalledPlugin) => void;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const readFile = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (file) setText(await file.text());
  };

  const install = async () => {
    const manifest = parseManifest(text);
    if (typeof manifest === "string") {
      setError(manifest);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      onDone(await pluginsClient.install(manifest));
    } catch (failure) {
      setError(describe(failure));
      setBusy(false);
    }
  };

  return (
    <Dialog open onClose={busy ? undefined : onClose} fullWidth maxWidth="md">
      <DialogTitle>Install a plug-in</DialogTitle>
      <DialogContent>
        <DialogContentText sx={{ mb: 2 }}>
          Paste the plug-in's manifest (its <code>plugin.json</code>), or read it from a file. A plug-in with a store
          gets a secret to share with it, shown once when it is installed.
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
        <Button variant="contained" onClick={() => void install()} disabled={busy || !text.trim()}>
          {busy ? "Installing…" : "Install"}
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
      ...(screens.length > 0 ? { screens: { urls: screens } } : {}),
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
            <TextField
              label="Screens"
              helperText="One address per line: where people open its web app. Signing in from one lands back there."
              value={urls}
              onChange={(event) => setUrls(event.target.value)}
              multiline
              minRows={2}
              fullWidth
            />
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
