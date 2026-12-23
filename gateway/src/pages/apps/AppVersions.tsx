import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ExternalLink, Upload } from "lucide-react";
import { useCallback, useRef, useState } from "react";
import type { PluginVersion } from "@switch-console/switch-client/contracts/plugins";
import ConfirmDialog from "../../components/ConfirmDialog";
import { pluginsClient } from "../../data/clients";
import { TABULAR_SX, absoluteTitle, formatRelative, pluralize } from "../../theme/format";
import { formatBytes } from "../resources/templateFormat";
import { useLoad } from "../workspace/useLoad";
import { AppButton, Banner, INK_3, LINE, StateChip } from "./appLook";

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

  const draft = data?.versions.find((version) => versionState(version, liveVersion) === "draft") ?? null;

  return (
    <Box>
      {draft && (
        <Banner
          tone="draft"
          title={`Version ${draft.version} is a draft`}
          actions={
            <>
              {draft.previewUrl && (
                <AppButton component="a" href={draft.previewUrl} target="_blank" rel="noreferrer" icon={<ExternalLink />}>
                  Try it
                </AppButton>
              )}
              {canMakeLive && (
                <AppButton tone="primary" onClick={() => onMakeLive(draft, liveVersion)}>
                  Make live
                </AppButton>
              )}
            </>
          }
        >
          Only you and the workspace's admins see it. Try it at its own address
          {canMakeLive
            ? ", then make it live for everyone in the workspace."
            : "; a workspace admin makes it live for everyone in the workspace, so ask one when it is ready."}
        </Banner>
      )}
      <Box sx={{ border: `1px solid ${LINE}`, borderRadius: "16px", bgcolor: "#fff", maxWidth: 980, overflowX: "auto" }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: "12px", padding: "14px 18px", borderBottom: `1px solid ${LINE}` }}>
          <Box component="h3" sx={{ flex: 1, m: 0, fontSize: 15, fontWeight: 600 }}>
            Versions
          </Box>
          <AppButton small icon={<Upload />} onClick={onUpload}>
            Upload a version
          </AppButton>
        </Box>
        {loading && !data && (
          <Box sx={{ padding: "14px 18px" }}>
            <CircularProgress size={20} />
          </Box>
        )}
        {error && (
          <Alert severity="error" sx={{ m: 2 }}>
            Could not read the versions: {error}
          </Alert>
        )}
        {data && data.versions.length === 0 && (
          <Box sx={{ padding: "14px 18px", color: INK_3, fontSize: 14.5 }}>No version is uploaded yet.</Box>
        )}
        {data && data.versions.length > 0 && (
          <Box
            component="table"
            sx={{
              width: "100%",
              borderCollapse: "collapse",
              "& th": {
                textAlign: "left",
                fontSize: 12.5,
                fontWeight: 500,
                color: INK_3,
                padding: "10px 18px",
                borderBottom: `1px solid ${LINE}`,
              },
              "& td": { padding: "12px 18px", borderTop: `1px solid ${LINE}`, fontSize: 14.5, verticalAlign: "middle" },
              "& tbody tr:first-of-type td": { borderTop: 0 },
            }}
          >
            <thead>
              <tr>
                <th>Version</th>
                <th>Note</th>
                <th>Published by</th>
                <th>When</th>
                <th />
                <th />
              </tr>
            </thead>
            <tbody>
              {data.versions.map((version) => {
                const state = versionState(version, liveVersion);
                return (
                  <tr key={version.version}>
                    <td>
                      <Box component="b" sx={{ ...TABULAR_SX, fontWeight: 600 }}>
                        v{version.version}
                      </Box>
                    </td>
                    <Box component="td" sx={{ overflowWrap: "anywhere", color: version.note ? undefined : INK_3 }}>
                      {version.note || "No note"}
                    </Box>
                    <td>{publisherLabel(version)}</td>
                    <Box
                      component="td"
                      sx={{ color: INK_3, whiteSpace: "nowrap" }}
                      title={`${absoluteTitle(version.createdAt)} · ${pluralize(version.files, "file")} · ${formatBytes(version.bytes)}`}
                    >
                      {formatRelative(version.createdAt)}
                    </Box>
                    <td>
                      {state === "live" && <StateChip tone="live">Live</StateChip>}
                      {state === "draft" && <StateChip tone="draft">Draft</StateChip>}
                    </td>
                    <Box component="td" sx={{ textAlign: "right", whiteSpace: "nowrap" }}>
                      {version.previewUrl && state !== "live" && (
                        <AppButton small tone="ghost" component="a" href={version.previewUrl} target="_blank" rel="noreferrer">
                          Try it
                        </AppButton>
                      )}
                      {state !== "live" && (
                        <>
                          {canMakeLive && (
                            <AppButton small tone="ghost" onClick={() => onMakeLive(version, liveVersion)}>
                              {state === "draft" ? "Make live" : "Go back to this"}
                            </AppButton>
                          )}
                          <AppButton small tone="ghost" sx={{ color: "#b3261e" }} onClick={() => setDeleting(version)}>
                            Delete
                          </AppButton>
                        </>
                      )}
                    </Box>
                  </tr>
                );
              })}
            </tbody>
          </Box>
        )}
      </Box>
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
