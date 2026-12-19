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
import {
  type WorkspaceAppManifest,
  type WorkspaceApp,
  fetchWorkspaceAppManifest,
  fetchWorkspaceApps,
  installWorkspaceApp,
  removeWorkspaceApp,
  replaceWorkspaceApp,
} from "../../data/api";
import { useLoad } from "./useLoad";

function describe(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "Something went wrong.";
}

/** `text` read as a manifest, or a sentence saying why it is not one. */
export function parseManifest(text: string): WorkspaceAppManifest | string {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (error) {
    return `This is not valid JSON: ${describe(error)}`;
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return "The manifest must be a JSON object, with slug, name, urls, roomKinds, plugins, settings and actions.";
  }
  return value as WorkspaceAppManifest;
}

/**
 * The apps installed in the workspace: web apps built on Switch, each with
 * the addresses people sign in to it at, the kinds of room it keeps, and the
 * actions people and agents run in it. Anyone in the workspace sees them; an
 * admin installs, changes and removes them, but for an app the server's
 * configuration installs.
 */
export default function AppsPage() {
  const { capabilities, session } = useAuth();
  const admin = capabilities.administersWorkspace;
  const load = useCallback(() => fetchWorkspaceApps(), [session?.tenant?.id]);
  const { data: apps, error, loading, refetch } = useLoad(load);
  const [installing, setInstalling] = useState(false);
  const [editing, setEditing] = useState<WorkspaceApp | null>(null);
  const [removing, setRemoving] = useState<WorkspaceApp | null>(null);

  return (
    <Box>
      <PageHeader
        title={
          <Typography variant="h5" sx={{ mb: 1 }}>
            Apps
          </Typography>
        }
        description={
          <Typography variant="body2" sx={{ color: "text.secondary", mb: 3 }}>
            Web apps built on Switch, such as the design playground. Each keeps rooms of its own kind, and people and
            agents start them through its actions.
          </Typography>
        }
        actions={
          admin ? (
            <Button variant="contained" onClick={() => setInstalling(true)}>
              Install app
            </Button>
          ) : undefined
        }
      />
      {!admin && (
        <Alert severity="info" sx={{ mb: 2 }}>
          Only a workspace admin can install, change or remove apps.
        </Alert>
      )}
      {loading && <CircularProgress size={24} />}
      {error && <Alert severity="error">Could not read the workspace's apps: {error}</Alert>}
      {apps && apps.length === 0 && (
        <Typography sx={{ color: "text.secondary" }}>No app is installed in this workspace.</Typography>
      )}
      <Stack spacing={2}>
        {apps?.map((app) => (
          <AppCard
            key={app.slug}
            app={app}
            admin={admin}
            onEdit={() => setEditing(app)}
            onRemove={() => setRemoving(app)}
          />
        ))}
      </Stack>
      {installing && (
        <InstallDialog
          onClose={() => setInstalling(false)}
          onDone={() => {
            setInstalling(false);
            void refetch();
          }}
        />
      )}
      {editing && (
        <EditDialog
          app={editing}
          onClose={() => setEditing(null)}
          onDone={() => {
            setEditing(null);
            void refetch();
          }}
        />
      )}
      <ConfirmDialog
        open={removing !== null}
        title={`Remove ${removing?.name ?? "the app"}?`}
        description="Its rooms stay, but nobody can start new ones through it, and signing in no longer lands on its addresses. Rooms of its kind can't be made again until an app keeps that kind."
        confirmLabel="Remove"
        tone="destructive"
        onConfirm={async () => {
          if (!removing) return;
          await removeWorkspaceApp(removing.slug);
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

function AppCard({
  app,
  admin,
  onEdit,
  onRemove,
}: {
  app: WorkspaceApp;
  admin: boolean;
  onEdit: () => void;
  onRemove: () => void;
}) {
  const settings = Object.entries(app.settings);
  return (
    <Paper variant="outlined" sx={{ p: 2 }}>
      <Stack direction="row" spacing={1} sx={{ alignItems: "center", mb: 1.5, flexWrap: "wrap" }}>
        <Typography variant="subtitle1" sx={{ fontWeight: 600 }}>
          {app.name}
        </Typography>
        <Typography variant="body2" sx={{ color: "text.secondary", fontFamily: "monospace" }}>
          {app.slug}
        </Typography>
        {app.declared && <Chip size="small" label="Set by the server" />}
        <Box sx={{ flex: 1 }} />
        {admin && !app.declared && (
          <>
            <Button size="small" onClick={onEdit}>
              Change
            </Button>
            <Button size="small" color="error" onClick={onRemove}>
              Remove
            </Button>
          </>
        )}
      </Stack>
      <Stack spacing={0.75}>
        <Line label="Addresses">
          {app.urls.length === 0 ? (
            <Typography variant="body2">None</Typography>
          ) : (
            app.urls.map((url) => (
              <Typography key={url} variant="body2">
                <Link href={url} target="_blank" rel="noreferrer">
                  {url}
                </Link>
              </Typography>
            ))
          )}
        </Line>
        <Line label="Room kinds">
          <Typography variant="body2">{app.roomKinds.join(", ") || "None"}</Typography>
        </Line>
        <Line label="Plug-ins">
          <Typography variant="body2">{app.plugins.join(", ") || "None"}</Typography>
        </Line>
        <Line label="Actions">
          {app.actions.length === 0 ? (
            <Typography variant="body2">None</Typography>
          ) : (
            app.actions.map((action) => (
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
      {app.declared && (
        <Typography variant="body2" sx={{ color: "text.secondary", mt: 1.5 }}>
          This server's configuration installs this app in every workspace, so it is changed there, not here.
        </Typography>
      )}
    </Paper>
  );
}

/** A manifest pasted or read from a file, installed as a new app. */
function InstallDialog({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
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
      await installWorkspaceApp(manifest);
      onDone();
    } catch (failure) {
      setError(describe(failure));
      setBusy(false);
    }
  };

  return (
    <Dialog open onClose={busy ? undefined : onClose} fullWidth maxWidth="md">
      <DialogTitle>Install an app</DialogTitle>
      <DialogContent>
        <DialogContentText sx={{ mb: 2 }}>
          Paste the app's manifest (its <code>app.json</code>), or read it from a file. The plug-ins it names must
          already be in this workspace.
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
 * An installed app changed: its name, addresses and settings as fields, or
 * the whole manifest as JSON, actions included.
 */
function EditDialog({ app, onClose, onDone }: { app: WorkspaceApp; onClose: () => void; onDone: () => void }) {
  const load = useCallback(() => fetchWorkspaceAppManifest(app.slug), [app.slug]);
  const { data: manifest, error: loadError } = useLoad(load);
  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="md">
      <DialogTitle>Change {app.name}</DialogTitle>
      {loadError && (
        <DialogContent>
          <Alert severity="error">Could not read the app's manifest: {loadError}</Alert>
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

function EditForm({ manifest, onClose, onDone }: { manifest: WorkspaceAppManifest; onClose: () => void; onDone: () => void }) {
  const [name, setName] = useState(manifest.name);
  const [urls, setUrls] = useState(manifest.urls.join("\n"));
  const [settings, setSettings] = useState(JSON.stringify(manifest.settings, null, 2));
  const [asJson, setAsJson] = useState(false);
  const [json, setJson] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** The fields as a manifest, or a sentence saying what is wrong with them. */
  const fromFields = (): WorkspaceAppManifest | string => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(settings || "{}");
    } catch (failure) {
      return `Settings are not valid JSON: ${describe(failure)}`;
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return "Settings must be a JSON object.";
    return {
      ...manifest,
      name: name.trim(),
      urls: urls
        .split("\n")
        .map((url) => url.trim())
        .filter(Boolean),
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
      setUrls((current.urls ?? []).join("\n"));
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
      await replaceWorkspaceApp(manifest.slug, next);
      onDone();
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
          label="Edit the whole manifest as JSON, actions included"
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
              label="Addresses"
              helperText="One per line: where people open the app. Signing in from one lands back there."
              value={urls}
              onChange={(event) => setUrls(event.target.value)}
              multiline
              minRows={2}
              fullWidth
            />
            <TextField
              label="Settings"
              helperText="A JSON object the app reads, such as its default agent."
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
