import {
  Alert,
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControlLabel,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { useCallback, useState } from "react";
import type { InstalledPlugin, Plugin, PluginManifest } from "@switch-console/switch-client/contracts/plugins";
import { pluginsClient } from "../../data/clients";
import { useLoad } from "../workspace/useLoad";

export function describe(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "Something went wrong.";
}

export function safeHttpUrl(value: string): string | null {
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
    return "The manifest must be a JSON object, with a slug, a name and the parts the app has: items, screens, rooms, agents, settings.";
  }
  return value as PluginManifest;
}

export function Line({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <Stack direction="row" spacing={2} sx={{ alignItems: "baseline" }}>
      <Typography variant="body2" sx={{ color: "text.secondary", width: 110, flexShrink: 0 }}>
        {label}
      </Typography>
      <Box sx={{ minWidth: 0, overflowWrap: "anywhere" }}>{children}</Box>
    </Stack>
  );
}

export /** The secret a write made for a app's store, shown this once. */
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
          <TextField label="App id" value={installed.plugin.pluginId} fullWidth slotProps={{ htmlInput: { readOnly: true } }} />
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

export function HostChoice({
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
 * An installed app changed: its name, description, screens and settings
 * as fields, or the whole manifest as JSON, every part included.
 */
export function EditDialog({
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
                app to that version's manifest, so a change made here lasts until then.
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
