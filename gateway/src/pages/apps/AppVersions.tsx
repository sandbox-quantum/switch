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
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { type ReactNode, useCallback, useRef, useState } from "react";
import type { PluginVersion } from "@switch-console/switch-client/contracts/plugins";
import ConfirmDialog from "../../components/ConfirmDialog";
import { pluginsClient } from "../../data/clients";
import { TABULAR_SX, absoluteTitle, formatRelative, pluralize } from "../../theme/format";
import { formatBytes } from "../resources/templateFormat";
import { useLoad } from "../workspace/useLoad";

function describe(cause: unknown): string {
  return cause instanceof Error && cause.message ? cause.message : "Something went wrong.";
}

/** Who uploaded a version, as the list names them: a person by name, an agent as "agent <name>". */
export function publisherLabel(version: PluginVersion): string {
  return version.publishedBy.kind === "agent" ? `agent ${version.publishedBy.name}` : version.publishedBy.name;
}

export type VersionState = "live" | "draft" | "earlier";

/** Live, a draft (newer than the live one, or nothing is live yet), or one that came before the live one. */
export function versionState(version: PluginVersion, liveVersion: number | null): VersionState {
  if (liveVersion !== null && version.version === liveVersion) return "live";
  return liveVersion === null || version.version > liveVersion ? "draft" : "earlier";
}

/** What making `version` live does, said before it is done. */
export function goLiveQuestion(
  name: string,
  version: number,
  liveVersion: number | null,
): { title: string; description: string; confirmLabel: string } {
  if (liveVersion === null)
    return {
      title: `Make version ${version} of ${name} live?`,
      description: `This puts ${name} on everyone's Apps page, as version ${version}'s manifest describes it.`,
      confirmLabel: "Make live",
    };
  const back = version < liveVersion;
  return {
    title: back ? `Go back to version ${version} of ${name}?` : `Make version ${version} of ${name} live?`,
    description:
      `This changes what everyone in the workspace sees, at once: they get version ${version}${back ? " again" : ""} in place of version ${liveVersion}, ` +
      `and the app changes to what version ${version}'s manifest says. Version ${liveVersion} is kept, and you can go back to it.`,
    confirmLabel: back ? "Go back to this" : "Make live",
  };
}

/** The package to upload, and a note saying what the version is. */
export function PackageFields({
  file,
  note,
  disabled,
  onFile,
  onNote,
}: {
  file: File | null;
  note: string;
  disabled: boolean;
  onFile: (file: File | null) => void;
  onNote: (note: string) => void;
}) {
  return (
    <Stack spacing={2}>
      <Typography variant="body2" sx={{ color: "text.secondary" }}>
        A package is a zip with the app's manifest, <code>plugin.json</code>, at the top, saying{" "}
        <code>{'"screens": {"hosted": true}'}</code>, and the built web app under <code>ui/</code>, with{" "}
        <code>ui/index.html</code>.
      </Typography>
      <Stack direction="row" spacing={1.5} sx={{ alignItems: "center", flexWrap: "wrap" }}>
        <Button component="label" variant="outlined" size="small" disabled={disabled}>
          {file ? "Choose another file" : "Choose a file"}
          <input
            hidden
            type="file"
            accept=".zip,application/zip"
            onChange={(event) => {
              onFile(event.target.files?.[0] ?? null);
              event.target.value = "";
            }}
          />
        </Button>
        {file && (
          <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>
            {file.name}{" "}
            <Typography component="span" variant="body2" sx={{ color: "text.secondary" }}>
              · {formatBytes(file.size)}
            </Typography>
          </Typography>
        )}
      </Stack>
      <TextField
        label="Note (optional)"
        helperText="What this version is, shown in the list of versions."
        value={note}
        onChange={(event) => onNote(event.target.value)}
        disabled={disabled}
        fullWidth
      />
    </Stack>
  );
}

/** A package uploaded as the next version of an app. */
export function UploadVersionDialog({
  name,
  onClose,
  onDone,
}: {
  name: string;
  onClose: () => void;
  onDone: (version: PluginVersion) => void;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const upload = async () => {
    if (!file) return;
    setBusy(true);
    setError(null);
    try {
      onDone(await pluginsClient.publishPackage(file, note.trim() || undefined));
    } catch (failure) {
      setError(describe(failure));
      setBusy(false);
    }
  };

  return (
    <Dialog open onClose={busy ? undefined : onClose} fullWidth maxWidth="sm">
      <DialogTitle>Upload a version of {name}</DialogTitle>
      <DialogContent>
        <DialogContentText sx={{ mb: 2 }}>
          It is kept as a draft: nothing changes for people until you make it live. The package's manifest names
          the app it is a version of.
        </DialogContentText>
        <PackageFields file={file} note={note} disabled={busy} onFile={setFile} onNote={setNote} />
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
        <Button variant="contained" onClick={() => void upload()} disabled={busy || !file}>
          {busy ? "Uploading…" : "Upload"}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/** A version just uploaded: where to try it, and the way to make it live. */
export function UploadedDialog({
  version,
  name,
  liveVersion,
  onMakeLive,
  onClose,
}: {
  version: PluginVersion;
  name: string;
  /** The version people get now; null where the app is not live yet. */
  liveVersion: number | null;
  /** Null for someone who is not a workspace admin, who asks one instead. */
  onMakeLive: (() => void) | null;
  onClose: () => void;
}) {
  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="sm">
      <DialogTitle>
        Version {version.version} of {name} is uploaded
      </DialogTitle>
      <DialogContent>
        <DialogContentText>
          It is a draft:{" "}
          {liveVersion === null
            ? "the app is not live yet, and only you and the workspace's admins see it."
            : `people still get version ${liveVersion}.`}{" "}
          {version.previewUrl ? "Try it at its own address first. " : ""}
          {onMakeLive === null
            ? "A workspace admin makes it live for everyone."
            : liveVersion === null
              ? "Making it live puts the app on everyone's Apps page."
              : "Making it live changes what everyone in the workspace sees."}
        </DialogContentText>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Not now</Button>
        {version.previewUrl && (
          <Button component="a" href={version.previewUrl} target="_blank" rel="noreferrer">
            Preview
          </Button>
        )}
        {onMakeLive !== null && (
          <Button variant="contained" onClick={onMakeLive}>
            Make live
          </Button>
        )}
      </DialogActions>
    </Dialog>
  );
}

const STATE_CHIPS: Record<VersionState, ReactNode> = {
  live: <Chip size="small" color="success" label="Live" />,
  draft: <Chip size="small" variant="outlined" label="Draft" />,
  earlier: (
    <Typography variant="body2" sx={{ color: "text.secondary" }}>
      Earlier
    </Typography>
  ),
};

/**
 * The versions of an app Switch hosts, newest first, for an admin or whoever
 * made it: each one previewed at its own address, deleted, and, by an admin,
 * made live or gone back to. The same list serves an app that is not live yet.
 */
export function VersionsPanel({
  slug,
  name,
  reloadKey,
  canMakeLive,
  onUpload,
  onMakeLive,
  onDeleted,
}: {
  slug: string;
  name: string;
  /** A workspace admin; anyone else asks one to make a version live. */
  canMakeLive: boolean;
  /** Changes whenever a version was uploaded, made live or deleted anywhere on the page. */
  reloadKey: number;
  onUpload: () => void;
  onMakeLive: (version: PluginVersion, liveVersion: number | null) => void;
  onDeleted: () => void;
}) {
  const load = useCallback(() => pluginsClient.versions(slug), [slug, reloadKey]);
  const { data, error, loading } = useLoad(load);
  const [deleting, setDeleting] = useState<PluginVersion | null>(null);
  // The version asked about outlives `deleting`, so the dialog still reads right while it closes.
  const asked = useRef<number | null>(null);
  if (deleting) asked.current = deleting.version;
  const liveVersion = data?.liveVersion ?? null;

  return (
    <Box>
      <Stack direction="row" spacing={2} sx={{ alignItems: "flex-start", mb: 1 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography variant="subtitle2">Versions</Typography>
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            Each upload is kept and never changes, and can be tried at its own address before it is live. Making a
            version live changes what everyone in the workspace sees{canMakeLive ? "." : ", so a workspace admin does it."}
          </Typography>
        </Box>
        <Button size="small" variant="outlined" onClick={onUpload} sx={{ flexShrink: 0 }}>
          Upload a version
        </Button>
      </Stack>
      {loading && <CircularProgress size={20} />}
      {error && <Alert severity="error">Could not read the versions: {error}</Alert>}
      {data && data.versions.length === 0 && (
        <Typography variant="body2" sx={{ color: "text.secondary" }}>
          No version is uploaded yet.
        </Typography>
      )}
      {data && data.versions.length > 0 && (
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Version</TableCell>
                <TableCell>Note</TableCell>
                <TableCell>Published by</TableCell>
                <TableCell>Size</TableCell>
                <TableCell>State</TableCell>
                <TableCell />
              </TableRow>
            </TableHead>
            <TableBody>
              {data.versions.map((version) => {
                const state = versionState(version, liveVersion);
                return (
                  <TableRow key={version.version}>
                    <TableCell sx={{ ...TABULAR_SX, fontWeight: 600 }}>{version.version}</TableCell>
                    <TableCell sx={{ overflowWrap: "anywhere", color: version.note ? undefined : "text.secondary" }}>
                      {version.note || "No note"}
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2">{publisherLabel(version)}</Typography>
                      <Typography
                        variant="body2"
                        sx={{ color: "text.secondary" }}
                        title={absoluteTitle(version.createdAt)}
                      >
                        {formatRelative(version.createdAt)}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ whiteSpace: "nowrap", color: "text.secondary" }}>
                      {pluralize(version.files, "file")} · {formatBytes(version.bytes)}
                    </TableCell>
                    <TableCell>{STATE_CHIPS[state]}</TableCell>
                    <TableCell align="right" sx={{ whiteSpace: "nowrap" }}>
                      {version.previewUrl && (
                        <Button size="small" component="a" href={version.previewUrl} target="_blank" rel="noreferrer">
                          Preview
                        </Button>
                      )}
                      {state !== "live" && (
                        <>
                          {canMakeLive && (
                            <Button size="small" onClick={() => onMakeLive(version, liveVersion)}>
                              {state === "draft" ? "Make live" : "Go back to this"}
                            </Button>
                          )}
                          <Button size="small" color="error" onClick={() => setDeleting(version)}>
                            Delete
                          </Button>
                        </>
                      )}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      )}
      <ConfirmDialog
        open={deleting !== null}
        title={`Delete version ${asked.current ?? ""} of ${name}?`}
        description="Its files are deleted and its preview address stops working. It cannot be brought back; what is live does not change."
        confirmLabel="Delete"
        tone="destructive"
        onConfirm={async () => {
          if (!deleting) return;
          await pluginsClient.deleteVersion(deleting.slug, deleting.version);
          setDeleting(null);
          onDeleted();
        }}
        onClose={() => setDeleting(null)}
      />
    </Box>
  );
}
